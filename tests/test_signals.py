"""Uyarılar ve teşhis: fabrika aksamayı kendisi fark eder, yalnızca haber verir ve nedenini bir agent'a araştırtır."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from checks.common.policy import Policy
from orchestrator import container, sessions
from orchestrator.signals import ROLE, SLOT, digest, find

from .test_orchestrator import FakeGH, orch

T0 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
RULES = Policy().limits["signals"]["rules"]
WID = "WI-1"


def row(seq: int, event: str, minute: float = 0, actor: str = "coder", **detail) -> dict:
    return {"seq": seq, "ts": (T0 + timedelta(minutes=minute)).isoformat(), "work_item": WID, "actor": actor, "event": event, "detail": detail}


def rules(rows, waiting=(), cfg=RULES, now=T0, queued=()):
    return [(s["rule"], s["text"]) for s in find(rows, list(waiting), cfg, now, 30, list(queued))]


@pytest.mark.parametrize("detail, rule", [
    ({"ok": False, "error": "session timeout", "seconds": 1800}, "session_timeout"),
    ({"ok": True, "seconds": 1725}, "session_near_limit"),
    ({"ok": False, "error": "API Error: ECONNRESET", "seconds": 450}, "session_failed"),
    ({"ok": True, "seconds": 1500}, None),
    ({"ok": True, "seconds": 600}, None)])
def test_session_signals(detail, rule):
    got = rules([row(1, "session.finished", session=f"{WID}-coder-conduit-api-1798452905", **detail)])
    assert [r for r, _ in got] == ([rule] if rule else [])
    assert not rule or "`coder` (conduit-api)" in got[0][1]


def test_same_error_three_times_in_ten_minutes_is_one_signal():
    err = lambda n, m: row(n, "error", m, error=f"GitHubError 422: commit {n}abcdef0 bulunamadı")   # noqa: E731
    assert not rules([err(1, 0), err(2, 1)])
    assert not rules([err(1, 0), err(2, 6), err(3, 12)])          # 10 dakikaya yayılmış değil
    assert [r for r, _ in rules([err(n, n / 6) for n in range(1, 9)])] == ["error_repeated"]


def test_unchanged_code_is_a_signal_only_if_this_commit_is_red():
    assert not rules([row(1, "code.unchanged", red=[])]) and not rules([row(1, "code.unchanged")])
    assert "conduit-web" in rules([row(1, "code.unchanged", red=["conduit-web"])])[0][1]


def test_waiting_approval_and_switched_off_rule():
    w = [(SimpleNamespace(id=WID), {"seq": 4, "ts": T0.isoformat()})]
    assert not rules([], w, now=T0 + timedelta(minutes=59))
    assert rules([], w, now=T0 + timedelta(minutes=61))[0][0] == "approval_waiting"
    off = RULES | {"approval_waiting": {"mode": "off", "minutes": 60}}
    assert not rules([], w, cfg=off, now=T0 + timedelta(minutes=61))


def world(tmp_path, monkeypatch, answer=None, **res):
    gh = FakeGH()
    o = orch(tmp_path, gh)
    said, calls = [], []
    monkeypatch.setattr(o, "comment", lambda repo, n, body: said.append((n, body)))
    monkeypatch.setattr(o, "kill_switch", lambda: False)
    monkeypatch.setattr(o.signals, "job", lambda wi, sig: {"wi": wi.id, "sig": sig})
    monkeypatch.setattr(sessions, "run_session", lambda **k: calls.append(k) or sessions.SessionResult(ROLE, **({"ok": True, "request": answer or {}, "cost_usd": 0.4} | res)))
    wi = o.store.create("factory-drill-fixture", "tezgah-ai/factory-drill-fixture", 7, "sha")
    return o, wi, said, calls


def tick(o):
    with o.turn:
        o.signals.tick()
    o.join()


def fail(o, wi, n: int = 1):
    o.store.audit(wi.id, "coder", "session.finished", {"ok": False, "error": "session timeout", "seconds": 1800, "session": f"{wi.id}-coder-179845290{n}"})


DONE = {"type": "done", "cause": "Bütün testler tek komutun sınırına sığmıyor. @sahinaksoy", "evidence": ["10:16 testler <b>bitmedi</b>"], "where": "factory", "fix": "Yalnızca ilgili testler koşulsun.", "confidence": "high"}


def test_signal_and_cause_are_written_once_and_job_is_untouched(tmp_path, monkeypatch):
    o, wi, said, calls = world(tmp_path, monkeypatch, DONE)
    fail(o, wi)
    before = vars(o.store.get(wi.id))
    for _ in range(3):
        tick(o)
    assert len(calls) == 1 and [n for n, _ in said] == [7, 7]
    assert "session_timeout" in said[0][1] and "iş durdurulmadı" in said[0][1] and "araştırılıyor" in said[0][1]
    assert "tek komutun sınırına" in said[1][1] and "**Öneri:** Yalnızca" in said[1][1]
    assert "@sahin" not in said[1][1] and "<b>" not in said[1][1]          # bildirim gitmez, HTML sayılmaz
    after = vars(o.store.get(wi.id))
    assert before == after                                                 # state, bütçe ve sıra değişmez
    assert o.store.project_cost("factory-drill-fixture") == pytest.approx(0.4)   # ama proje toplamında görünür
    assert SLOT not in o._running and not o.turn.locked()


@pytest.mark.parametrize("answer, res", [
    ({"type": "blocked", "reason": "kayıt yok"}, {}), ({"type": "done", "cause": "x", "where": "bilmem"}, {}),
    (DONE | {"cause": "holdout senaryosu düşmüş"}, {}), ({}, {"ok": False, "error": "session timeout"})])
def test_unusable_answer_says_the_cause_was_not_found(tmp_path, monkeypatch, answer, res):
    o, wi, said, _ = world(tmp_path, monkeypatch, answer, **res)
    fail(o, wi)
    tick(o)
    assert "nedeni bulunamadı" in said[1][1] and "holdout" not in said[1][1]
    assert not o.store.last_event("diagnosis.finished")["detail"]["ok"]


def test_limits_stop_the_agent_not_the_signal(tmp_path, monkeypatch):
    o, wi, said, calls = world(tmp_path, monkeypatch, DONE)
    for n in range(1, 6):
        fail(o, wi, n)
        tick(o)
    assert len(calls) == o.policy.limits["signals"]["diagnosis"]["per_work_item"] == 3
    assert sum("Fabrika uyarısı" in b for _, b in said) == 5 and "araştırılıyor" not in said[-1][1]


@pytest.mark.parametrize("stop", ["kill", "drain"])
def test_no_diagnosis_while_stopped_but_it_is_not_lost(tmp_path, monkeypatch, stop):
    o, wi, said, calls = world(tmp_path, monkeypatch, DONE)
    fail(o, wi)
    on = [True]
    monkeypatch.setattr(o, "kill_switch", lambda: stop == "kill" and on[0])
    o.draining = stop == "drain"
    tick(o)
    assert not calls and len(said) == 1
    on[0] = o.draining = False
    tick(o)
    assert len(calls) == 1 and len(said) == 2


def test_failed_comment_is_retried_and_holds_nothing(tmp_path, monkeypatch):
    o, wi, said, _ = world(tmp_path, monkeypatch, DONE)
    fail(o, wi)
    ok = o.comment
    monkeypatch.setattr(o, "comment", lambda *a: (_ for _ in ()).throw(OSError("ağ yok")))
    tick(o)
    tick(o)
    assert not said and not o.store.last_event("signal.raised")
    monkeypatch.setattr(o, "comment", ok)
    tick(o)
    assert len(said) == 2


def test_infra_failure_is_tried_twice(tmp_path, monkeypatch):
    o, wi, said, calls = world(tmp_path, monkeypatch, None, ok=False, infra=True, error="docker")
    fail(o, wi)
    for _ in range(4):
        tick(o)
    assert len(calls) == 2 and len(said) == 1


def transcript(d, *items):
    f = d / "state" / "projects" / "x.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("\n".join(json.dumps({"type": t, "timestamp": f"2026-12-28T10:{m:02d}:00.000Z", "message": {"content": [c]}}) for m, t, c in items), encoding="utf-8")


def test_digest_shows_how_long_each_command_took(tmp_path):
    transcript(tmp_path, (0, "assistant", {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "factory-test"}}),
               (4, "user", {"type": "tool_result", "tool_use_id": "a", "content": "240 saniyede bitmedi"}),
               (5, "assistant", {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "factory-test a.py"}}))
    d = digest(tmp_path, 10_000)
    assert "→ 240 sn: …240 saniyede bitmedi" in d and "cevap gelmeden session bitti" in d


def test_agent_gets_the_record_without_holdout(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    wi = o.store.create("factory-drill-fixture", "tezgah-ai/factory-drill-fixture", 7, "sha")
    fail(o, wi)
    o.store.audit(wi.id, "orchestrator", "holdout.result", {"failed": ["gizli senaryo"]})
    for role in ("coder-1798452901", "holdout-writer-1798452902", "test-writer-1798452903"):
        transcript(o.home / "sessions" / f"{wi.id}-{role}.state", (0, "assistant", {"type": "text", "text": role}))
    for _ in range(2):
        o.store.audit(wi.id, "coder", "session.started", {})
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    got = o.signals.inputs(wi, {"ts": now, "detail": {"rule": "session_timeout", "session": f"{wi.id}-coder-1798452901"}})
    assert json.loads(got["signal.json"])["machine"]["most_sessions_at_once"] == 2
    assert "gizli senaryo" not in json.dumps(got, ensure_ascii=False) and "session timeout" in got["events.jsonl"]
    assert {k for k in got if k.startswith("sessions/")} == {f"sessions/{wi.id}-coder-1798452901.txt", f"sessions/{wi.id}-test-writer-1798452903.txt"}
    assert "factory/orchestrator/machine.py" in got and "factory/defaults/limits.yaml" in got


def test_diagnostician_cannot_write_anywhere():
    p = Policy()
    r = p.role(ROLE)
    assert not p.validate_agents() and r["path_class"] is None and not {"push", "verdict"} & set(r["gateway"])


def test_transcript_is_kept_when_the_session_times_out(tmp_path, monkeypatch):
    import subprocess
    kept = []
    monkeypatch.setattr(container, "auth_env", lambda: {"CLAUDE_CODE_OAUTH_TOKEN": "x"})
    for name in ("image", "ensure_egress", "copy_in", "docker"):
        monkeypatch.setattr(container, name, lambda *a, **k: "tag")
    monkeypatch.setattr(container, "copy_out", lambda name, src, dest: kept.append(src))
    monkeypatch.setattr(container.shutil, "which", lambda x: "docker")

    def run(cmd, **k):
        if "start" in cmd:
            raise subprocess.TimeoutExpired(cmd, 1)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(container.subprocess, "run", run)
    ws = tmp_path / "ws"
    ws.mkdir()
    assert container.run(ws, "p", [], Policy(), tests=False)[0] is None and kept == ["/state"]


def test_parked_job_is_a_signal_unless_its_cause_already_was():
    """conduit-hub#416: bitmiş iş yanlış alarmla durdu ve hiçbir uyarı bunu söylemedi."""
    park = row(9, "transition", 5, actor="orchestrator", to="parked/", reason="gate-policy başarısız")
    assert rules([park]) == [("parked", "İş park edildi: gate-policy başarısız")]
    failed = row(1, "session.finished", 0, ok=False, error="ECONNRESET", session=f"{WID}-coder-1")
    assert [r for r, _ in rules([failed, park])] == ["session_failed"]
    assert not rules([row(9, "transition", 5, to="verify/gate", reason="x")])


