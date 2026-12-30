"""Fabrikayı izleme: açık işler, okunur olay günlüğü ve fabrikanın sağlığı. Kayıtları salt okunur açar; koşan orchestrator'ı etkilemez.

  python -m orchestrator status [REF] [--all]                       açık işler: nerede, ne kadardır, neyi bekliyor | bir işin günlüğü
  python -m orchestrator log [REF] [--since 2h] [--problems] [-f]   okunur olay günlüğü; -f yeni olayları yazmaya devam eder
  python -m orchestrator health                                     orchestrator yaşıyor mu, takılan iş, hata, yedek ve disk (sorun varsa çıkış kodu 1)
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import chain
from .store import Store

HEARTBEAT = "heartbeat.json"
QUIET = {"gate_policy.dispatched", "acceptance.dispatched", "holdout.dispatched", "screens.shown", "backup.written", "audit.anchored", "audit.verified", "records.published",
         "session.copies_dropped", "session.started", "runner.available"}
PROBLEMS = {"error", "signal.raised", "runner.started", "diagnosis.finished", "diagnosis.failed", "merge.refused", "gate.foreign", "runner.unavailable", "usage.limited", "disk.low", "chain.gap"}
WAITS = {"spec/": "onayını", "spec/gate": "gate-policy'yi", "intent/lint": "intent-lint'i", "intent/waiting_answer": "cevabını", "tests_red/ci": "CI'ı", "build/ci": "CI'ı", "verify/gate": "merge'i",
         "merged_test/": "test deploy'unu", "parked/": "kararını (park)"}


def readonly(home: Path) -> Store:
    """Store'un salt okunur hâli: schema kurmaz, zincire satır eklemez."""
    s = Store.__new__(Store)
    s.home, s.policy_sha, s.audit_file = Path(home), None, Path(home) / "audit.jsonl"
    s.db = sqlite3.connect((s.home / "factory.db").resolve().as_uri() + "?mode=ro", uri=True)
    s.db.row_factory = sqlite3.Row
    return s


def ago(ts: str, now: datetime) -> float:
    return (now - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds() / 60


def span(minutes: float) -> str:
    m = int(max(0, minutes))
    return f"{m} dk" if m < 120 else f"{m // 60} sa {m % 60} dk" if m < 48 * 60 else f"{m // 1440} gün"


def since(text: str, now: datetime) -> str:
    """`30m`, `2h`, `3d` ya da ISO tarih -> karşılaştırılabilir UTC metni."""
    if m := re.fullmatch(r"(\d+)([mhd])", text):
        return (now - timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[m[2]]: int(m[1])})).isoformat(timespec="seconds")
    d = datetime.fromisoformat(text)
    return (d if d.tzinfo else d.astimezone()).astimezone(timezone.utc).isoformat(timespec="seconds")


# --- açık işler -----------------------------------------------------------------------------
def overview(store: Store, now: datetime) -> list[dict]:
    out = []
    active = store.all(active_only=True)
    for w in active:
        rows = store.audit_rows(w.id, 1_000_000)
        moved = next((r for r in reversed(rows) if r["event"] == "transition"), rows[0] if rows else None)
        running = {}
        for r in rows:
            if r["event"] == "session.started":
                running[(r["actor"], r["detail"].get("repo"))] = r
            elif r["event"] == "session.finished":
                running.pop(next((k for k in running if k[0] == r["actor"]), None), None)
        busy = [(k[0], span(ago(r["ts"], now))) for k, r in running.items() if r["seq"] > (moved["seq"] if moved else 0)]
        at = f"{w.state}/{w.step}"
        reason = (moved or {"detail": {}})["detail"].get("reason") or ""
        if w.step == "queued" and (ids := w.data.get("waits_for")):   # geçişin nedeni sıraya girdiği andandır; beklenen iş sonra değişebilir (conduit-hub#606)
            jobs = {j.data.get("change_id"): f"#{j.issue}" for j in active if j.repo == w.repo}
            reason = "beklediği iş: " + ", ".join(jobs.get(i, i) for i in ids)
        doing = " + ".join(f"{a} çalışıyor ({t})" for a, t in busy) or (f"sırada: {reason}" if w.step == "queued" else f"{WAITS[at]} bekliyor" if at in WAITS else "ilerliyor")
        warn = [r["detail"].get("rule") for r in rows if r["event"] == "signal.raised"]
        out.append({"issue": f"{w.repo.split('/')[1]}#{w.issue}", "change": w.data.get("change_id") or "", "at": at, "minutes": ago(moved["ts"], now) if moved else 0, "doing": doing, "cost": w.cost_usd,
                    "warnings": warn, "parked": w.parked_reason or "" if w.state == "parked" else "", "last": rows[-1]["ts"] if rows else w.updated, "id": w.id})
    return out


