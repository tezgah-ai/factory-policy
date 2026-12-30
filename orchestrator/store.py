"""Work item kayıtları ve audit log (yerel profil: SQLite; hedef: Postgres).

Orchestrator bu kayıtların tek yazarıdır. Audit log append-only'dir; ayrıca okunabilsin diye
JSONL dosyasına da yazılır. Her satır bir öncekinin hash'ini taşır (hash zinciri): eski bir satır değişir ya da
silinirse zincir orada kopar (`python -m orchestrator audit verify`).
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

STATES = ["intent", "spec", "tests_red", "build", "verify", "merged_test", "deployed_test", "parked", "cancelled"]
ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_items (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, repo TEXT NOT NULL, issue INTEGER NOT NULL,
  state TEXT NOT NULL, step TEXT NOT NULL DEFAULT '', parked_from TEXT, parked_reason TEXT,
  cost_usd REAL NOT NULL DEFAULT 0, policy_sha TEXT, data TEXT NOT NULL DEFAULT '{}',
  created TEXT NOT NULL, updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, work_item TEXT, actor TEXT NOT NULL,
  event TEXT NOT NULL, detail TEXT NOT NULL, policy TEXT, hash TEXT);
"""
GENESIS = "0" * 64


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_ulid() -> str:
    t, rnd = int(time.time() * 1000), int.from_bytes(os.urandom(10), "big")
    n, out = (t << 80) | rnd, ""
    for _ in range(26):
        out = ULID_ALPHABET[n & 31] + out
        n >>= 5
    return out


def row_hash(prev: str, r) -> str:
    """Satırın hash'i: önceki satırın hash'i ve satırın bütün alanları. `detail` saklandığı metinle girer."""
    return hashlib.sha256((prev + "\n" + json.dumps([r["seq"], r["ts"], r["work_item"], r["actor"], r["event"], r["detail"], r["policy"]], ensure_ascii=False)).encode()).hexdigest()


def broken(db: sqlite3.Connection, heads: dict[int, str] | None = None) -> list[str]:
    """Zincirin koptuğu yerler; sağlamsa boş. `heads`: dışarıya (GitHub) yazılmış seq -> hash çiftleri."""
    out, prev, last, seen = [], GENESIS, 0, {}
    for r in db.execute("SELECT * FROM audit ORDER BY seq"):
        if r["seq"] != last + 1:
            out.append(f"seq {last + 1}–{r['seq'] - 1} yok")
        if row_hash(prev, r) != r["hash"]:
            out.append(f"seq {r['seq']} ({r['event']}) değişmiş ya da önceki satır eksik")
        prev, last = r["hash"] or "", r["seq"]
        if heads and last in heads:
            seen[last] = prev
    for seq, h in sorted((heads or {}).items()):
        if seen.get(seq) != h:
            out.append(f"seq {seq} GitHub'a yazılan hash ile uyuşmuyor" if seq in seen else f"seq {seq} GitHub'da var, burada yok")
    return out


class WorkItem:
    def __init__(self, row: sqlite3.Row):
        self.__dict__.update(dict(row))
        self.data: dict = json.loads(row["data"])

    def __repr__(self) -> str:
        return f"<{self.id} {self.state}/{self.step}>"


