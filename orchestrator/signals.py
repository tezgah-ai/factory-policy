"""Fabrikanın kendi aksamalarını fark etmesi: audit log'dan kuralla çıkan uyarılar ve nedenini araştıran agent.

Uyarı yalnızca haber verir: hiçbir işin state'ini, bütçesini ya da sırasını değiştirmez. Teşhis agent'ı (`diagnostician`) hiçbir yere
yazamaz; bulduğu nedeni ve önerisini orchestrator issue'ya yorum olarak yazar. Fabrika kendi kurallarını değiştirmez, kararı insan verir.
Eşikler, kuralların modu ve teşhis sınırları `limits.yaml` → `signals`'tadır.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import chain, container, sessions
from .store import WorkItem

ROLE, SLOT = "diagnostician", "diagnosis"     # SLOT: `_running` içindeki yeri; drain ve join onu da bekler
WHERE = {"factory": "fabrika", "project": "proje (kod, test ya da spec)", "external": "dış etken (ağ, servis)", "expected": "sorun değil, beklenen durum"}
SURE = {"high": "yüksek", "medium": "orta", "low": "düşük"}
DEPENDS = "önce bitmesi gereken iş"           # `depends_on` beklemesinin nedeni (machine.py): insanın onayladığı bekleme uyarı değildir
HIDDEN = re.compile(r"holdout", re.I)         # holdout senaryoları hiçbir agent'a ve public issue'ya geçmez
NEAR = 15                                    # park'ın nedenini söyleyen uyarı en çok bu kadar dakika önce çıkmıştır
DIGEST, OTHERS = 60_000, 20_000               # uyarının session'ının ve öteki session'ların özet sınırı (karakter)


def when(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def same(text: str) -> str:
    """Aynı hatanın değişen parçaları (SHA, sayı) atılmış hâli."""
    return re.sub(r"\b[0-9a-f]{7,}\b|\d+", "#", text)[:200]


def cause(text: str) -> str:
    """Aynı nedenli uyarıları tanıyan özet: hangi işte, hangi agent'ta çıktığı önemsizdir."""
    return hashlib.sha256(same(text).encode()).hexdigest()[:12]


def plain(text, limit: int) -> str:
    """Agent'ın metni yoruma yazılırken kimseye bildirim gitmez, HTML ve komut sayılmaz."""
    text = str(text or "").strip()
    text = text[:limit] + (" …" if len(text) > limit else "")
    return text.replace("<", "&lt;").replace("@", "@\u200b")


def where_from(session: str, wi: str, role: str) -> str:
    """`<iş>-<rol>-<repo>-<zaman>` adındaki session'ın reposu; tek repolu işte boştur."""
    m = re.fullmatch(r"(?:(.+)-)?\d+(?:-\d+)?", session.removeprefix(f"{wi}-{role}-"))
    return m[1] or "" if m else ""


