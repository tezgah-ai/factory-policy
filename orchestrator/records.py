"""Biten işlerin kalıcı kaydı: private kayıt reposuna iş başına audit log, CI raporları ve kayıt veritabanının kopyası.

  jobs/<hub>/<issue>-<change>/work-item.json      iş kaydı
  jobs/<hub>/<issue>-<change>/audit.jsonl         işin audit log'u
  jobs/<hub>/<issue>-<change>/trace.md, trace.json   karar zinciri (chain.py)
  jobs/<hub>/<issue>-<change>/sessions/<ad>.jsonl.gz agent'ların dökümü; kimlik bilgisi geçen döküm yazılmaz
  jobs/<hub>/<issue>-<change>/reports/<n>-<repo>-<tür>-<koşu>/   CI artifact'inin dosyaları
  db/factory.db                                   son kopya; eskileri git geçmişindedir
  chain/heads.jsonl                               audit log'un hash zincirinin halkaları: operator makinesindeki kayıt değişirse buradan anlaşılır

GitHub artifact'leri 14 günde siler. Hata hiçbir işi tutmaz; aktarım sonraki tick'lerde yeniden denenir.
Repoya operator'ın kimliği yazar: hiçbir rol App'i bu repoya erişmez.
"""
from __future__ import annotations

import gzip
import json
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from checks.common.github import GitHub, GitHubError

from . import chain, sessions
from .gitops import Repo
from .store import WorkItem, now

RETRY_SECONDS = 600
HEADS = "chain/heads.jsonl"


def job_dir(wi: WorkItem) -> str:
    change = re.sub(r"[^A-Za-z0-9._-]", "-", wi.data.get("change_id") or "")
    return f"jobs/{wi.repo.split('/')[1]}/{wi.issue:04d}" + (f"-{change}" if change else "")


def runs(wi: WorkItem, rows: list[dict]) -> list[tuple[str, str, int, str]]:
    """Audit log'daki CI koşuları, sırayla: (repo, tür, koşu ID'si, artifact adı)."""
    out = []
    for r in rows:
        d, kind = r["detail"], {"ci.result": "ci", "acceptance.result": "acceptance", "holdout.result": "holdout"}.get(r["event"])
        if kind and d.get("run"):
            repo = d.get("repo") or wi.repo
            if kind == "holdout":
                repo = (wi.data.get("holdout") or {}).get("repo") or repo
            out.append((repo, kind, int(str(d["run"]).rstrip("/").split("/")[-1]), "holdout-reports" if kind == "holdout" else "factory-reports"))
    if wi.data.get("deploy_run"):
        out.append((wi.repo, "deploy", int(wi.data["deploy_run"].rstrip("/").split("/")[-1]), "factory-deploy"))
    return list(dict.fromkeys(out))


def export(o, wi: WorkItem, dest: Path) -> dict:
    """İşin kaydını `dest` klasörüne yazar. Silinmiş artifact'ler `missing` listesine girer; başka hata yükselir."""
    rows = o.store.audit_rows(wi.id, 1_000_000)
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    (dest / "audit.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    o.gh.token   # App token'ı thread'lerden önce hazırlanır

    def fetch(job) -> str | None:
        i, (repo, kind, run, name) = job
        sub = f"{i:02d}-{repo.split('/')[1]}-{kind}-{run}"
        try:
            ok = o.reports(repo, run, dest / "reports" / sub, name=name)
            shutil.rmtree(dest / "reports" / sub / "evidence", ignore_errors=True)   # görüntüler issue'dadır; kayıt reposunu büyütmez
        except GitHubError as e:
            if e.status not in (404, 410):
                raise
            ok = False
        return None if ok else sub
    todo = list(enumerate(runs(wi, rows), 1))
    with ThreadPoolExecutor(4) as pool:
        missing = [m for m in pool.map(fetch, todo) if m]
    info = {k: getattr(wi, k) for k in ("id", "project", "repo", "issue", "state", "step", "cost_usd", "policy_sha", "created", "updated")}
    (dest / "work-item.json").write_text(json.dumps(info | {"data": wi.data, "missing_reports": missing}, ensure_ascii=False, indent=2), encoding="utf-8")
    t = chain.trace(o.store, wi, o.approvers())
    (dest / "trace.md").write_text(chain.markdown(t), encoding="utf-8")
    (dest / "trace.json").write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"reports": len(todo) - len(missing), "missing": missing, "sessions": export_sessions(o, rows, dest / "sessions")}


def export_sessions(o, rows: list[dict], dest: Path) -> int:
    """Agent'ların dökümleri. Audit log'daki özet (`evidence.transcript`) bu dosyaların açılmış hâliyle karşılaştırılır."""
    if not o.policy.limits["orchestrator"].get("records_transcripts"):
        return 0
    n = 0
    for name in dict.fromkeys(r["detail"].get("session") for r in rows if r["event"] in ("session.finished", "diagnosis.finished")):
        for i, f in enumerate(chain.transcripts(o.home / "sessions" / name) if name else []):
            data = f.read_bytes()
            if sessions.leaked(data.decode("utf-8", "replace")):
                continue
            dest.mkdir(parents=True, exist_ok=True)
            (dest / f"{name.removeprefix(rows[0]['work_item'] + '-')}{f'-{i}' if i else ''}.jsonl.gz").write_bytes(gzip.compress(data, mtime=0))
            n += 1
    return n