class Store:
    def __init__(self, home: Path):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.home / "factory.db", check_same_thread=False, timeout=30)   # erişimi Orchestrator.turn sıralar; CLI aynı anda okuyup yazabilir
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        old = self.db.execute("SELECT sql FROM sqlite_master WHERE name = 'work_items'").fetchone()[0]
        if "UNIQUE(repo, issue)" in old:   # yeniden açılan issue'ya yeni iş açılabilsin: eski kısıt tablo yenilenerek kalkar, satırlar aynen taşınır
            self.db.executescript("BEGIN; ALTER TABLE work_items RENAME TO work_items_old;" + SCHEMA
                                  + "INSERT INTO work_items SELECT * FROM work_items_old; DROP TABLE work_items_old; COMMIT;")
        self.audit_file = self.home / "audit.jsonl"
        self.policy_sha: str | None = None   # koşan factory-policy commit'i; her audit satırına yazılır
        self.link()

    # --- work item'lar ---------------------------------------------------------------
    def create(self, project: str, repo: str, issue: int, policy_sha: str) -> WorkItem:
        wid = "WI-" + new_ulid()
        self.db.execute("INSERT INTO work_items (id, project, repo, issue, state, policy_sha, created, updated) VALUES (?,?,?,?,?,?,?,?)",
                        (wid, project, repo, issue, "intent", policy_sha, now(), now()))
        self.db.commit()
        self.audit(wid, "orchestrator", "work_item.created", {"repo": repo, "issue": issue, "policy_sha": policy_sha})
        return self.get(wid)

    def get(self, wid: str) -> WorkItem | None:
        row = self.db.execute("SELECT * FROM work_items WHERE id = ?", (wid,)).fetchone()
        return WorkItem(row) if row else None

    def by_issue(self, repo: str, issue: int) -> WorkItem | None:
        """Issue'nun son işi: kapatılıp yeniden açılan issue'nun birden çok işi olabilir."""
        row = self.db.execute("SELECT * FROM work_items WHERE repo = ? AND issue = ? ORDER BY created DESC, rowid DESC", (repo, issue)).fetchone()
        return WorkItem(row) if row else None

    def project_cost(self, project: str) -> float:
        """Projenin bütün işlerinin (iptal edilenler dahil) ve teşhislerin toplam maliyeti. Teşhis işin kendi bütçesinden düşmez."""
        return self.db.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM work_items WHERE project = ?", (project,)).fetchone()[0] + self.db.execute(
            "SELECT COALESCE(SUM(json_extract(detail, '$.cost_usd')), 0) FROM audit WHERE event IN ('diagnosis.finished', 'diagnosis.failed') AND json_extract(detail, '$.project') = ?", (project,)).fetchone()[0]

    def all(self, active_only: bool = False) -> list[WorkItem]:
        q = "SELECT * FROM work_items" + (" WHERE NOT (state = 'cancelled' AND step = '') AND NOT (state = 'deployed_test' AND step = 'done')" if active_only else "") + " ORDER BY created"
        return [WorkItem(r) for r in self.db.execute(q)]

    def save(self, wi: WorkItem) -> None:
        self.db.execute("UPDATE work_items SET state=?, step=?, parked_from=?, parked_reason=?, cost_usd=?, data=?, updated=? WHERE id=?",
                        (wi.state, wi.step, wi.parked_from, wi.parked_reason, wi.cost_usd, json.dumps(wi.data, ensure_ascii=False), now(), wi.id))
        self.db.commit()

    def transition(self, wi: WorkItem, state: str, step: str = "", reason: str = "") -> None:
        assert state in STATES, state
        old = f"{wi.state}/{wi.step}"
        wi.state, wi.step = state, step
        self.save(wi)
        self.audit(wi.id, "orchestrator", "transition", {"from": old, "to": f"{state}/{step}", "reason": reason})

    # --- audit log -----------------------------------------------------------------------
    def link(self) -> None:
        """Zincire girmemiş satırları (bu sürümden öncekiler) sırayla zincire ekler; hash'i olan satıra dokunmaz."""
        have = {r[1] for r in self.db.execute("PRAGMA table_info(audit)")}
        for col in ("policy", "hash"):
            if col not in have:
                self.db.execute(f"ALTER TABLE audit ADD COLUMN {col} TEXT")
        first = self.db.execute("SELECT MIN(seq) FROM audit WHERE hash IS NULL").fetchone()[0]
        if first is None:
            return
        self.db.execute("BEGIN IMMEDIATE")
        prev, new = self.head(first)[1], []
        for r in self.db.execute("SELECT * FROM audit WHERE seq >= ? ORDER BY seq", (first,)):
            prev = r["hash"] or row_hash(prev, r)
            if not r["hash"]:
                new.append((prev, r["seq"]))
        self.db.executemany("UPDATE audit SET hash = ? WHERE seq = ?", new)
        self.db.commit()
        self.audit(None, "orchestrator", "audit.linked", {"from": first, "rows": len(new)})   # zincirin bu satırlar için ne zaman başladığı görünür

    def head(self, before: int | None = None) -> tuple[int, str]:
        """Zincirin son halkası: (seq, hash)."""
        r = self.db.execute("SELECT seq, hash FROM audit WHERE seq < ? ORDER BY seq DESC LIMIT 1", (before or 1 << 62,)).fetchone()
        return (r["seq"], r["hash"] or "") if r else (0, GENESIS)

    def audit(self, work_item: str | None, actor: str, event: str, detail: dict | None = None) -> None:
        rec = {"ts": now(), "work_item": work_item, "actor": actor, "event": event, "detail": detail or {}}
        if self.db.in_transaction:
            self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")   # CLI de yazar: iki süreç aynı halkaya bağlanamaz
        try:
            seq, prev = self.head()
            row = rec | {"seq": seq + 1, "detail": json.dumps(rec["detail"], ensure_ascii=False), "policy": self.policy_sha}
            row["hash"] = row_hash(prev, row)
            self.db.execute("INSERT INTO audit (seq, ts, work_item, actor, event, detail, policy, hash) VALUES (:seq, :ts, :work_item, :actor, :event, :detail, :policy, :hash)", row)
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        rec |= {"seq": row["seq"], "policy": self.policy_sha, "hash": row["hash"]}
        with open(self.audit_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"[{rec['ts'][11:19]}] {work_item or '-':30} {actor:14} {event} {json.dumps(rec['detail'], ensure_ascii=False)[:220]}", flush=True)

    def backup_dir(self) -> Path:
        """Başka bir diskte olmalıdır; varsayılan kayıtların yanıdır ve yalnızca dosya bozulmasına karşı korur."""
        return Path(os.environ.get("FACTORY_BACKUP_DIR") or self.home / "backups")

    def backup(self, keep: int) -> Path:
        """factory.db'nin (işler ve audit log) tutarlı kopyası. Kopya açılıp doğrulanır; en yeni `keep` tanesi kalır."""
        d = self.backup_dir()
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"factory-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}.db"
        self.copy_to(f)
        for old in sorted(d.glob("factory-*.db"))[:-max(keep, 1)]:
            old.unlink()
        return f

    def copy_to(self, f: Path) -> None:
        """Veritabanının doğrulanmış kopyasını `f`'ye yazar; yarım kopya hiçbir zaman `f` adıyla görünmez."""
        tmp = f.with_suffix(".tmp")
        copy = sqlite3.connect(tmp)
        try:
            self.db.backup(copy)
            n = "SELECT COUNT(*) FROM audit"
            if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or copy.execute(n).fetchone()[0] != self.db.execute(n).fetchone()[0]:
                raise RuntimeError(f"yedek doğrulanamadı: {tmp}")
        finally:
            copy.close()
        tmp.replace(f)

    def last_event(self, event: str) -> dict | None:
        row = self.db.execute("SELECT * FROM audit WHERE event = ? ORDER BY seq DESC LIMIT 1", (event,)).fetchone()
        return dict(row) | {"detail": json.loads(row["detail"])} if row else None

    def audit_rows(self, work_item: str | None = None, limit: int = 200) -> list[dict]:
        q, args = "SELECT * FROM audit", ()
        if work_item:
            q, args = q + " WHERE work_item = ?", (work_item,)
        rows = self.db.execute(q + " ORDER BY seq DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(r) | {"detail": json.loads(r["detail"])} for r in reversed(rows)]
