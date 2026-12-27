"""Nokta 1 onayı dışındaki insan adımlarında audit log'a müdahale eden yazılır."""
from __future__ import annotations

import pytest

from checks.common.github import GitHubError
from orchestrator import report
from tests.test_orchestrator import OPERATOR, REPO, FakeGH, orch


class IssueGH(FakeGH):
    """Tek issue: label'ları, event'leri ve yorumları verilir."""

    def __init__(self, labels=(), events=(), comments=(), fail=False):
        super().__init__()
        self.labels, self.events, self.comments, self.fail = list(labels), list(events), list(comments), fail

    def get(self, path, **kw):
        if path.endswith("/issues/1"):
            return {"state": "open", "labels": [{"name": n} for n in self.labels]}
        if path.endswith("/pulls/2"):
            return {"merged": False, "state": "open"}
        return super().get(path, **kw)

    def paginate(self, path, **kw):
        if path.endswith("/issues/1/events"):
            if self.fail:
                raise GitHubError(502, "GET", path, "bad gateway")
            return self.events
        if path.endswith("/issues/1/comments"):
            return self.comments
        return super().paginate(path, **kw)


def labeled(name, login, at, kind="User"):
    return {"event": "labeled", "label": {"name": name}, "actor": {"login": login, "type": kind}, "created_at": at}


def parked(tmp_path, gh):
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.parked_from = "verify"
    o.store.transition(wi, "parked", "", "gate-policy başarısız")
    return o, wi


def interventions(o, wi):
    return [(r["actor"], r["detail"]) for r in o.store.audit_rows(wi.id) if r["event"] == "intervention"]


def test_resume_records_who_added_the_label(tmp_path):
    gh = IssueGH(["resume"], [labeled("resume", "eski-kisi", "2026-12-25T10:00:00Z"), labeled("resume", "sahinaksoy", "2026-12-25T11:29:49Z"),
                              labeled("needs:technical", "baska-kisi", "2026-12-25T11:30:00Z")])
    o, wi = parked(tmp_path, gh)
    o.advance(wi)
    assert wi.state == "verify"
    assert interventions(o, wi) == [("human:sahinaksoy", {"kind": "resume", "at": "2026-12-25T11:29:49Z"})]
    m = report.collect(o.store)[0]
    assert m["interventions"] == ["resume"]                       # bir müdahale iki kez sayılmaz
    assert "Müdahale edenler: human:sahinaksoy 1" in report.markdown([m])


def test_resume_by_bot_is_not_recorded_as_human(tmp_path):
    o, wi = parked(tmp_path, IssueGH(["resume"], [labeled("resume", "x[bot]", "2026-12-25T11:29:49Z", "Bot")]))
    o.advance(wi)
    assert interventions(o, wi)[0][0] == "bot:x[bot]"


@pytest.mark.parametrize("fail", [False, True], ids=["event-yok", "okunamadi"])
def test_unknown_actor_does_not_block_resume(tmp_path, fail):
    o, wi = parked(tmp_path, IssueGH(["resume"], fail=fail))
    o.advance(wi)
    assert wi.state == "verify"
    assert interventions(o, wi)[0][0] == "human:bilinmiyor"


def test_answer_records_who_answered(tmp_path):
    gh = IssueGH(comments=[{"id": 7, "body": "Evet", "user": OPERATOR, "created_at": "2026-12-25T12:00:00Z"}])
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    o.store.transition(wi, "intent", "waiting_answer", "açık soru")
    o.s_intent(wi, {})
    assert interventions(o, wi) == [("human:sahinaksoy", {"kind": "soruya cevap", "at": "2026-12-25T12:00:00Z"})]


@pytest.mark.parametrize("state, step", [("spec", ""), ("intent", "queued")])   # sıra bekleyen iş de isteği hemen alır (conduit-hub#299)
def test_revise_records_who_asked(tmp_path, state, step):
    gh = IssueGH(comments=[{"id": 7, "body": "/revise kapsamı daralt", "user": OPERATOR, "created_at": "2026-12-25T12:00:00Z"}])
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data.update(spec_pr=2, spec_head="a" * 40)
    o.store.transition(wi, state, step, "intent-lint geçti")
    getattr(o, f"s_{state}")(wi, {})
    assert (wi.state, wi.step) == ("intent", "") and "kapsamı daralt" in wi.data["revise"]
    assert interventions(o, wi) == [("human:sahinaksoy", {"kind": "/revise", "at": "2026-12-25T12:00:00Z"})]


def test_report_shows_interventions_without_a_recorded_actor(tmp_path):
    o, wi = parked(tmp_path, IssueGH())
    o.store.transition(wi, "verify", "", "resume")               # bu kayıttan önceki audit log
    assert "kayıtta yok 1" in report.markdown(report.collect(o.store))


def test_lint_failure_is_recorded_with_its_rules(tmp_path):
    body = ("<!-- factory:gate-policy -->\n### ❌ gate-policy: 2 madde başarısız\n| ❌ | `point1-approval` | onay yok |  |\n"
            "### ❌ intent-lint: 1 madde başarısız\n| ❌ | `openspec-validate` | Requirement text is very long |  |\n| ✅ | `repos` |  |  |\n")
    o = orch(tmp_path, IssueGH())
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    o.lint_failed(wi, body)
    d = [r["detail"] for r in o.store.audit_rows(wi.id, 10) if r["event"] == "intent_lint.failed"]
    assert d[0]["rules"] == [{"rule": "openspec-validate", "message": "Requirement text is very long"}]
    assert "`openspec-validate` 1" in report.markdown(report.collect(o.store))


def test_lint_report_of_this_commit_is_awaited(tmp_path, monkeypatch):
    bodies = ["<!-- factory:gate-policy -->\neski\n<sub>head `aaaaaaa` · x</sub>", "<!-- factory:gate-policy -->\nyeni\n<sub>head `bbbbbbb` · x</sub>"]
    o = orch(tmp_path, IssueGH())
    monkeypatch.setattr(o.gh, "paginate", lambda *a, **kw: [{"body": bodies.pop(0) if len(bodies) > 1 else bodies[0]}], raising=False)
    monkeypatch.setattr("orchestrator.machine.time.sleep", lambda s: None)
    assert "yeni" in o.gate_comment(REPO, 1, "b" * 40)
    assert o.gate_comment(REPO, 1, "c" * 40) == "" and "yeni" in o.gate_comment(REPO, 1)