def find(rows: list[dict], waiting: list[tuple[WorkItem, dict]], rules: dict, now: datetime, timeout_minutes: float, queued: list[tuple[WorkItem, dict]] = ()) -> list[dict]:
    """Audit satırlarından (seq sırasıyla) ve onayda ya da sırada bekleyen işlerden uyarılar. `key` aynı uyarının ikinci kez yazılmasını önler."""
    out, errors = [], defaultdict(list)

    def hit(rule: str, r: dict, key, text: str, **more) -> None:
        if rules.get(rule, {}).get("mode", "observe") != "off":
            out.append({"rule": rule, "work_item": r["work_item"], "key": f"{rule}:{key}", "ts": r["ts"], "text": text, **more})
    for r in rows:
        e, d = r["event"], r["detail"]
        if not r["work_item"]:
            continue
        if e == "session.finished" and r["actor"] != ROLE:
            session, minutes, err = d.get("session") or "", (d.get("seconds") or 0) / 60, str(d.get("error") or "")
            repo = where_from(session, r["work_item"], r["actor"])
            who = f"`{r['actor']}`" + (f" ({repo})" if repo else "")
            if err == "session timeout":
                hit("session_timeout", r, r["seq"], f"{who} {timeout_minutes:g} dakikalık süre sınırına takıldı; bu session'da yazdığı kayboldu.", session=session)
            elif sessions.usage_limited(err):   # hesap sınırı: orchestrator bekler ve işe kendisi yazar (`usage.limited`)
                continue
            elif not d.get("ok"):
                hit("session_failed", r, hashlib.sha256(f"{r['actor']}{repo}{same(err)}".encode()).hexdigest()[:12], f"{who} hatayla bitti: {err[:300]}", session=session, cause=cause(err))
            elif minutes > rules.get("session_near_limit", {}).get("minutes", 25):
                hit("session_near_limit", r, r["seq"], f"{who} {minutes:.0f} dakika sürdü; sınır {timeout_minutes:g} dakika.", session=session)
            elif (w := d.get("waited") or {}).get("longest", 0) > 60 * rules.get("session_waiting", {}).get("minutes", 5):
                hit("session_waiting", r, r["seq"], f"{who} tek bir komutu {w['longest'] / 60:.0f} dakika bekledi: `{w.get('command')}`. Session'ın {minutes:.0f} dakikasının {w['seconds'] / 60:.0f} dakikası komut beklemeyle geçti.", session=session)
        elif e == "error":
            cfg, text = rules.get("error_repeated", {}), str(d.get("error"))
            k = (r["work_item"], same(text))
            errors[k] = [t for t in errors[k] if when(r["ts"]) - t <= timedelta(minutes=cfg.get("minutes", 10))] + [when(r["ts"])]
            if len(errors[k]) >= cfg.get("times", 3):
                hit("error_repeated", r, hashlib.sha256(k[1].encode()).hexdigest()[:12], f"Aynı hata {cfg.get('minutes', 10)} dakikada {len(errors[k])} kez tekrarlandı: {text[:300]}", cause=cause(text))
        elif e == "code.unchanged" and d.get("red"):
            hit("red_not_code", r, r["seq"], f"Kodu yazan agent sorunun kodda olmadığını söyledi, ama bu commit'in `ci`'ı kırmızı: {', '.join(d['red'])}.")
        elif e == "runner.unavailable" and not d.get("role"):
            hit("runner_down", r, r["seq"], "Docker kapalı ve başlatılamadı; hiçbir agent çalışamıyor. Docker açılınca işler kendiliğinden sürer.")
        elif e == "chain.checked" and not d.get("ok"):
            hit("chain_gap", r, r["seq"], "Karar zinciri eksik: " + "; ".join(d.get("gaps") or [])[:400])
        elif e == "transition" and d.get("to") == "parked/":
            near = [s for s in out if s["work_item"] == r["work_item"] and when(r["ts"]) - when(s["ts"]) <= timedelta(minutes=NEAR)]
            if not near:   # nedeni zaten uyarı olduysa ikincisi yazılmaz
                hit("parked", r, r["seq"], f"İş park edildi: {str(d.get('reason') or '').strip()[:300]}")
    limit = rules.get("approval_waiting", {}).get("minutes", 60)
    for wi, r in waiting:
        if (m := (now - when(r["ts"])).total_seconds() / 60) > limit:
            hit("approval_waiting", {"work_item": wi.id, "ts": r["ts"]}, r["seq"], f"Spec {m:.0f} dakikadır onay bekliyor.")
    limit = rules.get("queue_waiting", {}).get("minutes", 30)
    for wi, r in queued:
        if (m := (now - when(r["ts"])).total_seconds() / 60) > limit:
            hit("queue_waiting", {"work_item": wi.id, "ts": r["ts"]}, r["seq"], f"İş {m:.0f} dakikadır sırada bekliyor: {r['reason'][:300]}")
    first: dict[tuple, dict] = {}
    for s in out:
        first.setdefault((s["work_item"], s["key"]), s)
    return list(first.values())


