"""`depends_on`: agent önerir, insan spec onayıyla karar verir, orchestrator uygular (conduit-hub#264, kapaklar bitmeden anlamsızdı)."""
from __future__ import annotations

import pytest
import yaml

from checks import intent_lint
from checks.common.policy import Policy
from orchestrator import interactions
from orchestrator.sessions import SessionResult

from . import helpers as H
from .helpers import OPERATOR, write
from .test_multi_repo import CH, world  # noqa: F401
from .test_resume import FlowGH, events, start
from .test_side_by_side import jobs, refs

WHY = "Kapaklar gelmeden gizlenecek bir şey yok."


def dep(n: int, by: str = "agent") -> dict:
    return {"issue": n, "reason": WHY, "by": by}


def intent(tmp_path, *rows):
    return write(tmp_path / "ws", {"repo/openspec/changes/x/intent.yaml": yaml.safe_dump({"depends_on": list(rows)}, allow_unicode=True)})


def pair(tmp_path, monkeypatch, state="build", step="", **data):
    """Onayı verilmiş #1, süren #9'u bekler."""
    o = start(tmp_path, FlowGH(), depends_on={"9": {"reason": WHY, "by": "agent"}}, **data)
    said = []
    monkeypatch.setattr(o, "comment", lambda repo, n, body: said.append(body))
    wi = o.store.all()[0]
    other = o.store.create(wi.project, wi.repo, 9, "sha")
    other.data["change_id"] = "kapaklar"
    o.store.transition(other, state, step)
    return o, wi, other, said


def test_approved_job_starts_only_after_the_other_job_is_done(tmp_path, monkeypatch):
    o, wi, other, said = pair(tmp_path, monkeypatch)
    monkeypatch.setattr(o, "rules_changed", lambda *a: False)
    for _ in range(4):
        o.s_spec(wi, {})
    assert (wi.state, wi.step) == ("spec", "queued") and not o.gh.merged and wi.data["approved_by"] == OPERATOR["login"]
    assert len(said) == 1 and "#9 bitince başlayacak" in said[0] and WHY in said[0]
    assert o.holding(other) == 1                       # beklenen iş merge sırasında öne geçer
    assert [e["detail"]["by"] for e in events(o, "queue.depends")] == [{"9": "agent"}]
    o.store.transition(other, "deployed_test", "done")
    o.s_spec(wi, {})
    assert (wi.state, wi.step) == ("intent", "")       # spec, biten işe göre bir kez gözden geçirilir
    assert interactions.due(o, wi)[0][1] == WHY
    o.notes_fit(wi, interactions.due(o, wi))
    for _ in range(3):
        o.s_spec(wi, {})
    assert o.gh.merged is False and wi.step == "gate"  # değişmediyse yeni onay istemeden sürer


@pytest.mark.parametrize("state, label, text", [("cancelled", "needs:product", "Karar sizin"), ("parked", "needs:technical", "park edilmiş")])
def test_human_is_told_once_when_the_awaited_job_stops(tmp_path, monkeypatch, state, label, text):
    o, wi, other, said = pair(tmp_path, monkeypatch)
    o.s_spec(wi, {})
    o.store.transition(other, state)
    for _ in range(3):
        o.s_spec(wi, {})
    assert wi.step == "queued" and len(said) == 2 and text in said[1] and label in o.gh.labels


def test_human_can_drop_the_dependency_while_waiting(tmp_path, monkeypatch):
    o, wi, other, _ = pair(tmp_path, monkeypatch)
    o.s_spec(wi, {})
    o.gh.comments = [{"id": 5, "body": "/revise bağımlılığı kaldır", "user": OPERATOR, "created_at": "2026-12-26T10:00:00Z"}]
    o.s_spec(wi, {})
    assert (wi.state, wi.step) == ("intent", "") and "bağımlılığı kaldır" in wi.data["revise"]
    assert o.read_depends(wi, intent(tmp_path), "x") == "" and not o.unmet(wi) and not o.depends_text(wi)


