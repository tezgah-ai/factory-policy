"""Orchestrator CLI (yerel profil).

  python -m orchestrator run [--once] [--until-idle]   poll döngüsü
  python -m orchestrator status [REF] [--all]          açık işler: nerede, ne kadardır, neyi bekliyor / bir işin günlüğü
  python -m orchestrator log [REF] [--since 2h] [-f]   okunur olay günlüğü (--problems: yalnızca sorunlar)
  python -m orchestrator health                        orchestrator yaşıyor mu, takılan iş, hata, yedek, disk
  python -m orchestrator revert REF [--open --reason]  biten işin geri alma planı; --open insan PR'larını açar
  python -m orchestrator kill-switch on|off|show       organization variable'ı
  python -m orchestrator drain                         süren session'lar bitince orchestrator durur (güncelleme öncesi)
  python -m orchestrator resume WI                     park edilmiş işe `resume` label'ı ekler
  python -m orchestrator doctor                        kurulum kontrolü
  python -m orchestrator report [--since TARİH]        M6 ölçümleri (audit log'dan, Markdown)
  python -m orchestrator trace WI|#issue|repo#PR|SHA    bir işin karar zinciri (kim, neye dayanarak, hangi kanıtla)
  python -m orchestrator audit verify|check             hash zinciri ve GitHub'daki halkalar | biten işlerin zinciri tam mı
  python -m orchestrator rate SEQ dogru|kismen|yanlis   bir teşhisin değerlendirmesi (`diagnosis.finished` satırının numarası)

Kayıtlar FACTORY_HOME klasöründe durur (varsayılan: ~/.factory).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

from checks.common.github import GitHub

from checks.common.policy import Policy

from . import container
from .machine import Orchestrator
from .store import broken


def home() -> Path:
    return Path(os.environ.get("FACTORY_HOME") or Path.home() / ".factory")


def load_secrets() -> None:
    """FACTORY_HOME/secrets.env dosyasındaki ANAHTAR=değer satırlarını ortama alır; ortamda zaten varsa dokunmaz.
    Dosya repoda durmaz. Agent session'ına yalnızca kendi kimliği geçer (container.auth_env, sessions.clean_env)."""
    f = home() / "secrets.env"
    if not f.is_file():
        return
    for line in f.read_text(encoding="utf-8-sig").splitlines():
        key, sep, val = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def cmd_run(o: Orchestrator, a) -> int:
    poll = o.policy.limits["orchestrator"]["poll_seconds"]
    if o.policy.limits["session"]["runner"] == "docker" and (n := container.cleanup()):
        print(f"önceki süreçten kalan {n} agent container'ı durduruldu")
    drain = o.home / "drain"
    drain.unlink(missing_ok=True)
    while True:
        if drain.exists():
            if not o.draining:
                print(f"drain: süren {len(o._running)} iş adımı bekleniyor", flush=True)
            o.draining = True   # yeni session başlamaz; CI okuma, merge ve deploy sürer
            if not o._running:
                drain.unlink(missing_ok=True)
                print("drain: orchestrator durdu", flush=True)
                return 0
        o.tick()
        if a.once or a.until_idle:
            o.join()
        active = o.store.all(active_only=True)
        if a.once or (a.until_idle and all(w.state == "parked" or w.step == "waiting_answer" or (w.state == "spec" and w.step == "" and not w.data.get("regate")) for w in active)):
            break
        time.sleep(poll)
    return cmd_status(o, a)


def cmd_drain(o: Orchestrator, a) -> int:
    (o.home / "drain").touch()
    print("orchestrator süren session'lar bitince duracak; yeni session başlatılmaz")
    return 0


def cmd_status(o: Orchestrator, a) -> int:
    print(f"{'WORK ITEM':30} {'STATE':24} {'USD':>6}  ISSUE")
    for w in o.store.all():
        print(f"{w.id:30} {w.state + ('/' + w.step if w.step else ''):24} {w.cost_usd:6.2f}  {w.repo}#{w.issue}" + (f"  [{w.parked_reason[:80]}]" if w.state == "parked" else ""))
    return 0


