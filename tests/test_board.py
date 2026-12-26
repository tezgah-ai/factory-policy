"""İşlerin GitHub Projects board'undaki görünen kopyası."""
from __future__ import annotations

import pytest

from orchestrator import board
from tests.test_orchestrator import REPO, FakeGH, orch

PROJECT = "factory-drill-fixture"


class IssueGH(FakeGH):
    def get(self, path, **kw):
        return {"node_id": "I_" + path.split("/")[-1]} if "/issues/" in path else super().get(path, **kw)


class BoardGH:
    def __init__(self):
        self.calls, self.fail, self.columns = [], None, board.COLUMNS

    def graphql(self, q, v):
        if self.fail:
            raise RuntimeError(self.fail)
        if q == board.FIELDS:
            f = [{"id": n, "name": n} for n in (board.COST, board.MINUTES)] + [{}, {"id": board.STATUS, "name": board.STATUS, "options": [{"id": c, "name": c} for c in self.columns]}]
            return {"organization": {"projectV2": {"id": "P", "fields": {"nodes": f}}}}
        if q == board.ADD:
            self.calls.append(("add", v["c"]))
            return {"addProjectV2ItemById": {"item": {"id": "C" + v["c"]}}}
        self.calls.append(("archive", v["i"]) if q == board.ARCHIVE else (v["f"], next(iter(v["v"].values()))))
        return {}

    def take(self):
        out, self.calls = self.calls, []
        return out


@pytest.fixture
def world(tmp_path, monkeypatch):
    o = orch(tmp_path, IssueGH())
    monkeypatch.setitem(o.policy.projects["projects"][PROJECT], "board", 2)
    o.board = board.Board(o, BoardGH())
    return o, o.board._gh, o.store.create(PROJECT, REPO, 7, "sha")


def test_card_is_added_and_status_is_written_twice_then_silence(world):
    o, gh, _ = world
    o.board.sync()
    assert gh.take() == [("add", "I_7"), (board.STATUS, board.SPEC), (board.COST, 0)]
    o.board.sync()   # "Item added to project" workflow'u ezmiş olabilir
    assert gh.take() == [(board.STATUS, board.SPEC)]
    assert o.board.sync() == 0 and gh.take() == []


def test_every_state_has_a_column(world):
    o, _, wi = world
    from orchestrator.store import STATES
    for s in STATES:
        wi.state, wi.step = s, ""
        assert s == "cancelled" or o.board.wanted(wi)[board.STATUS] in board.COLUMNS
    for s, step, col in (("intent", "waiting_answer", board.WAITING), ("intent", "lint", board.SPEC), ("spec", "", board.WAITING), ("spec", "gate", board.BUILD), ("verify", "gate", board.VERIFY)):
        wi.state, wi.step = s, step
        assert o.board.wanted(wi)[board.STATUS] == col


def test_only_changes_are_written_with_cost_and_minutes(world):
    o, gh, wi = world
    o.board.sync(), o.board.sync(), gh.take()
    wi = o.store.get(wi.id)
    wi.cost_usd = 2.357
    o.store.transition(wi, "build")
    o.board.sync()
    assert gh.take() == [(board.STATUS, board.BUILD), (board.COST, 2.36)]
    wi = o.store.get(wi.id)
    for ts, event, to in (("09:00:00", "point1.approved", None), ("10:00:00", "point1.approved", None), ("10:25:20", "transition", "deployed_test/archive"),
                          ("10:40:00", "transition", "deployed_test/archive"), ("11:00:00", "transition", "deployed_test/done")):
        o.store.audit(wi.id, "x", event, {"to": to})
        o.store.db.execute("UPDATE audit SET ts = ? WHERE seq = (SELECT MAX(seq) FROM audit)", (f"2026-12-26T{ts}+00:00",))
    wi.state, wi.step = "deployed_test", "done"
    o.store.save(wi)
    o.board.sync()
    assert gh.take() == [(board.STATUS, board.DONE), (board.MINUTES, 25)]
    assert o.board.sync() == 0


def test_cancelled_card_is_archived_once(world):
    o, gh, wi = world
    o.board.sync(), gh.take()
    o.store.transition(o.store.get(wi.id), "cancelled")
    o.store.transition(o.store.create(PROJECT, REPO, 8, "sha"), "cancelled")   # hiç kartı olmadı
    o.board.sync(), o.board.sync()
    assert gh.take() == [("archive", "CI_7")]


def test_failure_is_logged_once_and_retried(world):
    o, gh, _ = world
    gh.columns = board.COLUMNS[:-1]
    for _ in range(2):
        o.board._next.clear()
        assert o.board.sync() == 0
    errors = [r for r in o.store.audit_rows() if r["event"] == "error"]
    assert len(errors) == 1 and board.DONE in errors[0]["detail"]["error"]
    gh.columns = board.COLUMNS
    assert o.board.sync() == 0   # bekleme süresi dolmadı
    o.board._next.clear()
    assert o.board.sync() == 1


def test_project_without_board_is_untouched(world, monkeypatch):
    o, gh, _ = world
    monkeypatch.delitem(o.policy.projects["projects"][PROJECT], "board")
    gh.fail = "çağrılmamalı"
    assert o.board.sync() == 0


def test_tick_shows_new_job_before_its_first_session(world):
    o, gh, _ = world
    o.discover = lambda: None
    seen = []
    o.advance = lambda wi: seen.append(gh.take())
    o.tick()
    assert seen[0][0] == ("add", "I_7") and gh.take() == [(board.STATUS, board.SPEC)]