def test_approver_sees_who_asked_for_the_dependency(tmp_path, monkeypatch):
    o, wi, other, _ = pair(tmp_path, monkeypatch)
    assert "Önce #9 bitmeli" in o.depends_text(wi) and "agent önerdi" in o.depends_text(wi)
    wi.data["depends_on"]["9"]["by"] = "human"
    assert "insan istedi" in o.depends_text(wi)


def test_loops_and_unknown_jobs_are_returned_to_the_agent(tmp_path, monkeypatch):
    o, wi, other, _ = pair(tmp_path, monkeypatch, state="spec", step="queued")
    third = o.store.create(wi.project, wi.repo, 10, "sha")
    wi.data["depends_on"] = {}
    third.data["depends_on"] = {"1": {"reason": WHY, "by": "agent"}}
    other.data["depends_on"] = {"10": {"reason": WHY, "by": "agent"}}
    for w in (wi, third, other):
        o.store.save(w)
    assert "ikisi de başlayamazdı" in o.read_depends(wi, intent(tmp_path, dep(9)), "x")      # 1 → 9 → 10 → 1
    assert "süren bir iş değil" in o.read_depends(wi, intent(tmp_path, dep(1)), "x")
    assert "süren bir iş değil" in o.read_depends(wi, intent(tmp_path, dep(77)), "x")
    assert wi.data["depends_on"] == {}
    o.store.transition(third, "cancelled")
    assert "iptal edilmiş" in o.read_depends(wi, intent(tmp_path, dep(10)), "x")
    wi.data["depends_on"] = {"10": {"reason": WHY, "by": "agent"}}                            # sonradan iptal edildi: karar insanın
    assert o.read_depends(wi, intent(tmp_path, dep(10)), "x") == ""


def test_waiting_job_does_not_hold_others_on_the_same_capability(world, monkeypatch):  # noqa: F811
    """Yoksa kilitlenirdi: 2, 3'ün bitmesini; 3 de aynı konuda önde duran 2'yi beklerdi."""
    o = world[0]
    (wait, awaited), _ = jobs(o, monkeypatch, (2, "spec", "queued", {"first_approved": "2026-01-01T00:00:00Z", "depends_on": {"3": {"reason": WHY, "by": "agent"}}}),
                              (3, "spec", "", {"first_approved": "2026-01-02T00:00:00Z"}))
    refs(o, monkeypatch, {}, {wait.id: ("c2", ["menu"]), awaited.id: ("c3", ["menu"])})
    assert not o.queued(awaited, "spec") and o.queued(wait, "spec")
    wait.data["amend"] = {}                             # başlamış iş de düzeltilen spec'inin bağımlılığını bekler


def test_amended_job_waits_unless_the_other_job_waits_for_it(world, monkeypatch):  # noqa: F811
    """conduit-hub#375: düzeltilen spec "#376 bitince başlar" diyordu, bağımlılık sessizce yok sayılıyordu."""
    o = world[0]
    (wi, other, mid), said = jobs(o, monkeypatch, (2, "spec", "", {"amend": {"from": "tests_red"}, "depends_on": {"3": {"reason": WHY, "by": "agent"}}}),
                                  (3, "build", "", {}), (4, "spec", "queued", {"waits_for": ["c2"]}))
    assert "Önce #3 bitmeli" in o.depends_text(wi) and o.queued(wi, "spec") and (wi.state, wi.step) == ("spec", "queued")
    assert "#3 bitince başlayacak" in said[-1][1] and o.holding(other) == 2
    other.data["waits_for"] = ["c4"]                    # 3 → 4 → 2: change'i main'de olan geçer, kilit olmaz
    o.store.transition(other, "spec", "queued")
    assert not o.unmet(wi) and "#3 beklenmeyecek" in o.depends_text(wi)
    other.data["waits_for"] = []
    o.store.save(other)
    assert o.unmet(wi)