def show_overview(jobs: list[dict]) -> str:
    if not jobs:
        return "Süren iş yok."
    lines = [f"{'İŞ':18} {'NEREDE':22} {'SÜREDİR':>11} {'USD':>6}  NE OLUYOR"]
    for j in jobs:
        lines.append(f"{j['issue']:18} {j['at']:22} {span(j['minutes']):>11} {j['cost']:6.2f}  {j['doing']}" + (f"  ⚠️ {len(j['warnings'])} uyarı" if j["warnings"] else "")
                     + (f"\n{'':20}{j['parked'][:200]}" if j["parked"] else ""))
    return "\n".join(lines)


# --- günlük -------------------------------------------------------------------------------------
def line(r: dict, wi) -> str:
    """Bir audit satırının okunur hâli; karar zincirindeki anlatımı varsa o kullanılır."""
    d, e = r["detail"], r["event"]
    text = chain.step(r, wi, {r["seq"]: d.get("kind") or "work"}) if wi else None
    if text:
        text = text[0]
    elif e == "transition":
        text = f"{d.get('from')} → {d.get('to')}" + (f" ({str(d['reason'])[:160]})" if d.get("reason") else "")
    elif e == "session.finished":
        text = f"{r['actor']} bitti: {'tamam' if d.get('ok') else 'hata ' + str(d.get('error'))[:160]}, {(d.get('seconds') or 0) / 60:.1f} dk, {d.get('cost_usd') or 0:.2f} USD" \
            + (f", en uzun komut {d['waited']['longest'] / 60:.1f} dk" if (d.get("waited") or {}).get("longest", 0) >= 60 else "")
    else:
        text = f"{e} {json.dumps(d, ensure_ascii=False)[:200]}" if d else e
    when = datetime.fromisoformat(r["ts"]).astimezone()
    return f"{r['seq']:>6} {when:%d.%m %H:%M:%S} {(wi.repo.split('/')[1] + '#' + str(wi.issue)) if wi else '-':18} {' '.join(str(text).split())}"


def events(store: Store, wid: str | None, after_ts: str, after_seq: int, problems: bool, everything: bool) -> list[dict]:
    q, args = "SELECT * FROM audit WHERE seq > ? AND ts >= ?", [after_seq, after_ts]
    if wid:
        q, args = q + " AND work_item = ?", args + [wid]
    rows = [dict(r) | {"detail": json.loads(r["detail"])} for r in store.db.execute(q + " ORDER BY seq", args)]
    if problems:
        return [r for r in rows if r["event"] in PROBLEMS or r["event"] == "session.finished" and not r["detail"].get("ok") or r["event"] == "transition" and str(r["detail"].get("to")).startswith("parked")
                or r["event"] in ("ci.result", "acceptance.result") and r["detail"].get("conclusion") != "success" or r["event"] == "verdict" and not r["detail"].get("pass")
                or r["event"] == "chain.checked" and not r["detail"].get("ok")]
    return rows if everything else [r for r in rows if r["event"] not in QUIET]