def test_long_queue_is_a_signal_but_an_approved_dependency_is_not(tmp_path, monkeypatch):
    o, wi, said, calls = world(tmp_path, monkeypatch, DONE)
    for reason, n in (("önce bitmesi gereken iş: #5", 0), ("aynı capability'de süren iş: x", 1)):
        o.store.transition(wi, "spec", "queued", reason)
        o.store.db.execute("UPDATE audit SET ts = ? WHERE seq = (SELECT MAX(seq) FROM audit)", ((datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat(timespec="seconds"),))
        for _ in range(2):
            tick(o)
        assert len(said) == n
    assert "queue_waiting" in said[0][1] and "31 dakikadır" in said[0][1] and not calls


def test_one_cause_is_written_once_per_job_and_studied_once(tmp_path, monkeypatch):
    """Koşu 5: aynı neden dört işte yedi uyarı ve yedi teşhis çıkardı."""
    o, wi, said, calls = world(tmp_path, monkeypatch, DONE)
    other = o.store.create("factory-drill-fixture", "tezgah-ai/factory-drill-fixture", 8, "sha")
    for w in (wi, other):
        for role in ("coder", "verifier"):
            o.store.audit(w.id, role, "session.finished", {"ok": False, "error": "API Error 529 overloaded", "seconds": 5, "session": f"{w.id}-{role}-1"})
    for _ in range(3):
        tick(o)
    assert [n for n, b in said if "Fabrika uyarısı" in b] == [7, 8] and len(calls) == 1
    assert "#7" in next(b for n, b in said if n == 8)


def test_silenced_park_does_not_come_back_when_its_cause_leaves_the_window(tmp_path, monkeypatch):
    """conduit-hub#444: iş bittikten 20 dakika sonra, 51 dakika önceki park yeniden uyarı oldu."""
    o, wi, said, calls = world(tmp_path, monkeypatch, DONE)
    ago = lambda m: (datetime.now(timezone.utc) - timedelta(minutes=m)).isoformat(timespec="seconds")   # noqa: E731
    for minutes in (64, 55):   # ilki pencerenin (60 dk) dışında, ikincisi içinde
        o.store.audit(wi.id, "orchestrator", "transition", {"from": "tests_red/", "to": "parked/", "reason": f"neden {minutes}"})
        o.store.db.execute("UPDATE audit SET ts = ? WHERE seq = (SELECT MAX(seq) FROM audit)", (ago(minutes),))
    tick(o)
    assert not said and not calls


def test_gap_in_decision_chain_is_a_signal():
    assert rules([row(3, "chain.checked", ok=False, gaps=["x#1: valid red kaydı yok"])]) == [("chain_gap", "Karar zinciri eksik: x#1: valid red kaydı yok")]
    assert not rules([row(3, "chain.checked", ok=True, gaps=[])])


def test_report_shows_if_diagnoses_were_right(tmp_path, monkeypatch):
    from orchestrator import report
    o, wi, _, _ = world(tmp_path, monkeypatch)
    assert report.watch(o.store) == ""
    seqs = []
    for ok in (True, True, False):
        o.store.audit(wi.id, ROLE, "diagnosis.finished", {"ok": ok, "cause": "n", "where": "factory", "cost_usd": 0.25, "seconds": 30})
        seqs.append(o.store.head()[0])
    o.store.audit(wi.id, "human:x", "diagnosis.rated", {"diagnosis": seqs[0], "verdict": "dogru", "used": True})
    text = report.watch(o.store)
    assert "Teşhis: 3; nedeni bulan: 2; maliyet: 0.75" in text and "dogru 1); önerisi düzeltmeye götüren: 1" in text and f"rate {seqs[1]} " in text and f"rate {seqs[2]} " not in text
