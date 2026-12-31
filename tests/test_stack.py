"""Merge stack: sıradaki iş öndekinin commit'leriyle birlikte sınanır (orchestrator/stack.py)."""
import json

import pytest

from checks.gate_policy.__main__ import pushers
from orchestrator import chain, interactions
from tests.test_multi_repo import API, HUB, WEB, advance_main, drive, fetch_once, git, world, write  # noqa: F401


def ref(o, full, sha):
    return git("rev-parse", sha, cwd=o.repo(full).dir)


def fetch(o, full):
    o.repo(full).git("fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*")


def lead_job(o, tmp_path, files: dict[str, dict[str, str]]):
    """Güncel main'den dallanmış, incelemeden geçmiş, sırada önde (başka işi bekleten) bir iş; PR set'i API ve hub."""
    a = o.store.create("conduit", HUB, 2, "sha")
    a.data.update(change_id="c2", multi=True, reviewed={"x": "y"}, pr_set=[API, HUB], code_repos=[API], prs={API: {"work_pr": 70}}, work_pr=71, notes_seen=["1"])
    for full in (API, HUB):
        src = write(tmp_path / "src" / full.split("/")[1], {})
        git("checkout", "-q", "-B", "lead", "main", cwd=src)
        write(src, files.get(full, {}))
        git("add", "-A", cwd=src)
        git("commit", "-q", "--allow-empty", "-m", "öndeki", cwd=src)
        git("push", "-q", str(tmp_path / "remotes" / f"{full}.git"), f"HEAD:refs/heads/wi/{a.id}/work", cwd=src)
        o.set_pr_field(a, full, "work_head", git("rev-parse", "HEAD", cwd=src).strip())
        git("checkout", "-q", "main", cwd=src)
        fetch(o, full)
    o.store.transition(a, "build", "ci")
    b = o.store.create("conduit", HUB, 3, "sha")
    b.data.update(change_id="c3", waits_for=["c2"], notes_seen=["1", "2"])
    o.store.transition(b, "intent", "queued")
    return a


def merge_lead(o, tmp_path, a):
    for full in (API, HUB):
        src = tmp_path / "src" / full.split("/")[1]
        git("merge", "-q", "--no-ff", "-m", "merge", "lead", cwd=src)
        git("push", "-q", str(tmp_path / "remotes" / f"{full}.git"), "main", cwd=src)
        fetch(o, full)
        o.set_pr_field(a, full, "merge_sha", "m" * 40)
    o.store.transition(a, "deployed_test", "done")


@pytest.fixture
def pair(world, tmp_path, monkeypatch):  # noqa: F811
    o, gh, wi, seen = world
    o.policy.limits["orchestrator"]["merge_stack"] = 1
    gh.patches = []
    gh.patch = lambda path, body=None, **k: gh.patches.append((path, body))
    wi = drive(o, wi, {"verify"})
    while wi.step != "gate":
        o.advance(wi)
        wi = o.store.get(wi.id)
    wi.data["notes_seen"] = ["2", "3"]
    o.store.save(wi)
    advance_main(o, tmp_path, API, {"src/other.py": "2\n"})   # iş main'in gerisinde: sırası gelene kadar main almazdı

    def start(files=None):
        return lead_job(o, tmp_path, files or {API: {"src/lead.py": "1\n"}, HUB: {"acceptance/lead/test_l.py": "x\n"}})
    return o, gh, wi, seen, start


def step(o, wi, n=1):
    for _ in range(n):
        o.advance(o.store.get(wi.id))
    return o.store.get(wi.id)


def events(o, wi):
    return [r["event"] for r in o.store.audit_rows(wi.id, 500)]