def cmd_kill(o: Orchestrator, a) -> int:
    """Organization variable'ını yazar. Public repolar onu okur (2026-12-23 denemesi).

    `kill_switch_repo_variables: true` ise her proje reposunun aynı adlı variable'ı da yazılır (Free planda private
    repo organization variable'ını okuyamaz). false ise repo variable'ı silinir: repo değeri organizasyon değerini gölgeler.
    """
    op = GitHub()   # variable'ı insan yazar: operator token'ı (orchestrator'ın App'i variable yazamaz, K4)
    lim = o.policy.limits["orchestrator"]
    name = lim["kill_switch_variable"]
    repos = [f"repos/{full}" for _, full in o.project_repos()]
    per_repo = lim.get("kill_switch_repo_variables", False)
    targets = [f"orgs/{o.org}"] + (repos if per_repo or a.value == "show" else [])
    if a.value == "show":
        for t in targets:
            try:
                print(f"{t}: {op.get(f'{t}/actions/variables/{name}')['value']}")
            except Exception as e:
                print(f"{t}: okunamadı ({str(e)[:80]})")
        return 0
    for t in targets:
        try:
            op.patch(f"{t}/actions/variables/{name}", {"value": a.value})
        except Exception:
            body = {"name": name, "value": a.value}
            if t.startswith("orgs/"):
                body["visibility"] = "all"
            op.post(f"{t}/actions/variables", body)
    removed = []
    if not per_repo:
        for t in repos:
            try:
                op.delete(f"{t}/actions/variables/{name}")
                removed.append(t)
            except Exception:
                pass  # yoksa sorun değil
    o.store.audit(None, "human", "kill_switch.set", {"value": a.value, "targets": targets, "repo_variables_removed": removed})
    # Açık PR'ların gate-policy sonucu yeni değerle yenilenir: açılınca önceden geçmiş check başarısıza döner (M4),
    # kapanınca switch yüzünden başarısız yazılmış sonuç düzelir. Orchestrator çalışmıyorken de geçerlidir.
    time.sleep(3)
    print(f"gate-policy {o.regate_open_prs('kill-switch ' + a.value)} açık PR'da yeniden istendi")
    return 0


def cmd_trace(o: Orchestrator, a) -> int:
    from . import chain
    if not (wi := chain.find(o.store, a.ref)):
        print("bu numaraya ya da SHA'ya uyan iş yok")
        return 1
    t = chain.trace(o.store, wi, o.approvers())
    print(json.dumps(t, ensure_ascii=False, indent=2) if a.json else chain.markdown(t))
    return 1 if t["gaps"] else 0


def cmd_revert(o: Orchestrator, a) -> int:
    from . import chain, revert
    if not (wi := chain.find(o.store, a.ref)):
        print("bu numaraya ya da SHA'ya uyan iş yok")
        return 1
    if a.open and not a.reason:
        print("--open için --reason gerekir: neden audit log'a ve PR'a yazılır")
        return 2
    p = revert.plan(o, wi, a.reason)
    print(json.dumps(p, ensure_ascii=False, indent=2) if a.json else revert.markdown(p))
    if not a.open or not p["clean"]:
        return 0 if p["clean"] else 1
    op = GitHub()   # revert insan PR'ıdır: operator token'ı
    prs = revert.open_prs(o, wi, p, a.reason, op)
    o.store.audit(wi.id, f"human:{op.get('user')['login']}", "revert.opened", {"prs": prs, "reason": a.reason})
    print("\n".join(f"{i}. {x['url']}" for i, x in enumerate(prs, 1)))
    return 0


def cmd_health(a) -> int:
    from datetime import datetime, timezone

    from . import monitor
    rows = monitor.health(monitor.readonly(home()), Policy().limits, datetime.now(timezone.utc))
    for good, text in rows:
        print(f"{'✅' if good else '❌'} {text}")
    return 0 if all(good for good, _ in rows) else 1


