"""İşlerin yan yana ilerlemesi ve aynı capability'ye dokunan işlerin sıraya girmesi."""
from __future__ import annotations

import threading
import time
from contextlib import nullcontext

import pytest

from orchestrator import sessions
from orchestrator.__main__ import cmd_drain, cmd_run

from orchestrator.machine import ASKED, MARK

from .helpers import OPERATOR, write
from .test_multi_repo import API, HUB, advance_main, drive, git, world  # noqa: F401
from .test_orchestrator import FakeGH, orch
from .test_resume import SHA, start


def test_jobs_advance_while_another_job_waits_for_its_agent(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    monkeypatch.setattr(o, "look_around", lambda: True)
    a, b = (o.store.create("p", "tezgah-ai/x", n, "sha") for n in (1, 2))
    go, log = threading.Event(), []
    monkeypatch.setattr(sessions, "run_session", lambda **k: go.wait(10) and k["n"])

    def advance(wi):
        assert o.turn.locked()
        if wi.id == a.id and not log:
            log.append("a başladı")
            with o.waiting():
                o.run_agent_session({"n": 1})
            assert o.turn.locked()
            log.append("a bitti")
        elif wi.id == b.id:
            log.append("b")
    monkeypatch.setattr(o, "advance", advance)
    o.tick()
    o.tick()                       # a hâlâ agent'ını bekliyor: ikinci kez başlatılmaz, b ilerler
    assert log == ["a başladı", "b", "b"] and set(o._running) == {a.id}
    go.set()
    o.join()
    assert log[-1] == "a bitti" and not o._running and not o.turn.locked()


def test_total_limit_counts_sessions_of_all_jobs(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    o._slots = threading.Semaphore(2)
    monkeypatch.setattr(o, "look_around", lambda: True)
    for n in range(5):
        o.store.create("p", "tezgah-ai/x", n, "sha")
    now, lock = {"n": 0, "max": 0}, threading.Lock()

    def run(**k):
        with lock:
            now["n"] += 1
            now["max"] = max(now["max"], now["n"])
        time.sleep(0.1)
        with lock:
            now["n"] -= 1
    monkeypatch.setattr(sessions, "run_session", run)

    def advance(wi):
        with o.waiting():
            o.run_agent_session({})
    monkeypatch.setattr(o, "advance", advance)
    o.tick()
    o.join()
    assert now == {"n": 0, "max": 2}


def test_failing_job_releases_the_turn(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    monkeypatch.setattr(o, "look_around", lambda: True)
    wi = o.store.create("p", "tezgah-ai/x", 1, "sha")

    def advance(w):
        with o.waiting():
            raise RuntimeError("koptu")
    monkeypatch.setattr(o, "advance", advance)
    o.tick()
    o.join()
    assert not o.turn.locked() and "koptu" in o.store.audit_rows(wi.id)[-1]["detail"]["error"]


def spec_branch(tmp_path, wi, cap: str, text: str = "x\n") -> None:
    src = tmp_path / "src" / "conduit-hub"
    git("fetch", "-q", str(tmp_path / "remotes" / f"{HUB}.git"), "main", cwd=src)
    git("checkout", "-q", "-B", "s", "FETCH_HEAD", cwd=src)
    write(src, {f"openspec/changes/mine/specs/{cap}/spec.md": text})
    git("add", "-A", cwd=src)
    git("commit", "-q", "-m", "spec", cwd=src)
    git("push", "-q", "-f", str(tmp_path / "remotes" / f"{HUB}.git"), f"HEAD:refs/heads/wi/{wi.id}/spec", cwd=src)
    git("checkout", "-q", "main", cwd=src)


def test_second_job_on_same_capability_waits_without_agent(world, tmp_path, monkeypatch):  # noqa: F811
    o, gh, first, seen = world
    monkeypatch.setattr(o.repo(HUB), "sync", lambda real=o.repo(HUB).sync: o.repo(HUB).git("fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*") if (o.repo(HUB).dir / ".git").is_dir() else real())
    said, sent = [], []
    monkeypatch.setattr(o, "comment", lambda repo, n, body: said.append(body))
    monkeypatch.setattr(o, "label", lambda *a, **k: None)
    monkeypatch.setattr(o, "dispatch_gate", lambda *a, **k: sent.append(a[1]))
    wi = o.store.create("conduit", HUB, 2, "sha")
    wi.data.update(change_id="mine", spec_pr=5, spec_head="abc")
    spec_branch(tmp_path, wi, "version")          # ilk işin main'deki change'i de `version`'a dokunur
    assert o.queued(wi, "intent") and wi.step == "queued" and "#1" in said[0]
    for _ in range(3):
        o.s_intent(wi, {})
    assert len(said) == 1 and not sent and not seen      # beklerken ne agent ne kontrol
    # başka capability'ye dokunan iş beklemez
    other = o.store.create("conduit", HUB, 3, "sha")
    other.data.update(change_id="mine", spec_pr=6)
    spec_branch(tmp_path, other, "baska")
    assert not o.queued(other, "intent")


def test_first_approved_job_keeps_its_place_while_its_spec_is_rewritten(world, tmp_path, monkeypatch):  # noqa: F811
    """conduit-hub#97: ilk onaylanan iş, spec'i her eskidiğinde öne geçilerek saatlerce bekledi."""
    o, gh, first, seen = world
    monkeypatch.setattr(o.repo(HUB), "sync", lambda real=o.repo(HUB).sync: o.repo(HUB).git("fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*") if (o.repo(HUB).dir / ".git").is_dir() else real())
    old, new = (o.store.create("conduit", HUB, n, "sha") for n in (2, 3))
    old.data.update(change_id="mine", first_approved="2026-01-01T00:00:00Z")
    new.data.update(change_id="mine", first_approved="2026-01-02T00:00:00Z")
    for w in (old, new):
        spec_branch(tmp_path, w, "baska")
    new.data["change_id"] = "yeni"      # iki branch de `mine` change'ini taşır; ad yalnızca burada ayrışır
    monkeypatch.setattr(o, "siblings", lambda w: [old if w is new else new])
    real = o.repo(HUB).files
    monkeypatch.setattr(o.repo(HUB), "files", lambda ref: [f.replace("/mine/", "/yeni/") for f in real(ref)] if new.id in ref else real(ref))
    old.state, old.step = "intent", ""                       # spec yeniden yazılıyor
    assert o.ahead(new) == {"mine": "baska"} and o.ahead(old) == {}
    old.state, old.data["spec_ready"] = "spec", time.time()   # yeni onayı bekliyor
    assert o.ahead(new) == {"mine": "baska"}
    old.data["spec_ready"] -= 121 * 60
    assert o.ahead(new) == {}
    old.state, old.step = "parked", ""
    assert o.ahead(new) == {}


def test_job_leaving_the_queue_does_not_read_the_old_lint_result(tmp_path, monkeypatch):
    o = start(tmp_path, FakeGH(), state="intent", step="queued")
    wi = o.store.all()[0]
    old = {"context": o.policy.identity["status_contexts"]["intent_lint"], "state": "failure", "created_at": "2020-01-01T00:00:00Z"}
    monkeypatch.setattr(o, "status", lambda *a, **k: old)
    monkeypatch.setattr(o, "stale_spec", lambda *a: False)
    monkeypatch.setattr(o, "lint_failed", lambda *a: (_ for _ in ()).throw(AssertionError("eski sonuç okundu")))
    o.s_intent(wi, {})
    assert wi.step == "lint" and wi.data["spec_head"] == SHA
    o.s_intent(wi, {})
    assert wi.step == "lint"


def test_drain_waits_for_running_sessions_and_starts_no_new_session(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    o.policy.limits["session"]["runner"] = "local"
    o.store.create("p", "tezgah-ai/x", 1, "sha")
    go, log = threading.Event(), []

    def look():
        if log:
            cmd_drain(o, None)
            threading.Timer(0.3, go.set).start()
        return True
    monkeypatch.setattr(o, "look_around", look)

    other = o.store.create("p", "tezgah-ai/x", 2, "sha").id

    def advance(wi):
        if wi.id == other:   # session'ı olmayan iş (CI bekleyen, merge olan) drain sırasında da ilerler
            return log.append(f"ucuz adım {o.draining}")
        if o.draining:
            return log.append(f"yeni session: {o.session_start(wi, 'coder', '', {})}")
        log.append("başladı")
        with o.waiting():
            go.wait(10)
        log.append("bitti")
    monkeypatch.setattr(o, "advance", advance)
    monkeypatch.setitem(o.policy.limits["orchestrator"], "poll_seconds", 0)
    assert cmd_run(o, type("A", (), {"once": False, "until_idle": False})) == 0
    assert log[0] == "başladı" and "ucuz adım True" in log[:log.index("bitti")]
    assert set(log) <= {"başladı", "bitti", "ucuz adım False", "ucuz adım True", "yeni session: None"} and log.count("başladı") == 1
    assert not (o.home / "drain").exists() and not o._running


def test_second_request_sees_running_jobs_and_cannot_reuse_a_name(world, monkeypatch):   # noqa: F811
    """fixture#197 ve #211: aynı istek, aynı change adı; ikisi birbirini görmüyordu."""
    o, gh, first, _ = world
    first.data["title"] = "Sürümü göster"
    o.store.save(first)
    mine, prompts = o.store.create("conduit", HUB, 2, "sha"), []

    def agent(ws, prompt, role, pol, home):
        prompts.append(prompt)
        name = first.data["change_id"] if len(prompts) == 1 else "show-version"
        d = ws / "repo/openspec/changes" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "proposal.md").write_text("x\n", encoding="utf-8")
        (ws / "outbox/request.json").write_text('{"type": "done"}', encoding="utf-8")
        return {"total_cost_usd": 0.1, "num_turns": 1}
    monkeypatch.setattr(sessions, "run_agent", agent)
    issue = {"title": "Sürüm nerede", "body": "", "labels": [], "state": "open"}
    o.s_intent(mine, issue)
    assert "change_id" not in mine.data and "başka bir ad" in mine.data["feedback"]
    assert f"#1 `{first.data['change_id']}`: Sürümü göster" in prompts[0]
    o.s_intent(mine, issue)
    assert mine.data["change_id"] == "show-version" and mine.data["spec_pr"]


def test_agent_sees_its_own_questions_above_the_answer(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    wi = o.store.create("p", "tezgah-ai/x", 1, "sha")
    bot = {"login": "bot[bot]", "id": 5, "type": "Bot"}
    said = [{"id": 1, "user": bot, "body": f"{MARK}\n🏭 Work item açıldı"},
            {"id": 2, "user": bot, "body": f"{MARK}\n{ASKED} Cevapları yazın:\n\n1. Kaç tane? Önerim: 10"},
            {"id": 3, "user": OPERATOR, "body": "Önerdiğin gibi."}]
    monkeypatch.setattr(o.gh, "paginate", lambda *a, **k: iter(said))
    text = o.issue_text(wi, {"title": "Başlık", "body": "Metin"})
    assert text.index("Önerim: 10") < text.index("Önerdiğin gibi.") and "Work item açıldı" not in text and MARK not in text


def test_jobs_wait_for_github_together_but_not_in_exclusive(tmp_path, monkeypatch):
    """Ağ beklerken öteki işler ilerler; `exclusive` içinde ilerlemez. Veritabanına yine tek thread dokunur."""
    o = orch(tmp_path, FakeGH())
    monkeypatch.setattr(o, "look_around", lambda: True)
    for n in range(3):
        o.store.create("p", "tezgah-ai/x", n, "sha")
    inside, seen = [], {"net": 0, "hold": 0}

    def advance(wi):
        for key, block in (("net", None), ("hold", o.exclusive)):
            with (block or nullcontext)():
                with o.network():
                    inside.append(wi.id)
                    seen[key] = max(seen[key], len(inside))
                    time.sleep(0.15)
                    inside.remove(wi.id)
                assert o.turn.locked()
                o.store.save(wi)
    monkeypatch.setattr(o, "advance", advance)
    o.tick()
    o.join()
    assert seen["net"] > 1 and not o.turn.locked()
    assert [r["event"] for w in o.store.all() for r in o.store.audit_rows(w.id) if r["event"] == "error"] == []


def test_exclusive_keeps_the_turn(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    monkeypatch.setattr(o, "look_around", lambda: True)
    a, b = (o.store.create("p", "tezgah-ai/x", n, "sha") for n in (1, 2))
    order = []

    def advance(wi):
        with o.exclusive():
            order.append((wi.id, "kontrol"))
            with o.network(), o.git_wait():
                time.sleep(0.05)
            order.append((wi.id, "merge"))
    monkeypatch.setattr(o, "advance", advance)
    o.tick()
    o.join()
    assert order == [(a.id, "kontrol"), (a.id, "merge"), (b.id, "kontrol"), (b.id, "merge")]


def test_queue_message_names_a_cancelled_or_parked_blocker(tmp_path, monkeypatch):
    o = start(tmp_path, FakeGH(), state="intent", step="lint")
    wi = o.store.all()[0]
    said, labels = [], []
    monkeypatch.setattr(o, "comment", lambda repo, n, body: said.append(body))
    monkeypatch.setattr(o, "label", lambda repo, n, add=(), remove=(): labels.extend(add))
    monkeypatch.setattr(o, "ahead", lambda w: {"olu": "notes", "duran": "notes"})
    for n, (change, state) in enumerate((("olu", "cancelled"), ("duran", "parked")), 50):
        other = o.store.create(wi.project, wi.repo, n, "sha")
        other.data["change_id"] = change
        o.store.transition(other, state)
    assert o.queued(wi, "intent") and wi.step == "queued"
    assert "`openspec/changes/olu/`" in said[0] and "#51" in said[0].split("park edilmiş")[1] and labels == ["needs:technical"]


def test_specs_written_at_the_same_time_get_different_scenario_numbers(world, tmp_path):   # noqa: F811
    """factory-drill-fixture#212 ve #226: öteki iş merge olunca onay yalnızca numara çakışması yüzünden düştü."""
    o, gh, wi, _ = world
    other = o.store.create("conduit", HUB, 2, "sha")
    other.data["change_id"] = "add-other"
    o.store.save(other)
    src = tmp_path / "src" / "conduit-hub"
    git("checkout", "-q", "-b", f"wi/{other.id}/spec", cwd=src)
    write(src, {"openspec/changes/add-other/specs/version/spec.md": "## ADDED Requirements\n\n#### Scenario: AC-version-002 a\n#### Scenario: AC-version-003 b\n"})
    git("add", "-A", cwd=src)
    git("commit", "-q", "-m", "öteki", cwd=src)
    git("push", "-q", str(gh.remotes / f"{HUB}.git"), f"wi/{other.id}/spec", cwd=src)
    repo = o.repo(HUB)
    repo.sync()
    repo.git("fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    wi.data["change_id"] = "add-mine"
    d = "openspec/changes/add-mine"
    git("checkout", "-q", "main", cwd=src)
    advance_main(o, tmp_path, HUB, {"openspec/specs/version/spec.md": "#### Scenario: AC-version-001 eski\n"})   # mevcut davranış: numarası korunur
    ws = write(tmp_path / "ws", {f"repo/{d}/specs/version/spec.md": "#### Scenario: AC-version-001 eski\n#### Scenario: AC-version-002 x\n#### Scenario: AC-version-003 y\n#### Scenario: AC-version-004 z\n",
                                 f"repo/{d}/tasks.md": "- [ ] 1.1 (AC-version-002, 004)\n"})
    res = sessions.SessionResult("intent-agent", True, changed=[f"{d}/specs/version/spec.md"], workspace=ws, pr_body="`AC-version-002`–`004` yeni, `AC-version-001` aynı; 200 karakter")
    o.free_numbers(wi, repo, res)
    text = (ws / "repo" / d / "specs/version/spec.md").read_text(encoding="utf-8")
    assert [ln[-2:] and ln.split()[2] for ln in text.splitlines()] == ["AC-version-001", "AC-version-004", "AC-version-005", "AC-version-006"]
    assert res.pr_body == "`AC-version-004`–`006` yeni, `AC-version-001` aynı; 200 karakter" and "(AC-version-004, 006)" in (ws / "repo" / d / "tasks.md").read_text(encoding="utf-8")
    assert f"{d}/tasks.md" in res.changed
    o.free_numbers(wi, repo, res)   # çakışma kalmadı: ikinci kez değişmez
    assert len([r for r in o.store.audit_rows(wi.id) if r["event"] == "scenarios.renumbered"]) == 1


def test_second_approval_shows_only_what_changed_since_the_first(world, tmp_path):   # noqa: F811
    o, gh, wi, _ = world
    repo = o.repo(HUB)
    repo.sync()
    spec = f"openspec/changes/{wi.data['change_id']}/specs/version/spec.md"
    wi.data["spec_head"] = first = repo.sha("origin/main")
    assert o.since_approval(wi) == ""   # ilk onay
    wi.data["approved_sha"] = first
    advance_main(o, tmp_path, HUB, {spec: (tmp_path / "src/conduit-hub" / spec).read_text(encoding="utf-8").replace("footer sürümü gösterir", "footer sürümü 10 karakterle gösterir")})
    wi.data["spec_head"] = repo.sha("origin/main")
    text = o.since_approval(wi)
    assert "değişen 2 satır" in text and "+- **THEN** footer sürümü 10 karakterle gösterir" in text
    wi.data["approved_sha"] = "0" * 40
    assert o.since_approval(wi) == ""


def test_approved_spec_is_rewritten_only_if_the_awaited_job_changed_a_rule(world, tmp_path, monkeypatch):  # noqa: F811
    """conduit-hub#164: yalnızca senaryo ekleyen onaylı spec, beklediği iş metinleri Türkçeye çevirdiği hâlde İngilizce metniyle merge oldu."""
    o, gh, first, seen = world
    repo = o.repo(HUB)
    repo.sync()
    fetch = lambda: repo.git("fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*")  # noqa: E731
    advance_main(o, tmp_path, HUB, {"openspec/specs/notes/spec.md": "bir\n", "openspec/specs/other/spec.md": "x\n"})
    wi = o.store.create("conduit", HUB, 2, "sha")
    wi.data["change_id"] = "mine"
    spec_branch(tmp_path, wi, "notes")
    for files, expected in [({"openspec/specs/notes/spec.md": "bir\niki\n"}, False),    # yalnızca ekleme
                            ({"openspec/specs/other/spec.md": "y\n"}, False),              # başka capability
                            ({"openspec/specs/notes/spec.md": "one\niki\n"}, True)]:       # mevcut cümle değişti
        advance_main(o, tmp_path, HUB, files)
        fetch()
        assert o.rules_changed(wi, repo) is expected


def refs(o, monkeypatch, main: dict[str, list[str]], branches: dict[str, tuple[str, list[str]]]) -> None:
    """Hub'ın git'i yerine geçer: `main` {change: capability'ler}, `branches` {iş: (change, capability'ler)}."""
    def paths(change, caps):
        return [f"openspec/changes/{change}/specs/{c}/spec.md" for c in caps]
    repo = o.repo(HUB)
    on_main = [f for ch, caps in main.items() for f in paths(ch, caps)]
    monkeypatch.setattr(repo, "sync", lambda: None)
    monkeypatch.setattr(repo, "has_branch", lambda b: b.split("/")[1] in branches)
    monkeypatch.setattr(repo, "files", lambda ref: on_main if ref == "origin/main" else [*on_main, *paths(*branches[ref.split("/")[2]])])
    monkeypatch.setattr(repo, "git", lambda *a, **k: "")


def jobs(o, monkeypatch, *rows):
    said = []
    monkeypatch.setattr(o, "comment", lambda repo, n, body: said.append((n, body)))
    monkeypatch.setattr(o, "label", lambda *a, **k: None)
    out = []
    for n, state, step, data in rows:
        w = o.store.create("conduit", HUB, n, "sha")
        w.data.update(change_id=f"c{n}", **data)
        o.store.transition(w, state, step)
        out.append(w)
    return out, said


def test_running_jobs_that_wait_for_each_other_are_ordered_by_approval(world, monkeypatch):  # noqa: F811
    """Koşu 3: süren iki işin spec düzeltmesi birbirinin konusuna girerse ikisi de süresiz beklerdi. Üçlü döngü de çözülür."""
    o = world[0]
    (a, b, c), said = jobs(o, monkeypatch, *((n, "spec", "queued", {"first_approved": f"2026-01-0{n}T00:00:00Z", "amend": {}}) for n in (2, 3, 4)))
    main = {"c2": ["menu"], "c3": ["makale"], "c4": ["profil"]}
    refs(o, monkeypatch, main, {a.id: ("c2", ["menu", "makale"]), b.id: ("c3", ["makale", "profil"]), c.id: ("c4", ["profil", "menu"])})
    assert o.queued(b, "spec") and o.queued(c, "spec")
    assert not said                                   # sırada bekleyen iki iş yeni bir şey öğrenmedi
    for _ in range(2):
        assert not o.queued(a, "spec")
    assert len(said) == 1 and said[0][0] == 2 and "#3" in said[0][1]
    assert [r["detail"]["changes"] for r in o.store.audit_rows(a.id) if r["event"] == "queue.loop_broken"] == [["c3", "c4"]]
    # döngü dışındaki bir iş de önündeyse öndeki iş onu yine bekler
    refs(o, monkeypatch, main | {"baska": ["makale"]}, {a.id: ("c2", ["menu", "makale"]), b.id: ("c3", ["makale", "profil"]), c.id: ("c4", ["profil", "menu"])})
    assert o.queued(a, "spec") and a.data["waits_for"] == ["baska"]


def test_queued_job_keeps_its_place_when_a_fix_is_requested(world, monkeypatch):  # noqa: F811
    """conduit-hub#246: 160 dakika bekleyen işin spec'ine düzeltme istendi, o sırada onaylanan küçük iş öne geçti."""
    o = world[0]
    (big, small), _ = jobs(o, monkeypatch, (2, "intent", "lint", {}), (3, "intent", "lint", {}))
    both = {big.id: ("c2", ["makale"]), small.id: ("c3", ["makale"])}
    refs(o, monkeypatch, {"suren": ["makale"]}, both)
    assert o.queued(big, "intent")
    big.data["queued_at"] = "2026-01-01T00:00:00Z"
    o.store.save(big)
    assert o.queued(small, "intent") and set(small.data["waits_for"]) == {"suren", "c2"}
    refs(o, monkeypatch, {}, both)                    # süren iş bitti
    assert not o.queued(big, "intent")
    o.store.transition(big, "intent", "", "düzeltme istendi")
    small.data["first_approved"] = "2026-01-02T00:00:00Z"
    assert o.queued(small, "spec")
    big.data["spec_ready"] = time.time() - 121 * 60   # onayı uzun süre gelmedi: sıra geçer
    o.store.transition(big, "spec", "")
    assert not o.queued(small, "spec")


def test_running_job_does_not_wait_for_one_that_has_not_started(world, monkeypatch):  # noqa: F811
    o = world[0]
    (new, running), _ = jobs(o, monkeypatch, (2, "intent", "queued", {"queued_at": "2026-01-01T00:00:00Z"}), (3, "spec", "", {"first_approved": "2026-01-02T00:00:00Z", "amend": {}}))
    refs(o, monkeypatch, {"c3": ["menu"]}, {new.id: ("c2", ["menu", "makale"]), running.id: ("c3", ["menu", "makale"])})
    assert o.queued(new, "intent") and not o.queued(running, "spec")


def test_job_that_holds_most_others_merges_first(world, monkeypatch):  # noqa: F811
    """conduit-hub#250: üç işi bekletiyordu; öteki işler merge oldukça sekiz kez main aldı."""
    o = world[0]
    (lead, plain, q1, q2), said = jobs(o, monkeypatch, (2, "verify", "", {}), (3, "verify", "gate", {}), (4, "intent", "queued", {"waits_for": ["c2"]}), (5, "intent", "queued", {"waits_for": ["c4"]}))
    assert (o.holding(lead), o.holding(plain)) == (2, 0)      # dolaylı bekleyen de sayılır
    late: dict = {}
    monkeypatch.setattr(o, "behind", lambda w: late if w.id == lead.id else {})
    assert o.yields(plain) and o.yields(plain) and not o.yields(lead)
    assert len(said) == 1 and said[0][0] == 3 and "#2" in said[0][1]
    o.store.transition(lead, "build", "")                     # kodu yeniden yazılıyor: bitmeye yakın değil
    assert not o.yields(plain)
    o.store.transition(lead, "verify", "holdout")
    assert o.yields(plain)
    plain.data["yield_spent"] = 31 * 60
    assert not o.yields(plain)
    plain.data.pop("yielded")
    plain.data.pop("yield_spent")
    late["web"] = ["src/App.tsx"]                             # öncelikli iş main'in gerisinde: nasıl olsa yeniden koşacak (conduit-hub#373)
    assert not o.yields(plain) and "yielded" not in plain.data
    late.clear()
    o.policy.limits["orchestrator"]["merge_yield_minutes"] = 0
    assert not o.yields(plain)
    o.policy.limits["orchestrator"]["merge_yield_minutes"] = 30
    q1.data["waits_for"] = ["c3"]                             # eşit ya da daha çok bekleten iş beklemez
    o.store.save(q1)
    assert not o.yields(plain)


def test_ready_job_does_not_wait_for_one_still_in_ci(world, monkeypatch):  # noqa: F811
    """conduit-hub#533 ve #534: güncel ve hazırdılar, ci'ı süren #528'i yalnızca iş beklettiği için 10 dakika beklediler."""
    o = world[0]
    (lead, plain, _), said = jobs(o, monkeypatch, (2, "build", "ci", {}), (3, "verify", "gate", {}), (4, "intent", "queued", {"waits_for": ["c2"]}))
    late: dict = {}
    monkeypatch.setattr(o, "behind", lambda w: late.get(w.id, {}))
    assert not o.yields(plain) and not said
    late[plain.id] = {"web": ["x"]}                                       # nasıl olsa yeniden koşacak: önce iş bekleten geçer
    assert o.yields(plain)
    late.clear()
    plain.data.pop("yielded")
    lead.data["rounds"] = {"refresh": 2}                                  # iki kez geri kalmış iş ci'dayken de önce geçer
    o.store.save(lead)
    assert o.yields(plain)


def test_job_past_its_wait_limit_lets_the_running_one_finish(world, monkeypatch):  # noqa: F811
    """conduit-hub#646: süresi doldu ve main aldı; #648 iki dakika önce almıştı, o merge olunca bu tur boşa gitti."""
    o = world[0]
    (run, spent), said = jobs(o, monkeypatch, (2, "build", "ci", {"rounds": {"refresh": 1}, "reviewed": "x"}), (3, "verify", "gate", {"yield_spent": 31 * 60}))
    late = {spent.id: {"web": ["x"]}}
    monkeypatch.setattr(o, "behind", lambda w: late.get(w.id, {}))
    assert o.yields(spent) and o.yields(spent) and not said
    late[run.id] = {"web": ["x"]}                                         # o da geride kaldı: süresi dolan önce alır
    assert not o.yields(spent) and o.yields(run)
    late.pop(run.id)
    run.data.pop("reviewed")                                              # ilk kez sınanıyor, ne zaman biteceği belli değil: beklenmez
    o.store.save(run)
    assert not o.yields(spent)
    run.data["reviewed"] = "x"
    o.store.transition(run, "build", "")                                  # koşu kırmızı çıktı, kodu düzeltiliyor: beklenmez
    assert not o.yields(spent)
    o.store.transition(run, "build", "ci")
    late.clear()                                                          # süresi dolan iş güncel: hemen merge olur
    assert not o.yields(spent)


def test_job_resolving_a_merge_conflict_keeps_its_turn(world, monkeypatch):  # noqa: F811
    """conduit-hub#530: main'i aldı, conflict için coder'a döndü ve sıradan düştü; #529 ile #533 de hemen main aldı."""
    o = world[0]
    (first, other), _ = jobs(o, monkeypatch, (2, "build", "", {"rounds": {"refresh": 1}, "merging_main": True}), (3, "verify", "gate", {}))
    late = {other.id: {"web": ["x"]}}
    monkeypatch.setattr(o, "behind", lambda w: late.get(w.id, {}))
    assert o.yields(other)
    o.store.transition(first, "verify", "test_fix")                       # testlerdeki conflict'i test writer çözüyor
    assert o.yields(other)
    first.data.pop("merging_main")
    o.store.transition(first, "build", "")                                # conflict değil, kırmızı ci düzeltiliyor: bitmeye yakın değil
    assert not o.yields(other)
    first.data["merging_main"] = True
    o.store.save(first)
    late.clear()                                                          # güncel ve hazır iş conflict çözümünü beklemez
    assert not o.yields(other)


def test_only_the_job_whose_turn_it_is_takes_main(world, monkeypatch):  # noqa: F811
    """conduit-hub#494: kimseyi bekletmeyen işlerin sırası yoktu; her merge'de hepsi main aldı, bu iş altı kez yeniden koştu."""
    o = world[0]
    (a, b, c), said = jobs(o, monkeypatch, (2, "verify", "gate", {"first_approved": "2026-01-02"}), (3, "verify", "gate", {"first_approved": "2026-01-01"}), (4, "build", "ci", {"first_approved": "2026-01-01"}))
    late = {w.id: {"web": ["x"]} for w in (a, b, c)}
    monkeypatch.setattr(o, "behind", lambda w: late.get(w.id, {}))
    assert [o.yields(w) for w in (a, b, c)] == [True, False, True]       # ileri adımdakilerden önce onaylanan
    assert "merge sırasında önde" in said[0][1]
    b.data["rounds"] = {"refresh": 1}
    o.store.transition(b, "build", "ci")                                  # main aldı ve yeniden koşuyor: sırasını yitirmez
    late.pop(b.id)
    assert [o.yields(w) for w in (a, b, c)] == [True, False, True]
    late.pop(a.id)                                                        # güncel ve hazır iş beklemez
    assert not o.yields(a)
    b.data["rounds"] = {"refresh": 2}                                     # ama iki kez geri kalmış iş artık öne geçer
    o.store.save(b)
    assert o.yields(a) and not o.yields(b)
    late[b.id] = {"web": ["x"]}                                           # o da main'in gerisindeyse beklemek kazandırmaz
    assert not o.yields(a)
    late[a.id] = {"web": ["x"]}
    a.data["yield_spent"] = 31 * 60
    assert not o.yields(a)                                                # süre dolunca iş kendiliğinden sürer


def test_total_wait_is_limited_and_then_the_job_goes_first(world, monkeypatch):  # noqa: F811
    """conduit-hub#571: her işi ayrı ayrı 30 dakikaya kadar bekleyebiliyordu; sırada toplam 45 dakika durdu."""
    o = world[0]
    (a, b, c), _ = jobs(o, monkeypatch, (2, "verify", "", {"first_approved": "2026-01-03"}), (3, "verify", "gate", {"first_approved": "2026-01-01"}), (4, "verify", "gate", {"first_approved": "2026-01-02"}))
    monkeypatch.setattr(o, "behind", lambda w: {"web": ["x"]})
    clock = [1_000_000.0]
    monkeypatch.setattr("orchestrator.machine.time.time", lambda: clock[0])
    for n in range(100):
        if not o.yields(a):
            break
        clock[0] += 60
        if n == 15:
            o.store.transition(b, "deployed_test", "done")               # önündeki değişir, süre baştan başlamaz
    assert 30 <= n <= 32 and set(a.data["yielded"]) == {b.id, c.id}
    o.store.save(a)
    assert o.yields(c) and not o.yields(a)                                # artık ötekiler onu bekler
    c.data["yield_spent"] = 0
    clock[0] += 5 * 3600                                                  # orchestrator kapalıydı: beklenmiş sayılmaz
    assert o.yields(c) and c.data["yield_spent"] == 120


def test_job_keeps_its_turn_while_its_spec_is_checked_against_a_finished_job(world, monkeypatch):  # noqa: F811
    """conduit-hub#570: önündeki üç iş birkaç dakikalığına spec gözden geçirmesindeydi; öne geçip boşa main aldı."""
    o = world[0]
    amend = {"from": "verify", "head": "x", "new": True}
    (first, other, ready, _), _ = jobs(o, monkeypatch, (2, "intent", "", {"first_approved": "2026-01-01", "amend": amend}), (3, "verify", "", {"first_approved": "2026-01-02"}),
                                       (4, "verify", "gate", {"first_approved": "2026-01-03"}), (5, "intent", "queued", {"waits_for": ["c2"]}))
    late = {other.id: {"web": ["x"]}}
    monkeypatch.setattr(o, "behind", lambda w: late.get(w.id, {}))
    assert o.yields(other) and not o.yields(ready)                        # güncel ve hazır iş gözden geçirmeyi beklemez
    o.store.transition(first, "intent", "lint", "spec değişti")           # insan onayı isteyecek: bitmeye yakın değil
    assert o.near(first) == -1
    first.data["amend"] = {**amend, "from": "build"}
    o.store.transition(first, "intent", "")
    assert o.near(first) == -1


def test_job_is_reviewed_while_it_waits_for_its_turn(world, tmp_path, monkeypatch):  # noqa: F811
    """Koşu 9: işler sırada toplam 119 dakika incelenmeden bekledi; sırası gelen iş incelemeye ancak o zaman başladı."""
    o, gh, wi, _ = world
    wi = drive(o, wi, {"verify"})
    (lead, _), _ = jobs(o, monkeypatch, (2, "verify", "gate", {}), (3, "intent", "queued", {"waits_for": ["c2"]}))
    real = o.behind
    monkeypatch.setattr(o, "behind", lambda w: {} if w.id == lead.id else real(w))
    advance_main(o, tmp_path, API, {"src/other.py": "2\n"})
    head = o.pr_field(wi, API, "work_head")

    def count(event: str) -> int:
        return len([r for r in o.store.audit_rows(wi.id, 500) if r["event"] == event])
    for _ in range(8):
        o.advance(wi)
        wi = o.store.get(wi.id)
    assert (wi.state, wi.step) == ("verify", "gate") and wi.data["reviewed"] and o.pr_field(wi, API, "work_head") == head
    assert (count("verdict"), count("branch.refreshed"), count("pr.merged")) == (2, 0, 0)   # incelendi; ne main aldı ne merge oldu
    o.store.transition(lead, "parked")
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert (count("verdict"), count("branch.refreshed"), count("verdict.carried")) == (2, 1, 1)   # main bir kez alındı, inceleme taşındı


def test_merge_turns_never_wait_in_a_circle(world, monkeypatch):  # noqa: F811
    import itertools
    o = world[0]
    ws, _ = jobs(o, monkeypatch, (2, "verify", "gate", {}), (3, "verify", "gate", {}), (4, "verify", "gate", {}))
    late: dict = {}
    monkeypatch.setattr(o, "behind", lambda w: late.get(w.id, {}))
    monkeypatch.setattr(o, "siblings", lambda wi: [w for w in ws if w is not wi])
    monkeypatch.setattr(o.store, "save", lambda w: None)
    monkeypatch.setattr(o.store, "audit", lambda *a: None)
    for steps in itertools.product([("build", "ci"), ("build", ""), ("verify", "gate")], repeat=3):
        for rounds in itertools.product([0, 2, 3], repeat=3):
            for old in itertools.product([False, True], repeat=3):
                late.clear()
                for w, (state, step), n, b in zip(ws, steps, rounds, old):
                    w.state, w.step = state, step
                    w.data.update(rounds={"refresh": n}, yielded={}, yield_spent=0, merging_main=True)
                    late.update({w.id: {"web": ["x"]}} if b else {})
                assert not all([o.yields(w) for w in ws]), (steps, rounds, old)


def test_yielding_job_neither_merges_nor_reruns_its_tests(world, tmp_path, monkeypatch):  # noqa: F811
    o, gh, wi, _ = world
    wi = drive(o, wi, {"verify"})
    (lead, _), _ = jobs(o, monkeypatch, (2, "verify", "gate", {}), (3, "intent", "queued", {"waits_for": ["c2"]}))
    real = o.behind
    monkeypatch.setattr(o, "behind", lambda w: {} if w.id == lead.id else real(w))
    advance_main(o, tmp_path, API, {"src/other.py": "2\n"})
    head = o.pr_field(wi, API, "work_head")
    o.advance(wi)
    assert o.store.get(wi.id).state == "verify" and o.pr_field(wi, API, "work_head") == head
    o.store.transition(lead, "parked")
    wi = drive(o, wi, {"merged_test"})                        # öncelikli iş yoldan çekilince main bir kez alınır ve iş merge olur
    assert len([r for r in o.store.audit_rows(wi.id) if r["event"] == "branch.refreshed"]) == 1


def added(name: str, sid: str, op: str = "ADDED", head: str = "") -> str:
    return f"{head}## {op} Requirements\n\n### Requirement: {name}\nSistem {name} yapmalıdır (SHALL).\n\n#### Scenario: {sid} {name}\n- **WHEN** x\n- **THEN** y\n"


@pytest.mark.parametrize("text, free", [
    (added("Başka alan", "AC-version-011"), True),
    (added("Bir alan", "AC-version-011"), False),                                       # aynı ad
    (added("Başka alan", "AC-version-010"), False),                                     # aynı numara
    (added("Başka alan", "AC-version-011", "MODIFIED"), False),                         # mevcut kural değişiyor
    (added("Başka alan", "AC-version-011", head="## Purpose\n\nyeni\n\n"), False),      # capability'yi ikisi de açıyor
    ("x\n", False)])
def test_only_separate_additions_to_one_spec_run_side_by_side(world, tmp_path, monkeypatch, text, free):  # noqa: F811
    """conduit-hub#414, #415, #416: yalnızca veri indirme dosyasına birer alan ekledikleri için sırayla koşuyorlardı."""
    o, gh, first, seen = world
    repo = o.repo(HUB)
    repo.sync()
    advance_main(o, tmp_path, HUB, {f"openspec/changes/{first.data['change_id']}/specs/version/spec.md": added("Bir alan", "AC-version-010")})
    wi = o.store.create("conduit", HUB, 2, "sha")
    wi.data["change_id"] = "mine"
    spec_branch(tmp_path, wi, "version", text)
    repo.git("fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    monkeypatch.setattr(repo, "sync", lambda: None)
    assert (o.ahead(wi) == {}) is free
    o.policy.limits["orchestrator"]["parallel_additions"] = False
    assert o.ahead(wi)


def test_archives_that_write_the_same_spec_do_not_overlap(world, tmp_path):  # noqa: F811
    o, gh, first, seen = world
    repo = o.repo(HUB)
    repo.sync()
    advance_main(o, tmp_path, HUB, {f"openspec/changes/{c}/specs/{cap}/spec.md": "x\n" for c, cap in (("mine", "version"), ("far", "baska"))})
    mine, far = (o.store.create("conduit", HUB, n, "sha") for n in (2, 3))
    mine.data["change_id"], far.data["change_id"] = "mine", "far"
    first.state, first.step = "deployed_test", "archive_ci"
    o.store.save(first)
    assert o.archiving(mine, repo) and not o.archiving(far, repo)
    first.step = "done"
    o.store.save(first)
    assert not o.archiving(mine, repo)
    for w in (first, mine):              # ikisi birden hazır: yalnızca biri bekler
        w.state, w.step = "deployed_test", "archive"
        o.store.save(w)
    assert sorted([o.archiving(first, repo), o.archiving(mine, repo)]) == [False, True]


def test_number_chosen_but_not_pushed_yet_is_taken(world, tmp_path):  # noqa: F811
    """conduit-hub#414 ile #416 bir saniye arayla yazıldı, ikisi de AC-data-export-020'yi aldı."""
    o, gh, first, seen = world
    repo = o.repo(HUB)
    repo.sync()

    def write_spec(n: int, change: str, sid: str) -> str:
        wi = o.store.create("conduit", HUB, n, "sha")
        wi.data["change_id"] = change
        f = f"openspec/changes/{change}/specs/notes/spec.md"
        ws = write(tmp_path / change, {f"repo/{f}": added(change, sid)})
        o.free_numbers(wi, repo, sessions.SessionResult("intent-agent", True, changed=[f], workspace=ws))
        return (ws / "repo" / f).read_text(encoding="utf-8")
    assert "AC-notes-020" in write_spec(2, "bir", "AC-notes-020")
    assert "AC-notes-021" in write_spec(3, "iki", "AC-notes-020")
    advance_main(o, tmp_path, HUB, {"openspec/changes/uc/specs/notes/spec.md": added("uc", "AC-notes-030")})   # main'deki başka change
    assert "AC-notes-031" in write_spec(4, "dort", "AC-notes-030")