def test_next_job_is_tested_on_top_of_the_first_and_merges_without_another_run(pair, tmp_path):
    o, gh, wi, seen, start = pair
    a, was, sessions = start(), o.pr_field(wi, API, "work_head"), len(seen)
    wi = step(o, wi)
    head = o.pr_field(wi, API, "work_head")
    assert (wi.state, wi.step) == ("verify", "stack") and head != was
    assert {"src/lead.py", "src/other.py", "src/new.py"} <= set(gh.tree(API, head)) and "acceptance/lead/test_l.py" in gh.tree(HUB, wi.data["work_head"])
    wi = step(o, wi, 4)
    runs, merges = len(gh.runs), [x for x in gh.log if x[0] == "merge"]
    assert wi.data["stack"]["ci"] == "success" and wi.step == "stack" and not merges      # öndeki merge olmadan merge olmaz
    assert not o.yields(a) and o.near(wi) >= 0                                             # öndeki, üstündeki işe yol vermez
    merge_lead(o, tmp_path, a)
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert len(gh.runs) == runs and len(seen) == sessions and o.pr_field(wi, API, "work_head") == head   # ne yeni koşu ne yeni session
    ev = events(o, wi)
    assert ev.count("stack.taken") == ev.count("stack.landed") == ev.count("verdict.carried") == 1 and "branch.refreshed" not in ev
    # zincir: birlikte sınanan head ancak öndeki merge olduğu kaydıyla geçerlidir
    rows = o.store.audit_rows(wi.id, 500)
    assert not [g for g in chain.check(rows, wi) if "stack" in g]
    assert len([g for g in chain.check([r for r in rows if r["event"] != "stack.landed"], wi) if "stack.landed" in g]) == 3


def test_holdout_asked_in_the_stack_is_not_asked_again(pair):
    o, gh, wi, _, _ = pair
    o.policy.mode = lambda name: "observe"
    asked, real = [], gh.post
    gh.post = lambda path, body=None, **k: asked.append(json.loads(body["inputs"]["refs"])) if "holdout.yml" in path else real(path, body, **k)
    sha = wi.data["work_head"]
    wi.data["holdout"] = {"repo": "tezgah-ai/h", "branch": "b", "tests_dir": "t"}
    wi.data["stack_refs"] = {"head": sha, "refs": {"conduit-x": "f" * 40}}
    o.dispatch_holdout(wi, sha)
    assert asked[0]["conduit-x"] == "f" * 40 and set(asked[0]) == {"conduit-x", "conduit-api", "conduit-web"}
    wi.data["holdout"]["stacked"] = sha
    o.dispatch_holdout(wi, sha)
    assert len(asked) == 1
    o.dispatch_holdout(wi, sha)      # `resume` sonrası aynı commit için yeniden istenebilir
    assert len(asked) == 2


def test_closed_setting_keeps_todays_behaviour(pair):
    o, gh, wi, seen, start = pair
    start()
    o.policy.limits["orchestrator"]["merge_stack"] = 0
    head = o.pr_field(wi, API, "work_head")
    wi = step(o, wi, 3)
    assert wi.step == "gate" and o.pr_field(wi, API, "work_head") == head and "stack" not in wi.data


def test_first_job_leaves_the_queue_and_the_branch_goes_back(pair):
    o, gh, wi, seen, start = pair
    a, was = start(), {r: o.pr_field(wi, r, "work_head") for r in (API, WEB, HUB)}
    wi = step(o, wi, 2)
    o.store.transition(a, "build", "")
    wi = step(o, wi)
    assert (wi.state, wi.step) == ("verify", "") and "stack" not in wi.data
    for r in was:
        assert o.pr_field(wi, r, "work_head") == was[r] == gh.head(r, f"wi/{wi.id}/work")
    o.store.transition(a, "parked")
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test" and "src/lead.py" not in gh.tree(API, o.pr_field(wi, API, "work_head")), wi.parked_reason


def test_red_run_waits_for_the_first_job_before_going_to_the_coder(pair, tmp_path):
    o, gh, wi, seen, start = pair
    a, sessions = start(), len(seen)
    gh.fail_acceptance = 1
    wi = step(o, wi, 4)
    assert wi.data["stack"]["ci"] == "failure" and wi.step == "stack" and len(seen) == sessions
    merge_lead(o, tmp_path, a)
    wi = step(o, wi, 2)
    assert (wi.state, wi.step) == ("build", "")                       # hata şimdi gerçektir: bugünkü gibi coder'a gider
    assert "stack" not in wi.data