def drop_copies(o, rows: list[dict]) -> int:
    """Kaydı yayımlanan işin session'larındaki repo kopyaları (`repo/`, `context/`) silinir; aynı içerik git'tedir.
    Görev, girdi, çıktı ve döküm kalır. Dönen değer: boşalan MB."""
    if not o.policy.limits["orchestrator"].get("drop_session_copies"):
        return 0
    root, size = (o.home / "sessions").resolve(), 0
    for name in {r["detail"].get("session") for r in rows if r["event"] in ("session.finished", "diagnosis.finished")} - {None, ""}:
        ws = (root / name).resolve()
        if ws.parent != root:
            continue
        for d in (ws / "repo", ws / "context"):
            if d.is_dir() and not d.is_symlink() and not d.is_junction():
                size += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
                shutil.rmtree(d, ignore_errors=True)
    return size // 1_000_000


class Records:
    def __init__(self, o, gh: GitHub | None = None):
        self.o, self._gh, self._next, self._error, self._disk = o, gh, 0.0, "", 0.0

    def watch_disk(self) -> None:
        """Kayıtların durduğu diskte yer azaldıysa saatte bir yazılır; işi durdurmaz."""
        least = self.o.policy.limits["orchestrator"].get("disk_free_gb", 0)
        if not least or time.time() < self._disk:
            return
        free = shutil.disk_usage(self.o.home).free / 1e9
        if free < least:
            self._disk = time.time() + 3600
            self.o.store.audit(None, "orchestrator", "disk.low", {"free_gb": round(free, 2), "limit_gb": least})

    @property
    def gh(self) -> GitHub:
        if self._gh is None:
            self._gh = GitHub()   # operator
        return self._gh

    def pending(self) -> list[WorkItem]:
        return [w for w in self.o.store.all() if ((w.state == "cancelled" and not w.step) or (w.state == "deployed_test" and w.step == "done")) and not w.data.get("records")]

    def anchor_due(self, minutes: float) -> bool:
        """Son halkadan beri yeni satır var ve süre doldu mu? Boştaki orchestrator commit üretmez."""
        if not minutes:
            return False
        last = self.o.store.last_event("audit.anchored")
        if not last:
            return True
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(last["ts"])).total_seconds() / 60
        return age >= minutes and self.o.store.db.execute(
            "SELECT 1 FROM audit WHERE seq > ? AND event NOT IN ('audit.anchored', 'audit.verified', 'records.published', 'backup.written') LIMIT 1", (last["detail"]["seq"],)).fetchone() is not None

    def anchors(self) -> tuple[dict[int, str], list[str]]:
        """GitHub'a yazılmış halkalar ve kayıt reposunun geçmişinin zorla değiştirildiği anlar."""
        full = f"{self.o.org}/{self.o.policy.limits['orchestrator']['records_repo']}"
        raw = self.gh.request("GET", f"repos/{full}/contents/{HEADS}", accept="application/vnd.github.raw+json", raw=True).decode("utf-8")
        forced = [f"{a['timestamp']} {(a.get('actor') or {}).get('login')}" for a in self.gh.paginate(f"repos/{full}/activity", params={"ref": "refs/heads/main", "activity_type": "force_push"})]
        return {r["seq"]: r["hash"] for r in map(json.loads, raw.splitlines()) if r}, forced

    def publish(self) -> int:
        """Bekleyen kayıtları tek commit'te aktarır; aktarılan iş sayısını döndürür. Tick başına en çok `records_per_tick` iş."""
        lim = self.o.policy.limits["orchestrator"]
        ready = lim["records_repo"] and time.time() >= self._next
        todo = self.pending()[:lim["records_per_tick"]] if ready else []
        if not todo and not (ready and self.anchor_due(lim.get("records_anchor_minutes", 0))):
            return 0
        full = f"{self.o.org}/{lim['records_repo']}"
        try:
            if not self.gh.get(f"repos/{full}")["private"]:   # kayıtlar holdout senaryolarının adlarını taşır
                raise RuntimeError(f"{full} private değil; kayıt yazılmadı")
            repo, done = Repo(full, self.o.home, self.gh.token), {}
            repo.sync()

            def apply(wt: Path) -> None:
                for w in todo:
                    done[w.id] = export(self.o, w, wt / job_dir(w))
                if todo:
                    (wt / "db").mkdir(exist_ok=True)
                    self.o.store.copy_to(wt / "db" / "factory.db")
                (wt / HEADS).parent.mkdir(exist_ok=True)
                with open(wt / HEADS, "a", encoding="utf-8", newline="\n") as f:
                    f.write(json.dumps({"seq": seq, "hash": head, "ts": now()}) + "\n")
            seq, head = self.o.store.head()
            sha = repo.commit_and_push("main", "origin/main", apply, ("kayıt: " + ", ".join(f"{w.repo.split('/')[1]}#{w.issue}" for w in todo) if todo else f"audit zinciri: seq {seq}") + "\n",
                                       ("factory records", self.o.policy.identity["bootstrap_commit_email"]),
                                       only=[HEADS, "db/", *(f"{job_dir(w)}/" for w in todo)])   # repo büyüdükçe bütün dosyaları açmak dakikalar alır
        except Exception as e:
            self._next, err = time.time() + RETRY_SECONDS, f"{type(e).__name__}: {e}"[:300]
            if err != self._error:   # aynı hata ardı ardına bir kez yazılır
                self.o.store.audit(None, "orchestrator", "error", {"where": "records", "error": err})
            self._error = err
            return 0
        self._error = ""
        self.o.store.audit(None, "orchestrator", "audit.anchored", {"seq": seq, "hash": head, "repo": full, "commit": sha})
        for w in todo:
            w.data["records"] = {"commit": sha, "at": now()}
            self.o.store.save(w)
            self.o.store.audit(w.id, "orchestrator", "records.published", {"repo": full, "commit": sha, "path": job_dir(w)} | done[w.id])
            if freed := drop_copies(self.o, self.o.store.audit_rows(w.id, 1_000_000)):
                self.o.store.audit(w.id, "orchestrator", "session.copies_dropped", {"mb": freed})
        return len(todo)