@pytest.mark.parametrize("rows, ok", [(None, True), ([], True), ([dep(9)], True), ([dep(9, "human")], True), ([dep(9, "coder")], False), ([{"issue": 9}], False)])
def test_intent_schema_accepts_depends_on(tmp_path, rows, ok):
    text = H.INTENT + ("" if rows is None else yaml.safe_dump({"depends_on": rows}, allow_unicode=True))
    pr = H.spec_pr_tree(tmp_path / "pr")
    write(pr, {f"openspec/changes/{H.CHANGE}/intent.yaml": text})
    res = intent_lint.run(pr, H.base_tree(tmp_path / "base"), H.CHANGE, f"wi/{H.WI}/spec", Policy(), skip_openspec=True)
    assert ("intent-schema" not in {i.rule for i in res.failed}) is ok


def test_waiting_job_is_reviewed_once_when_its_turn_comes(tmp_path, monkeypatch):
    """conduit-hub#377 bitince bekleyen dört iş incelendi; üçü kendi beklediği iş bitince yeniden incelenecekti."""
    o, wi, other, _ = pair(tmp_path, monkeypatch, interactions={"8": "ekranı uymalı"})
    monkeypatch.setattr(o, "rules_changed", lambda *a: False)
    third = o.store.create(wi.project, wi.repo, 8, "sha")
    third.data["change_id"] = "bulunamadi"
    o.store.transition(third, "deployed_test", "done")
    o.s_spec(wi, {})                                   # onay okunur; ilgili iş bitmiş olsa da inceleme sırayı bekler
    for _ in range(3):
        o.s_spec(wi, {})
    assert (wi.state, wi.step) == ("spec", "queued") and [w.issue for w, _ in interactions.due(o, wi)] == [8]
    o.store.transition(other, "deployed_test", "done")
    o.s_spec(wi, {})
    assert (wi.state, wi.step) == ("intent", "") and sorted(w.issue for w, _ in interactions.due(o, wi)) == [8, 9]


@pytest.mark.parametrize("rules, step, head", [(False, "queued", True), (True, "lint", False)])
def test_approval_survives_when_only_main_moved(world, monkeypatch, rules, step, head):  # noqa: F811
    """conduit-hub#373: agent hiçbir şeyi değiştirmedi, yalnızca main alındı diye onay düşmüştü."""
    o, gh, wi, _ = world
    sha = "s" * 40
    wi.data.update(spec_head=sha, approved_sha=sha, spec_pr=99, change_id=CH, interactions={"50": "uymalı"})
    o.store.transition(wi, "intent", "")
    w = o.store.create(wi.project, wi.repo, 50, "sha")
    w.data["change_id"] = "baska"
    o.store.transition(w, "deployed_test", "done")
    pushed = []
    monkeypatch.setattr(o, "session", lambda wi, role, *a, **k: SessionResult(role, True, {"type": "done"}, changed=[]))
    monkeypatch.setattr("orchestrator.sessions.push", lambda *a, **k: pushed.append(1) or "n" * 40)
    for name, value in {"stale_spec": True, "rules_changed": rules, "queued": False, "read_depends": "", "free_numbers": None, "tidy_proposal": None, "dispatch_gate": None}.items():
        monkeypatch.setattr(o, name, lambda *a, v=value: v)
    o.s_intent(wi, {"title": "Sürüm", "body": ""})
    assert wi.step == step and (wi.data["spec_head"] == sha) is head and bool(pushed) is not head


def test_leaving_the_queue_tells_the_real_reason(world, monkeypatch):  # noqa: F811
    """conduit-hub#415: beklediği iki iş sürerken "beklenen iş bitti" yazıldı."""
    o = world[0]
    (wait, awaited), _ = jobs(o, monkeypatch, (2, "spec", "queued", {"waits_for": ["c3"]}), (3, "build", "", {}))
    assert "#3" in o.unqueued(wait) and "gerek kalmadı" in o.unqueued(wait)
    o.store.transition(awaited, "deployed_test", "done", "")
    assert o.unqueued(wait) == "beklenen iş bitti"