def test_main_that_moved_further_makes_the_run_worthless(pair, tmp_path):
    o, gh, wi, seen, start = pair
    a = start()
    wi = step(o, wi, 4)
    merge_lead(o, tmp_path, a)
    advance_main(o, tmp_path, API, {"src/third.py": "3\n"})
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert "src/third.py" in gh.tree(API, o.pr_field(wi, API, "work_head")) and events(o, wi).count("branch.refreshed") == 1
    landed = next(r["detail"] for r in o.store.audit_rows(wi.id, 500) if r["event"] == "stack.landed")
    assert not landed["fresh"] and landed["behind"] == {API: ["src/third.py"]}


def test_conflict_leaves_the_branch_as_it_was_and_is_not_tried_again(pair):
    o, gh, wi, seen, start = pair
    was = o.pr_field(wi, API, "work_head")
    start({API: {"src/new.py": "başka\n"}})
    wi = step(o, wi, 5)
    assert o.pr_field(wi, API, "work_head") == was == gh.head(API, f"wi/{wi.id}/work")
    assert events(o, wi).count("stack.taken") == events(o, wi).count("stack.dropped") == 1 and wi.state == "verify"


def test_foreign_commit_on_the_branch_is_never_overwritten(pair, tmp_path):
    o, gh, wi, seen, start = pair
    a = start()
    wi = step(o, wi, 2)
    src = tmp_path / "src" / "conduit-api"
    remote = str(tmp_path / "remotes" / f"{API}.git")
    git("fetch", "-q", remote, f"wi/{wi.id}/work", cwd=src)
    git("checkout", "-q", "--detach", "FETCH_HEAD", cwd=src)
    write(src, {"src/insan.py": "1\n"})
    git("add", "-A", cwd=src)
    git("commit", "-q", "-m", "insan", cwd=src)
    git("push", "-q", remote, f"HEAD:refs/heads/wi/{wi.id}/work", cwd=src)
    o.store.transition(a, "parked")
    wi = step(o, wi)
    assert wi.state == "parked" and "src/insan.py" in gh.tree(API, gh.head(API, f"wi/{wi.id}/work"))


def test_spec_is_checked_against_the_first_job_while_waiting(pair):
    o, gh, wi, seen, start = pair
    a = start()
    wi.data.update(notes_seen=["3"], spec_head="abc", interactions={"2": "menü aynı"})
    o.store.save(wi)
    wi = step(o, wi)
    assert wi.step == "stack" and [w.id for w, _ in interactions.due(o, wi)] == [a.id]
    wi = step(o, wi)
    assert (wi.state, wi.data["amend"]["from"]) == ("intent", "verify") and "#2 merge olmak üzere" in wi.data["amend"]["why"] and o.near(wi) >= 0


def test_stale_pull_request_is_refreshed_before_the_gate(pair, tmp_path):
    """factory-drill-fixture#298: öndeki merge olunca GitHub, PR'da onun dosyalarını göstermeye devam etti."""
    o, gh, wi, seen, start = pair
    a = start()
    old = o.repo(API).sha("origin/main")
    n = o.pr_field(wi, API, "work_pr")
    gh.prs[API][n]["base"] = {"ref": "main", "sha": old}
    wi = step(o, wi, 4)
    merge_lead(o, tmp_path, a)
    wi = step(o, wi)
    assert wi.step == "stack" and gh.patches == [(f"repos/{API}/pulls/{n}", {"base": "main"})]
    gh.prs[API][n]["base"]["sha"] = o.repo(API).sha("origin/main")
    wi = step(o, wi)
    assert (wi.state, wi.step) == ("build", "ci") and len(gh.patches) == 1


@pytest.mark.parametrize("back, who", [("t1", {"c1": "coder", "t1": "test-writer"}), ("yeni", {"c1": "coder", "yeni": "coder"})])
def test_going_back_to_a_known_commit_keeps_who_pushed_it(back, who):
    acts = [("branch_creation", "c1", "coder"), ("push", "t1", "test-writer"), ("push", "s1", "coder"), ("force_push", back, "coder")]

    class GH:
        def paginate(self, *a, **k):
            return [{"activity_type": t, "after": s, "actor": x} for t, s, x in reversed(acts)]
    assert pushers(GH(), "o/r", "b", list(who)) == who
