"""Hesabın kullanım sınırı dolunca işler park edilmez, yenilenme saatini bekler (koşu 5: dört iş altı dakikada park oldu)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from orchestrator import sessions
from orchestrator.signals import find

from .test_multi_repo import drive, world  # noqa: F401
from .test_signals import RULES, T0, fail, row, tick
from .test_signals import world as signal_world

MSG = "You've hit your 5-hour limit · resets 4pm (UTC)"


@pytest.mark.parametrize("now, error, minutes", [
    ("15:27", MSG, 34),
    ("16:01", MSG, 1),                                                          # sınır az önce kalktı
    ("12:00", MSG, 60),                                                         # en çok bir saat, sonra yeniden denenir
    ("23:40", "You've hit your 5-hour limit · resets 12:10am (UTC)", 31),
    ("15:27", "You've hit your weekly limit · resets Dec 30, 4pm (UTC)", 60),
    ("15:27", "You've hit your weekly limit · resets soon", 60)])
def test_wait_ends_when_the_limit_resets(now, error, minutes):
    t = datetime.fromisoformat(f"2026-12-28T{now}:00+00:00").timestamp()
    assert sessions.usage_limited(error) and sessions.limit_ends(error, t, 3600) - t == minutes * 60


def test_other_errors_are_not_a_usage_limit():
    assert not any(sessions.usage_limited(e) for e in ("", "session timeout", "Reached max turns limit", "API Error: 529 overloaded"))


def test_job_waits_for_the_limit_without_counting_a_failure(world, monkeypatch):  # noqa: F811
    o, gh, wi, seen = world
    said, runs = [], []
    monkeypatch.setattr(o, "comment", lambda repo, n, body: said.append(body))
    monkeypatch.setattr(sessions, "run_session", lambda **k: runs.append(1) or sessions.SessionResult(k["role_name"], False, error=MSG))
    for _ in range(3):
        o._limit_until = 0          # her seferinde yeniden denenir, sınır hâlâ dolu
        assert o.session(wi, "coder", "görev", {}) is None
        assert o.session(wi, "coder", "görev", {}) is None       # beklerken session açılmaz
    assert len(runs) == 3 and wi.state != "parked" and not wi.data.get("session_failures")
    assert len(said) == 1 and "kendiliğinden" in said[0]
    assert [r["event"] for r in o.store.audit_rows(wi.id, 1000)].count("usage.limited") == 3
    o._limit_until = 0
    monkeypatch.setattr(sessions, "run_session", lambda **k: sessions.SessionResult(k["role_name"], True, {"type": "done"}))
    assert o.session(wi, "coder", "görev", {}) and "limit_told" not in wi.data


def test_usage_limit_is_neither_a_signal_nor_a_lost_diagnosis(tmp_path, monkeypatch):
    assert not find([row(1, "session.finished", ok=False, error=MSG, seconds=4)], [], RULES, T0, 30)
    o, wi, said, calls = signal_world(tmp_path, monkeypatch, None, ok=False, error=MSG)
    fail(o, wi)
    for _ in range(3):
        tick(o)
    assert len(calls) == 1 and len(said) == 1        # yalnızca uyarı; "nedeni bulunamadı" yazılmaz
    o._limit_until = 0
    tick(o)
    assert len(calls) == 2


def test_review_is_not_prepared_again_while_the_limit_is_waited(world, monkeypatch):  # noqa: F811
    """conduit-hub#456: sınır iki saat doluyken ekran görüntüleri her dakika yeniden indirildi."""
    o, gh, wi, seen = world
    drive(o, wi, {"verify"})
    asked, results = [], o.results
    monkeypatch.setattr(o, "results", lambda *a: asked.append(1) or results(*a))
    real = sessions.run_session
    monkeypatch.setattr(sessions, "run_session", lambda **k: sessions.SessionResult(k["role_name"], False, error=MSG))
    for _ in range(3):
        o.advance(o.store.get(wi.id))
    assert len(asked) == 1 and o.store.get(wi.id).state == "verify"
    o._limit_until = 0
    monkeypatch.setattr(sessions, "run_session", real)
    assert drive(o, wi, {"merged_test", "parked"}).state == "merged_test"
