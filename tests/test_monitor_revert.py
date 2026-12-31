"""İzleme komutları, komut bekleme uyarısı, SHA'dan iş bulma ve geri alma."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from checks.common.policy import Policy
from orchestrator import chain, monitor, revert, signals
from orchestrator.gitops import GitError, Repo
from tests.test_orchestrator import REPO, FakeGH, orch

P = Policy()
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def git(d, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=d, check=True, capture_output=True, text=True).stdout.strip()


def merge(d, name, files):
    git(d, "checkout", "-qb", name, "main")
    for f, text in files.items():
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        (d / f).write_text(text, encoding="utf-8")
    git(d, "add", "-A")
    git(d, "commit", "-qm", name)
    git(d, "checkout", "-q", "main")
    git(d, "merge", "-q", "--no-ff", "-m", f"merge {name}", name)
    return git(d, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    (src / "a.txt").write_text("1\n2\n3\n", encoding="utf-8")
    git(src, "add", "-A")
    git(src, "commit", "-qm", "ilk")
    r = Repo(REPO, tmp_path / "home", "x")
    r.dir.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(src), str(r.dir))
    r.sync = lambda: git(r.dir, "fetch", "-q", "origin")
    r.src = src
    return r


def job(tmp_path, repo, gh=None):
    o = orch(tmp_path / "home", gh or FakeGH())
    o.repo = lambda full: repo
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    return o, wi


def merged(o, wi, pr, sha, kind):
    o.store.audit(wi.id, "orchestrator", "pr.merged", {"repo": REPO, "pr": pr, "sha": sha, "kind": kind, "head": f"{pr}" * 7})


# --- SHA'dan iş ---------------------------------------------------------------------------
def test_sha_belongs_to_the_job_that_merged_it(tmp_path):
    o = orch(tmp_path, FakeGH())
    a, b = o.store.create("p", REPO, 45, "s"), o.store.create("p", REPO, 5, "s")
    merged(o, a, 7, "8e51014" + "0" * 33, "work")
    o.store.audit(b.id, "coder", "session.started", {"commit": "8e51014" + "0" * 33})   # aynı commit sonraki işin başlangıcı
    assert chain.find(o.store, "8e51014").id == a.id
    assert chain.find(o.store, "45").id == a.id and chain.find(o.store, "#5").id == b.id


# --- geri alma ----------------------------------------------------------------------------
def test_revert_plan_is_clean_and_leaves_main_as_before(tmp_path, repo):
    o, wi = job(tmp_path, repo)
    before = git(repo.src, "rev-parse", "main^{tree}")
    merged(o, wi, 3, merge(repo.src, "spec", {"openspec/x.md": "x"}), "spec")
    merged(o, wi, 4, merge(repo.src, "work", {"a.txt": "1\n2 değişti\n3\n", "migrations/versions/001_x.py": "x"}), "work")
    p = revert.plan(o, wi, "yanlış")
    r = p["repos"][0]
    assert p["clean"] and [m["pr"] for m in r["merges"]] == [4, 3]
    assert git(repo.dir, "rev-parse", r["sha"] + "^{tree}") == before
    assert f"Reverts-Work-Item: {wi.id}" in git(repo.dir, "log", "-1", "--format=%B", r["sha"])
    assert r["migrations"] == ["migrations/versions/001_x.py"] and "Migration geri alınıyor" in revert.markdown(p)
    assert len(git(repo.dir, "worktree", "list").splitlines()) == 1


@pytest.mark.parametrize("later", [{"a.txt": "1\n2 başka\n3\n"}, {"migrations/versions/002_y.py": "y"}])
def test_revert_stops_when_another_job_built_on_it(tmp_path, repo, later):
    o, wi = job(tmp_path, repo)
    merged(o, wi, 4, merge(repo.src, "work", {"a.txt": "1\n2 değişti\n3\n", "migrations/versions/001_x.py": "x"}), "work")
    merge(repo.src, "sonraki", later)
    p = revert.plan(o, wi)
    assert not p["clean"] and p["repos"][0]["conflicts"] and "yeni bir intent" in revert.markdown(p)
    with pytest.raises(GitError):
        revert.open_prs(o, wi, p, "neden", FakeGH())


def test_unmerged_job_has_nothing_to_revert(tmp_path, repo):
    o, wi = job(tmp_path, repo)
    p = revert.plan(o, wi)
    assert not p["clean"] and "hiç merge olmamış" in revert.markdown(p)


class RevertGH(FakeGH):
    def __init__(self, state):
        super().__init__()
        self.state = state

    def get(self, path, **kw):
        n = int(path.rsplit("/", 1)[1])
        return {"state": self.state[n][0], "merged": self.state[n][1], "merged_by": {"login": "sahinaksoy", "type": "User"}, "merge_commit_sha": "m"}


def test_result_of_the_revert_is_audited_once(tmp_path, repo):
    gh = RevertGH({8: ("closed", True), 9: ("open", False)})
    o, wi = job(tmp_path, repo, gh)
    o.store.audit(wi.id, "human:sahinaksoy", "revert.opened", {"prs": [{"repo": REPO, "pr": 8, "url": "u"}, {"repo": REPO, "pr": 9, "url": "u"}], "reason": "n"})
    names = lambda: [r["event"] for r in o.store.audit_rows(wi.id) if r["event"].startswith("revert.")]  # noqa: E731
    revert.watch(o)
    revert.watch(o)
    assert names() == ["revert.opened", "revert.pr"] and not gh.posts
    gh.state[9] = ("closed", True)
    revert.watch(o)
    revert.watch(o)
    assert names() == ["revert.opened", "revert.pr", "revert.pr", "revert.closed"] and len(gh.posts) == 1
    rows = o.store.audit_rows(wi.id)
    assert next(r for r in rows if r["event"] == "revert.pr")["actor"] == "human:sahinaksoy"
    assert "Geri alma tamamlandı" in chain.markdown(chain.trace(o.store, wi))


# --- komut bekleme uyarısı -------------------------------------------------------------------
def transcript(d, seconds):
    t = NOW - timedelta(minutes=30)
    d.mkdir(parents=True)
    rows = [{"type": "assistant", "timestamp": t.isoformat(), "message": {"content": [{"type": "tool_use", "id": "1", "name": "Bash", "input": {"command": "factory-test"}}]}},
            {"type": "user", "timestamp": (t + timedelta(seconds=seconds)).isoformat(), "message": {"content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}]}}]
    (d / "x.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")


def test_long_command_raises_a_warning(tmp_path):
    transcript(tmp_path / "s", 600)
    w = signals.waited(tmp_path / "s")
    assert w == {"seconds": 600, "longest": 600, "command": "factory-test"} and signals.waited(tmp_path / "yok") == {}
    row = {"seq": 1, "ts": NOW.isoformat(), "work_item": "WI-1", "actor": "coder", "event": "session.finished", "detail": {"ok": True, "seconds": 900, "session": "WI-1-coder-1", "waited": w}}
    rules = P.limits["signals"]["rules"]
    found = signals.find([row], [], rules, NOW, 30)
    assert [s["rule"] for s in found] == ["session_waiting"] and "10 dakika" in found[0]["text"]
    row["detail"]["waited"] = w | {"longest": 200}
    assert signals.find([row], [], rules, NOW, 30) == []


# --- izleme --------------------------------------------------------------------------------------
def test_overview_and_log_are_read_only(tmp_path):
    o = orch(tmp_path, FakeGH())
    wi = o.store.create("p", REPO, 12, "s")
    o.store.transition(wi, "spec", "", "spec hazır")
    o.store.audit(wi.id, "orchestrator", "error", {"error": "x"})
    top, store = o.store.head(), monitor.readonly(tmp_path)
    j = monitor.overview(store, datetime.now(timezone.utc))[0]
    assert j["issue"].endswith("#12") and "onayını bekliyor" in j["doing"] and "#12" in monitor.show_overview([j])
    lines = []
    assert monitor.log(tmp_path, "#12", problems=True, out=lines.append) == 0 and len(lines) == 1 and "error" in lines[0]
    assert monitor.log(tmp_path, "#99", out=lines.append) == 1
    with pytest.raises(Exception, match="readonly"):
        store.db.execute("DELETE FROM audit")
    assert o.store.head() == top


def test_overview_names_the_job_that_is_waited_for_now(tmp_path):
    """conduit-hub#606: beklenen iş değişti, liste biten işi göstermeyi sürdürdü."""
    o = orch(tmp_path, FakeGH())
    first, wi = o.store.create("p", REPO, 11, "s"), o.store.create("p", REPO, 12, "s")
    first.data["change_id"], wi.data["waits_for"] = "add-new", ["add-new", "add-gone"]
    o.store.save(first)
    o.store.transition(wi, "spec", "queued", "aynı capability'de süren iş: add-old")
    j = next(j for j in monitor.overview(monitor.readonly(tmp_path), datetime.now(timezone.utc)) if j["issue"].endswith("#12"))
    assert j["doing"] == "sırada: beklediği iş: #11, add-gone"