def waited(state: Path) -> dict:
    """Session'ın komut beklediği süre: toplamı, en uzunu ve o komut. Agent'ın boşuna beklediği yalnızca buradan görünür."""
    total, longest, command = 0.0, 0.0, ""
    end: datetime | None = None   # üst üste binen komutların ortak süresi bir kez sayılır
    for f in sorted(state.rglob("*.jsonl")) if state.is_dir() else []:
        calls: dict[str, tuple[datetime, str]] = {}
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(line)
                content, ts = rec["message"]["content"], when(rec["timestamp"])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            for c in content if isinstance(content, list) else []:
                if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == "Bash":
                    calls[c["id"]] = (ts, str((c.get("input") or {}).get("command") or ""))
                elif isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in calls:
                    t0, cmd = calls.pop(c["tool_use_id"])
                    s = (ts - t0).total_seconds()
                    total += max((ts - max(t0, end or t0)).total_seconds(), 0)
                    end = max(ts, end or ts)
                    if s > longest:
                        longest, command = s, cmd
    return {"seconds": round(total), "longest": round(longest), "command": " ".join(command.split())[:160]} if longest else {}


def digest(state: Path, limit: int) -> str:
    """Session transcript'inin özeti: agent'ın söyledikleri, çağırdığı araçlar, süreleri ve sonuçlarının sonu."""
    out: list[str] = []
    for f in sorted(state.rglob("*.jsonl")):
        calls: dict[str, tuple[int, datetime]] = {}
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(line)
                content, ts = rec["message"]["content"], when(rec["timestamp"])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            for c in content if isinstance(content, list) else []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "text" and rec.get("type") == "assistant":
                    out.append(f"{ts:%H:%M:%S} AGENT: {c['text'][:600]}")
                elif c.get("type") == "tool_use":
                    calls[c["id"]] = (len(out), ts)
                    out.append(f"{ts:%H:%M:%S} {c['name']} {json.dumps(c.get('input'), ensure_ascii=False)[:240]}")
                elif c.get("type") == "tool_result" and c.get("tool_use_id") in calls:
                    i, t0 = calls.pop(c["tool_use_id"])
                    got = c.get("content")
                    text = got if isinstance(got, str) else " ".join(str(x.get("text", "")) for x in got or [] if isinstance(x, dict))
                    name = out[i].split(" ", 2)[1]
                    out[i] += f"\n    → {(ts - t0).total_seconds():.0f} sn" + (f": …{text[-500:]}" if name.startswith("Bash") or c.get("is_error") else "")
        for i, _ in calls.values():
            out[i] += "\n    → cevap gelmeden session bitti"
    text = "\n".join(out)
    return text if len(text) <= limit else text[:limit // 4] + "\n\n… (ortası çıkarıldı) …\n\n" + text[-(limit * 3 // 4):]


class Signals:
    def __init__(self, o):
        self.o = o

    @property
    def cfg(self) -> dict:
        return self.o.policy.limits.get("signals") or {"mode": "off"}

    def events(self, event: str, since: datetime) -> list[dict]:
        q = "SELECT * FROM audit WHERE event = ? AND ts >= ? ORDER BY seq"
        return [dict(r) | {"detail": json.loads(r["detail"])} for r in self.o.store.db.execute(q, (event, since.isoformat(timespec="seconds")))]

    def tick(self) -> None:
        """Yeni uyarıları yazar ve sırası gelen tek bir teşhisi başlatır. Kendi hatası hiçbir işi tutmaz."""
        if self.cfg.get("mode") == "off":
            return
        try:
            self.warn()
            self.diagnose()
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:300]
            if err != getattr(self, "_error", ""):   # aynı hata ardı ardına bir kez yazılır
                self.o.store.audit(None, "orchestrator", "error", {"where": "signals", "error": err})
            self._error = err

    # --- uyarı -------------------------------------------------------------------------------
    def warn(self) -> None:
        o, now = self.o, datetime.now(timezone.utc)
        since = now - timedelta(minutes=self.cfg.get("window_minutes", 60))
        back = since - timedelta(minutes=NEAR)   # bir park'ı bastıran uyarı pencereden önce çıksa da görülür: eski park yeniden uyarı olmaz (conduit-hub#444)
        q = """SELECT * FROM audit WHERE ts >= ? AND (event IN ('session.finished', 'error', 'code.unchanged', 'chain.checked')
               OR event = 'transition' AND json_extract(detail, '$.to') = 'parked/') ORDER BY seq"""
        rows = [dict(r) | {"detail": json.loads(r["detail"])} for r in o.store.db.execute(q, (back.isoformat(timespec="seconds"),))]
        waiting, queued = [], []
        for w in o.store.all(active_only=True):
            if (w.state, w.step) == ("spec", ""):
                r = o.store.db.execute("SELECT seq, ts FROM audit WHERE work_item = ? AND event = 'transition' AND json_extract(detail, '$.to') = 'spec/' ORDER BY seq DESC LIMIT 1", (w.id,)).fetchone()
                waiting += [(w, dict(r))] if r else []
            elif w.step == "queued":
                r = o.store.db.execute("SELECT seq, ts, json_extract(detail, '$.reason') AS reason FROM audit WHERE work_item = ? AND event = 'transition' ORDER BY seq DESC LIMIT 1", (w.id,)).fetchone()
                if r and not (r["reason"] or "").startswith(DEPENDS):
                    queued.append((w, dict(r) | {"reason": r["reason"] or ""}))
        for s in find(rows, waiting, self.cfg.get("rules") or {}, now, o.policy.limits["session"]["timeout_minutes"], queued):
            if s["rule"] not in ("approval_waiting", "queue_waiting") and when(s["ts"]) < since:
                continue
            if HIDDEN.search(s["text"]) or o.store.db.execute("SELECT 1 FROM audit WHERE work_item = ? AND event = 'signal.raised' AND json_extract(detail, '$.key') = ? LIMIT 1",
                                                              (s["work_item"], s["key"])).fetchone():
                continue
            wi = o.store.get(s["work_item"])
            twins = [r for r in self.events("signal.raised", since) if s.get("cause") and r["detail"].get("cause") == s["cause"]]
            if any(r["work_item"] == wi.id for r in twins):   # aynı nedeni bu işe zaten yazdık
                continue
            twin = twins[0] if twins else None
            diagnose = not twin and bool((self.cfg.get("rules") or {}).get(s["rule"], {}).get("diagnose")) and self.room(wi)
            o.comment(wi.repo, wi.issue, f"⚠️ **Fabrika uyarısı** (`{s['rule']}`): {plain(s['text'], 500)}\n\nBu yalnızca bir haberdir, iş durdurulmadı."
                      + (" Nedeni araştırılıyor; sonuç buraya yazılacak." if diagnose else "")
                      + (f" Aynı hata #{o.store.get(twin['work_item']).issue} işinde de çıktı; neden bir kez, orada araştırılır." if twin else ""))
            o.store.audit(wi.id, "orchestrator", "signal.raised", {k: s[k] for k in ("rule", "key", "text", "session", "cause") if s.get(k)} | {"diagnose": diagnose})

    def room(self, wi: WorkItem) -> bool:
        """Teşhis sınırları: iş başına ve günde. Sınır dolunca uyarı yine yazılır, agent çalışmaz."""
        lim = self.cfg.get("diagnosis") or {}
        asked = [r for r in self.events("signal.raised", datetime.now(timezone.utc) - timedelta(days=1)) if r["detail"].get("diagnose")]
        mine = self.o.store.db.execute("SELECT COUNT(*) FROM audit WHERE work_item = ? AND event = 'signal.raised' AND json_extract(detail, '$.diagnose')", (wi.id,)).fetchone()[0]
        return len(asked) < lim.get("per_day", 0) and mine < lim.get("per_work_item", 0)

    # --- teşhis --------------------------------------------------------------------------------
    def next(self) -> dict | None:
        """Cevaplanmamış en eski uyarı. Yarıda kalan teşhis bir kez daha denenir."""
        since = datetime.now(timezone.utc) - timedelta(days=1)
        done = {r["detail"]["signal"] for r in self.events("diagnosis.finished", since)}
        tries = [r["detail"]["signal"] for r in self.events("diagnosis.started", since)]
        return next((r for r in self.events("signal.raised", since) if r["detail"].get("diagnose") and r["seq"] not in done and tries.count(r["seq"]) < 2), None)

    def diagnose(self) -> None:
        o = self.o
        if SLOT in o._running or o.draining or time.time() < o._limit_until or not (sig := self.next()) or o.kill_switch():
            return
        if o.policy.limits["session"]["runner"] == "docker" and not container.available():
            return
        wi = o.store.get(sig["work_item"])
        args = self.job(wi, sig)
        o.store.audit(wi.id, ROLE, "diagnosis.started", {"signal": sig["seq"], "rule": sig["detail"]["rule"]})
        t = threading.Thread(target=self.work, args=(wi.id, sig, args), name=SLOT, daemon=True)
        o._running[SLOT] = t
        t.start()

    def job(self, wi: WorkItem, sig: dict) -> dict:
        o = self.o
        hub = o.repo(wi.repo)
        hub.sync()
        context = []
        for full in [f"{o.org}/{r}" for r in o.policy.project_repos(wi.project)]:
            if full != wi.repo:
                o.repo(full).sync()
                context.append(sessions.Context(full.split("/")[1], o.repo(full)))
        task = (f"Fabrikanın `{sig['detail']['rule']}` uyarısının nedenini bul. Uyarı `input/signal.json`'dadır.\n"
                f"İş: `{wi.id}`, intent issue'su #{wi.issue}, bugünkü state `{wi.state}/{wi.step}`.\n")
        return dict(policy=o.policy, home=o.home, repo=hub, table=o.policy.path_table(o.factory_yaml(hub)), role_name=ROLE, work_item=wi.id, task=task,
                    inputs=self.inputs(wi, sig), branch=f"wi/{wi.id}/work", context=context)

    def machine(self, sig: dict) -> dict:
        """Uyarıdan önceki yarım saatte aynı anda koşan session'lar: yavaşlığın nedeni kod değil makinenin yükü olabilir."""
        end = when(sig["ts"])
        rows = self.o.store.db.execute("SELECT event FROM audit WHERE event IN ('session.started', 'session.finished') AND ts >= ? AND ts <= ? ORDER BY seq",
                                       ((end - timedelta(minutes=30)).isoformat(timespec="seconds"), end.isoformat(timespec="seconds"))).fetchall()
        now = most = 0
        for (event,) in rows:
            now = max(0, now + (1 if event == "session.started" else -1))
            most = max(most, now)
        return {"cpus": os.cpu_count(), "cpus_per_session": self.o.policy.limits["session"]["container"].get("cpus"), "most_sessions_at_once": most}

    def inputs(self, wi: WorkItem, sig: dict) -> dict[str, str]:
        rows = [r for r in self.o.store.audit_rows(wi.id, 1_000_000) if r["actor"] != ROLE and not HIDDEN.search(json.dumps([r["actor"], r["event"], r["detail"]]))]
        out = {"signal.json": json.dumps({"ts": sig["ts"], **{k: v for k, v in sig["detail"].items() if k != "key"}, "machine": self.machine(sig)}, ensure_ascii=False, indent=2),
               "events.jsonl": "\n".join(json.dumps({"ts": r["ts"], "actor": r["actor"], "event": r["event"], "detail": r["detail"]}, ensure_ascii=False)[:3000] for r in rows) + "\n"}
        if fb := wi.data.get("feedback"):
            out["feedback.md"] = "" if HIDDEN.search(fb) else fb[:20_000]
        # Uyarının session'ı ayrıntılı, işin son dört session'ı kısa
        home, main = self.o.home / "sessions", sig["detail"].get("session")
        found = [d for d in home.glob(f"{wi.id}-*.state") if f"-{ROLE}-" not in d.name and not HIDDEN.search(d.name)]
        recent = sorted((d for d in found if d.name != f"{main}.state"), key=lambda d: d.stat().st_mtime)[-4:]
        for d, limit in [(home / f"{main}.state", DIGEST)] * bool(main and not HIDDEN.search(main)) + [(d, OTHERS) for d in recent]:
            text = digest(d, limit) if d.is_dir() else ""
            if text and not sessions.leaked(text):
                out[f"sessions/{d.name.removesuffix('.state')}.txt"] = text
        root = self.o.policy.root      # fabrikanın kuralları ve kodu: neden orada olabilir
        for p in [root / "defaults" / "limits.yaml", *sorted((root / "roles").glob("*/prompt.md")), root / "roles" / "_protocol.md", *sorted((root / "orchestrator").glob("*.py"))]:
            if p.is_file() and not HIDDEN.search(p.as_posix()):
                out[f"factory/{p.relative_to(root).as_posix()}"] = p.read_text(encoding="utf-8")
        return out

    def work(self, wid: str, sig: dict, args: dict) -> None:
        """Kendi thread'inde koşar. İşlerin session sırasından yer almaz; kayıt ve yorum sıra alınarak yazılır."""
        o = self.o
        try:
            res = sessions.run_session(**args)
        except Exception as e:
            res = sessions.SessionResult(ROLE, False, error=f"{type(e).__name__}: {e}"[:500])
        with o.turn:
            try:
                self.answer(o.store.get(wid), sig, res)
            except Exception as e:
                o.store.audit(wid, "orchestrator", "error", {"where": "signals", "error": f"{type(e).__name__}: {e}"[:300]})
            finally:
                o._running.pop(SLOT, None)

    def answer(self, wi: WorkItem, sig: dict, res: sessions.SessionResult) -> None:
        o, q = self.o, res.request
        cost = {"signal": sig["seq"], "rule": sig["detail"]["rule"], "project": wi.project, "cost_usd": round(res.cost_usd, 4), "seconds": res.seconds}
        if res.limited:
            o.usage_limit(res.error, wi.id)
        if res.infra or res.limited:   # agent çalışamadı: `next` bir kez daha dener
            return o.store.audit(wi.id, ROLE, "diagnosis.failed", cost | {"error": res.error})
        good = res.ok and q.get("type") == "done" and q.get("cause") and q.get("where") in WHERE and not HIDDEN.search(json.dumps(q, ensure_ascii=False))
        if good:
            facts = q.get("evidence") if isinstance(q.get("evidence"), list) else [q.get("evidence")]
            body = (f"🔎 **Uyarının nedeni** (`{sig['detail']['rule']}`; sorun nerede: {WHERE[q['where']]}; güven: {SURE.get(q.get('confidence'), 'belirtilmedi')})\n\n{plain(q['cause'], 1500)}\n\n"
                    + "".join(f"- {plain(x, 400)}\n" for x in facts[:6] if x) + (f"\n**Öneri:** {plain(q['fix'], 1500)}\n" if q.get("fix") else "")
                    + "\nBu bir agent'ın teşhisidir, doğrulanmamıştır. Fabrika kendiliğinden bir şey değiştirmedi; karar sizindir.")
        else:
            why = plain(q.get("reason"), 800) if res.ok and q.get("type") == "blocked" and not HIDDEN.search(str(q.get("reason"))) else "teşhis tamamlanamadı"
            body = f"🔎 Uyarının (`{sig['detail']['rule']}`) nedeni bulunamadı: {why}"
        o.store.audit(wi.id, ROLE, "diagnosis.finished", cost | {"ok": bool(good), "session": res.workspace.name if res.workspace else "", "error": res.error,
                       "model": o.policy.role(ROLE)["models"][0], "evidence": chain.evidence(res.workspace)}
                      | ({k: q.get(k) for k in ("cause", "where", "confidence", "fix")} if good else {}))
        o.comment(wi.repo, wi.issue, body)