def log(home: Path, ref: str = "", start: str = "", problems: bool = False, everything: bool = False, follow: bool = False, poll: float = 3, out=print) -> int:
    store, now = readonly(home), datetime.now(timezone.utc)
    wi = chain.find(store, ref) if ref else None
    if ref and not wi:
        out("bu numaraya ya da SHA'ya uyan iş yok")
        return 1
    seq, begin, jobs = 0, since(start, now) if start else "" if ref else since("24h", now), {}
    while True:
        for r in events(store, wi.id if wi else None, begin, seq, problems, everything):
            w = r["work_item"] and (jobs.get(r["work_item"]) or jobs.setdefault(r["work_item"], store.get(r["work_item"])))
            out(line(r, w or None))
        seq = store.head()[0]
        if not follow:
            return 0
        time.sleep(poll)


# --- sağlık ------------------------------------------------------------------------------------------
def beat(home: Path, running: list[str], started: float, policy_sha: str | None, runner_down: str = "") -> None:
    """Her tick'in sonunda yazılır: süreç açık ama takılmışsa dosya eskir."""
    f = Path(home) / HEARTBEAT
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tick_seconds": round(time.time() - started, 1), "running": running, "policy_sha": policy_sha, "runner_down": runner_down}), encoding="utf-8")
    try:
        tmp.replace(f)
    except OSError:   # Windows: dosya o anda okunuyorsa bir sonraki tick yazar
        tmp.unlink(missing_ok=True)


def health(store: Store, limits: dict, now: datetime, free_gb: float | None = None) -> list[tuple[bool, str]]:
    h, lim, out = limits.get("health") or {}, limits["orchestrator"], []
    f = store.home / HEARTBEAT
    hb = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None
    age = ago(hb["ts"], now) if hb else None
    out.append((age is not None and age <= h.get("heartbeat_minutes", 5), "orchestrator: " + ("hiç kalp atışı yok" if age is None else f"son tick {span(age)} önce, sürdü {hb['tick_seconds']:g} sn; çalışan adım: {len(hb['running'])}")))
    down = (hb or {}).get("runner_down")
    out.append((not down, "agent'ların çalıştığı Docker: " + (f"{span(ago(down, now))} önceden beri kapalı, işler bekliyor" if down else "sorun yok")))
    stuck = [j for j in overview(store, now) if ago(j["last"], now) > h.get("silent_minutes", 45) and j["at"] not in ("spec/", "intent/waiting_answer", "parked/") and not j["at"].endswith("queued")]
    out.append((not stuck, "sessiz kalan iş: " + (", ".join(f"{j['issue']} ({j['at']}, {span(ago(j['last'], now))})" for j in stuck) or "yok")))
    n = store.db.execute("SELECT COUNT(*) FROM audit WHERE event = 'error' AND ts >= ?", (since("60m", now),)).fetchone()[0]
    out.append((n < h.get("errors_per_hour", 5), f"son bir saatte hata: {n}"))
    last = {e: store.last_event(e) for e in ("backup.written", "audit.anchored")}
    ended = store.db.execute("SELECT MAX(ts) FROM audit WHERE event = 'chain.checked'").fetchone()[0]
    b = last["backup.written"]
    out.append((not ended or bool(b) and b["ts"] >= ended[:10], "son yedek: " + (f"{span(ago(b['ts'], now))} önce" if b else "yok")))
    top, a = store.head()[0], last["audit.anchored"]
    late = store.db.execute("SELECT MIN(ts) FROM audit WHERE seq > ? AND event NOT IN ('audit.anchored', 'audit.verified', 'records.published', 'backup.written', 'session.copies_dropped')",
                            (a["detail"]["seq"] if a else 0,)).fetchone()[0]
    out.append((not late or ago(late, now) <= 3 * (lim.get("records_anchor_minutes") or 60), f"GitHub'a yazılan son halka: {a['detail']['seq'] if a else 'yok'} / {top}"))
    free = free_gb if free_gb is not None else shutil.disk_usage(store.home).free / 1e9
    out.append((free >= lim.get("disk_free_gb", 5), f"kayıt diskinde boş yer: {free:.1f} GB"))
    return out
