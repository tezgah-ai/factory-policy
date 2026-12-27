"""İşlerin yan yana ilerlemesi ve aynı capability'ye dokunan işlerin sıraya girmesi."""
from __future__ import annotations

import threading
import time
from contextlib import nullcontext

from orchestrator import sessions
from orchestrator.__main__ import cmd_drain, cmd_run

from orchestrator.machine import ASKED, MARK

from .helpers import OPERATOR, write
from .test_multi_repo import API, HUB, advance_main, git, world  # noqa: F401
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


def spec_branch(tmp_path, wi, cap: str) -> None:
    src = tmp_path / "src" / "conduit-hub"
    git("fetch", "-q", str(tmp_path / "remotes" / f"{HUB}.git"), "main", cwd=src)
    git("checkout", "-q", "-B", "s", "FETCH_HEAD", cwd=src)
    write(src, {f"openspec/changes/mine/specs/{cap}/spec.md": "x\n"})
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