def cmd_audit(o: Orchestrator, a) -> int:
    from . import chain
    if a.what == "check":
        jobs = [w for w in o.store.all() if (w.state, w.step) == ("deployed_test", "done")]
        bad = [(w, g) for w in jobs if (g := chain.check(o.store.audit_rows(w.id, 1_000_000), w, o.approvers()))]
        for w, g in bad:
            print(f"⚠️ {w.repo.split('/')[1]}#{w.issue} ({w.created[:10]}): " + "; ".join(g))
        print(f"biten iş: {len(jobs)}; zinciri tam: {len(jobs) - len(bad)}")
        return 1 if bad else 0
    heads, forced, note = {}, [], ""
    try:
        heads, forced = o.records.anchors()
    except Exception as e:
        note = f"⚠️ GitHub'daki halkalar okunamadı, yalnızca yerel zincir denetlendi: {str(e)[:200]}"
    out = broken(o.store.db, heads)
    print("\n".join(out[:20]) or f"✅ zincir sağlam: {o.store.head()[0]} satır, son hash {o.store.head()[1][:16]}; GitHub'daki {len(heads)} halka aynı")
    for f in forced:
        print(f"⚠️ kayıt reposunun geçmişi zorla değiştirilmiş: {f}")
    if note:
        print(note)
    return 1 if out or forced or note else 0


def cmd_rate(o: Orchestrator, a) -> int:
    row = o.store.db.execute("SELECT * FROM audit WHERE seq = ? AND event = 'diagnosis.finished'", (a.seq,)).fetchone()
    if not row:
        print("bu numarada bir `diagnosis.finished` satırı yok")
        return 1
    o.store.audit(row["work_item"], f"human:{a.by}", "diagnosis.rated", {"diagnosis": a.seq, "verdict": a.verdict, "used": a.used} | ({"note": a.note} if a.note else {}) | ({"via": a.via} if a.via else {}))
    return 0


def cmd_resume(o: Orchestrator, a) -> int:
    wi = o.store.get(a.work_item)
    if not wi:
        print("böyle bir work item yok")
        return 1
    o.label(wi.repo, wi.issue, add=["resume"])
    return 0


def cmd_doctor(o: Orchestrator, a) -> int:
    ok = True

    def check(name, good, detail=""):
        nonlocal ok
        ok &= bool(good)
        print(f"{'✅' if good else '❌'} {name} {detail}")
    runner = o.policy.limits["session"]["runner"]
    if runner == "docker":
        check("docker", container.available(), f"(agent runner: {runner}; Claude Code {o.policy.versions['claude_code']})")
        check("Claude erişimi", container.auth_env(), "(" + (", ".join(container.auth_env()) or "secrets.env'e CLAUDE_CODE_OAUTH_TOKEN yazın: claude setup-token") + ")")
    else:
        check("claude CLI", shutil.which("claude"), f"(agent runner: {runner})")
        check("Claude erişimi", True, "(Console API anahtarı)" if os.environ.get("ANTHROPIC_API_KEY") else "(bu makinedeki claude oturumu; API anahtarı yok)")
    check("git", shutil.which("git"))
    check("npx (OpenSpec CLI için)", shutil.which("npx"))
    check("agents.yaml", not o.policy.validate_agents(), str(o.policy.validate_agents()))
    check("humans.yaml", not o.policy.validate_humans(), str(o.policy.validate_humans()))
    try:
        if o.as_app:
            n = o.gh.get("installation/repositories")["total_count"]
            check("GitHub kimliği", True, f"(orchestrator App'i; {n} repo)")
            user = {"id": None}
        else:
            user = o.gh.get("user")
            check("GitHub token", True, f"({user['login']})")
        if o.policy.identity["mode"] == "bootstrap":
            check("operator hesabı identity.yaml'da", user["id"] in {x["id"] for x in o.policy.identity["bootstrap_operators"]})
    except Exception as e:
        check("GitHub token", False, str(e))
    try:
        check("kill switch okunuyor", True, f"(açık: {o.kill_switch()})")
    except Exception as e:
        check("kill switch", False, str(e))
    for _, full in o.project_repos():
        try:
            o.gh.get(f"repos/{full}")
            check(f"repo {full}", True)
        except Exception as e:
            check(f"repo {full}", False, str(e)[:100])
    for name, p in o.policy.projects["projects"].items():
        if p.get("board"):
            try:
                o.board.meta(p["board"])
                check(f"board {name}", True, f"(Projects {p['board']})")
            except Exception as e:
                check(f"board {name}", False, str(e)[:200])
    check("audit log hash zinciri", not (gone := broken(o.store.db)), "; ".join(gone[:3]))
    files = sorted(o.store.backup_dir().glob("factory-*.db"))
    print(f"yedekler: {o.store.backup_dir()} ({len(files)} dosya; son: {files[-1].name if files else 'yok'})")
    print(f"kimlik modu: {o.policy.identity['mode']}; kayıtlar: {o.home}")
    return 0 if ok else 1


