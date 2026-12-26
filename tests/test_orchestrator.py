"""Orchestrator'ın GitHub'sız denenebilen parçaları: work item'sız PR'larda gate-policy isteği, test düzeltme turu."""
from __future__ import annotations

import pytest

from checks.common.policy import Policy
from orchestrator import machine, sessions
from orchestrator.machine import Orchestrator

P = Policy()
OPERATOR = {"login": "sahinaksoy", "id": 34480726}
REPO = "tezgah-ai/factory-drill-fixture"


class FakeGH:
    token = "x"

    def __init__(self, prs=(), statuses=None, kill="off"):
        self.prs, self.statuses, self.kill, self.posts = list(prs), statuses or {}, kill, []

    def get(self, path, **kw):
        if "/actions/variables/" in path:
            return {"value": self.kill}
        raise AssertionError(path)

    def paginate(self, path, **kw):
        if path.endswith("/pulls"):
            return self.prs
        if path.endswith("/statuses"):
            return self.statuses.get(path.split("/")[-2], [])
        return []

    def post(self, path, body=None, **kw):
        self.posts.append((path, body))
        return {}

    def delete(self, path, **kw):
        return None


def pr(number, ref, sha, user=OPERATOR):
    return {"number": number, "head": {"ref": ref, "sha": sha}, "user": user}


def orch(tmp_path, gh):
    return Orchestrator(tmp_path, P, gh)


def dispatched(gh):
    return [b["inputs"]["pr"] for p, b in gh.posts if p.endswith("/dispatches")]


def test_human_pr_gets_gate_policy_once(tmp_path):
    gh = FakeGH([pr(20, "docs-duzeltme", "a" * 40)])
    o = orch(tmp_path, gh)
    o.watch_untracked_prs()
    o.watch_untracked_prs()   # sonuç gelmeden yeniden istenmez
    assert dispatched(gh) == ["20"]


def test_pr_with_result_or_stranger_or_tracked_is_skipped(tmp_path):
    gh = FakeGH(statuses={"b" * 40: [{"context": "gate-policy", "state": "failure"}]})
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    gh.prs = [pr(21, "x", "b" * 40), pr(22, "y", "c" * 40, {"login": "yabanci", "id": 1}), pr(23, f"wi/{wi.id}/work", "d" * 40),
              pr(24, "wi/WI-01JFG8Q2Z3X4Y5V6W7T8S9R0AB/drill", "e" * 40)]
    o.watch_untracked_prs()
    assert dispatched(gh) == ["24"]   # izlenmeyen wi/ branch'i (drill) de istenir


def test_kill_switch_stops_dispatch(tmp_path):
    gh = FakeGH([pr(20, "x", "a" * 40)], kill="on")
    o = orch(tmp_path, gh)
    o.watch_untracked_prs()
    assert dispatched(gh) == []


def verdict(target):
    return {"verdict": "fail", "summary": "zayıf test", "findings": [{"severity": "high", "category": "weak_test", "target": target, "path": "acceptance/x.py", "summary": "s"}]}


def test_test_only_rejection_goes_to_test_fix_then_parks(tmp_path, monkeypatch):
    monkeypatch.setitem(P.limits["session"], "parallel", 1)   # sahte `session` tek tek çağrılır
    gh = FakeGH()
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data.update(work_head="a" * 40, work_pr=5, change_id="c")
    o.store.transition(wi, "verify", "")

    class R:
        def sync(self): pass
        def changed_files(self, a, b): return []
        def diff(self, a, b, c): return ""
    monkeypatch.setattr(o, "repo", lambda full: R())
    monkeypatch.setattr(o, "factory_yaml", lambda r: {"services": {}, "acceptance": {"report": "r.xml", "tool": "pytest"}})
    monkeypatch.setattr(o, "ci_result", lambda wi, sha, key: ({"conclusion": "success"}, tmp_path))
    monkeypatch.setattr(o, "change", lambda wi, ref="origin/main": (tmp_path, type("C", (), {"id": "c"})()))
    monkeypatch.setattr(o, "behavior_note", lambda wi: "")
    monkeypatch.setattr(o, "session", lambda wi, role, task, inputs, branch=None: sessions.SessionResult(role, True, request={"type": "done"}, verdict=verdict("test")))
    o.s_verify(wi, {"title": "t"})
    assert (wi.state, wi.step) == ("verify", "test_fix") and "zayıf test" in wi.data["feedback"]
    o.store.transition(wi, "verify", "")      # ikinci ret: sınır (1) doldu
    o.s_verify(wi, {"title": "t"})
    assert wi.state == "parked"


def test_test_fix_pushes_and_returns_to_ci(tmp_path, monkeypatch):
    gh = FakeGH()
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data.update(work_head="a" * 40, work_pr=5, change_id="c", feedback="bulgu")
    o.store.transition(wi, "verify", "test_fix")
    monkeypatch.setattr(o, "repo", lambda full: type("R", (), {"sync": lambda self: None})())
    monkeypatch.setattr(o, "change", lambda wi, ref="origin/main": (tmp_path, type("C", (), {"id": "c"})()))
    monkeypatch.setattr(o, "behavior_note", lambda wi: "")
    seen = {}

    def session(wi, role, task, inputs, branch=None):
        seen.update(role=role, task=task)
        return sessions.SessionResult(role, True, request={"type": "done"}, changed=["acceptance/x.py"])
    monkeypatch.setattr(o, "session", session)
    monkeypatch.setattr(machine.sessions, "push", lambda *a, **k: "b" * 40)
    o.s_verify(wi, {"title": "t"})
    assert seen["role"] == "test-writer" and "bulgu" in seen["task"]
    assert (wi.state, wi.step, wi.data["work_head"]) == ("build", "ci", "b" * 40)
    assert any(r["event"] == "tests.changed_after_red" for r in o.store.audit_rows(wi.id))


def test_tick_survives_unreachable_github(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())

    def down():
        raise OSError("getaddrinfo failed")
    monkeypatch.setattr(o, "discover", down)
    o.tick()
    o.tick()   # aynı hata audit log'u doldurmaz
    assert [r["event"] for r in o.store.audit_rows()] == ["error"]
    monkeypatch.setattr(o, "discover", lambda: None)
    o.tick()
    monkeypatch.setattr(o, "discover", down)
    o.tick()   # arada düzeldiyse yeniden yazılır
    assert [r["event"] for r in o.store.audit_rows()].count("error") == 2


def test_pr_opened_before_a_lost_answer_is_found_not_reopened(tmp_path, monkeypatch):
    """GitHub PR'ı açtı ama cevap zaman aşımına uğradı (conduit-hub#48, 2026-12-26)."""
    monkeypatch.setattr(machine.time, "sleep", lambda s: None)
    gh = FakeGH()
    o = orch(tmp_path, gh)

    class App(FakeGH):
        def post(self, path, body=None, **kw):
            self.posts.append(body)
            gh.prs = [pr(51, body["head"], "a" * 40)]
            raise TimeoutError("The read operation timed out")
    app = App()
    monkeypatch.setattr(o, "role_gh", lambda role, full: app)
    assert o.open_pr("archive", REPO, "wi/x/archive", "t", "b") == 51
    assert o.open_pr("archive", REPO, "wi/x/archive", "t", "b") == 51 and len(app.posts) == 1