def test_health_sees_a_dead_orchestrator_and_a_silent_job(tmp_path):
    o = orch(tmp_path, FakeGH())
    now = datetime.now(timezone.utc)
    check = lambda at: dict(zip(("beat", "docker", "stuck", "errors", "backup", "anchor", "disk"), (g for g, _ in monitor.health(monitor.readonly(tmp_path), P.limits, at, 100))))  # noqa: E731
    assert not check(now)["beat"]
    o._tick = lambda: None
    o.tick()
    assert all(check(datetime.now(timezone.utc)).values())
    o._runner_since = now.isoformat(timespec="seconds")
    o.tick()
    assert not check(datetime.now(timezone.utc))["docker"]
    wi = o.store.create("p", REPO, 12, "s")
    o.store.transition(wi, "build", "ci", "x")
    late = check(now + timedelta(hours=1))
    assert not late["beat"] and not late["stuck"]
    o.store.transition(wi, "spec", "", "onay bekliyor")
    assert check(now + timedelta(hours=1))["stuck"]


def test_overlapping_commands_are_counted_once(tmp_path):
    """İki komut aynı anda beklenince toplam, session'ın süresini aşıyordu (conduit-hub#683)."""
    t = NOW - timedelta(minutes=30)
    (tmp_path / "s").mkdir()
    rows = [(0, "tool_use", {"id": "1", "name": "Bash", "input": {"command": "a"}}), (10, "tool_use", {"id": "2", "name": "Bash", "input": {"command": "b"}}),
            (100, "tool_result", {"tool_use_id": "1"}), (130, "tool_result", {"tool_use_id": "2"})]
    (tmp_path / "s" / "x.jsonl").write_text("\n".join(json.dumps({"timestamp": (t + timedelta(seconds=s)).isoformat(), "message": {"content": [{"type": k} | c]}}) for s, k, c in rows), encoding="utf-8")
    assert signals.waited(tmp_path / "s") == {"seconds": 130, "longest": 120, "command": "b"}