def main(argv=None) -> int:
    load_secrets()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="orchestrator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--once", action="store_true")
    r.add_argument("--until-idle", action="store_true", help="bütün işler insan bekleyene ya da bitene kadar")
    s = sub.add_parser("status")
    s.add_argument("ref", nargs="?")
    s.add_argument("--all", action="store_true", help="biten işler de")
    lg = sub.add_parser("log", help="okunur olay günlüğü")
    lg.add_argument("ref", nargs="?")
    lg.add_argument("--since", default="", help="30m, 2h, 3d ya da ISO tarih (varsayılan: 24h; bir iş verilince işin tamamı)")
    lg.add_argument("--problems", action="store_true", help="yalnızca hata, uyarı, kırmızı sonuç, red ve park")
    lg.add_argument("--all", action="store_true", help="gürültülü satırlar da")
    lg.add_argument("-f", "--follow", action="store_true")
    sub.add_parser("health")
    rv = sub.add_parser("revert", help="biten işi geri alma")
    rv.add_argument("ref")
    rv.add_argument("--open", action="store_true", help="plan temizse insan PR'larını açar")
    rv.add_argument("--reason", default="")
    rv.add_argument("--json", action="store_true")
    k = sub.add_parser("kill-switch")
    k.add_argument("value", choices=["on", "off", "show"])
    rs = sub.add_parser("resume")
    rs.add_argument("work_item")
    sub.add_parser("drain")
    sub.add_parser("doctor")
    t = sub.add_parser("trace", help="bir işin karar zinciri")
    t.add_argument("ref")
    t.add_argument("--json", action="store_true")
    au = sub.add_parser("audit", help="audit log'un bütünlüğü")
    au.add_argument("what", choices=["verify", "check"])
    ra = sub.add_parser("rate", help="teşhis değerlendirmesi")
    ra.add_argument("seq", type=int)
    ra.add_argument("verdict", choices=["dogru", "kismen", "yanlis"])
    ra.add_argument("--used", action="store_true", help="öneri uygulandı ya da düzeltmeye götürdü")
    ra.add_argument("--note", default="")
    ra.add_argument("--by", default="operator")
    ra.add_argument("--via", default="", help="değerlendirmeyi insan adına yapan araç")
    rp = sub.add_parser("report", help="M6 ölçümleri (audit log'dan)")
    rp.add_argument("--since", default="", help="bu tarihten (ISO) sonra açılan işler")
    rp.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "report":
        from . import report
        from .store import Store
        return report.main(Store(home()), a.since, a.json)
    if a.cmd == "health":
        return cmd_health(a)
    if a.cmd == "log" or a.cmd == "status" and not a.all:   # salt okunur: koşan orchestrator'a dokunmaz
        from datetime import datetime, timezone

        from . import monitor
        if a.cmd == "log" or a.ref:
            try:
                return monitor.log(home(), a.ref or "", getattr(a, "since", ""), getattr(a, "problems", False), a.all, getattr(a, "follow", False))
            except KeyboardInterrupt:
                return 0
        print(monitor.show_overview(monitor.overview(monitor.readonly(home()), datetime.now(timezone.utc))))
        return 0
    o = Orchestrator(home(), Policy())
    return {"run": cmd_run, "status": cmd_status, "kill-switch": cmd_kill, "resume": cmd_resume, "drain": cmd_drain, "doctor": cmd_doctor, "trace": cmd_trace, "audit": cmd_audit, "revert": cmd_revert, "rate": cmd_rate}[a.cmd](o, a)


if __name__ == "__main__":
    sys.exit(main())
