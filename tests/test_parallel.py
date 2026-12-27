"""Paralel session'lar, ETag'li okuma ve kırmızı koşuda ikinci koşunun atlanması."""
from __future__ import annotations

import io
import threading
import time
import urllib.error

import pytest

from checks import ci_runner
from checks.common import github
from orchestrator import sessions

from .helpers import write
from .test_multi_repo import API, HUB, WEB, drive, world  # noqa: F401


def slow(monkeypatch, fail=lambda prompt, ws: False):
    """Her session 0,4 saniye sürer; aynı anda koşanların en çoğu sayılır."""
    real, lock, now = sessions.run_agent, threading.Lock(), {"n": 0, "max": 0, "threads": set()}

    def agent(ws, prompt, role, pol, home):
        with lock:
            now["n"] += 1
            now["max"] = max(now["max"], now["n"])
        time.sleep(0.4)
        with lock:
            now["n"] -= 1
        return {"is_error": True, "result": "koptu", "total_cost_usd": 0.1} if fail(prompt, ws) else real(ws, prompt, role, pol, home)
    monkeypatch.setattr(sessions, "run_agent", agent)
    return now


def test_three_repos_get_their_tests_at_the_same_time(world, monkeypatch):  # noqa: F811
    o, gh, wi, seen = world
    now = slow(monkeypatch)
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert now["max"] == 3
    runs = [b["run_key"] for b in [r["detail"] for r in o.store.audit_rows(wi.id, 1000) if r["event"] == "acceptance.dispatched"]]
    assert runs[0].startswith("red-") and not runs[1].startswith("red-")


def test_failed_session_does_not_drop_the_others(world, monkeypatch):  # noqa: F811
    o, gh, wi, seen = world
    lost = []

    def fail(prompt, ws):   # web coder'ının ilk session'ı kopar
        if prompt.startswith("# Rol: coder") and "reposu `conduit-web`" in prompt and not lost:
            lost.append(1)
            return True
        return False
    slow(monkeypatch, fail)
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert lost and [n for r, n, _ in seen if r == "coder"] == ["conduit-api", "conduit-web"]   # api yeniden koşmaz
    assert not wi.data.get("rounds", {}).get("build")
    assert all(o.pr_field(wi, r, "merge_sha") for r in (API, WEB, HUB))


def test_unchanged_answer_is_read_with_etag(monkeypatch):
    sent = []

    class Resp(io.BytesIO):
        headers = {"ETag": '"v1"'}
        def __enter__(self): return self
        def __exit__(self, *a): pass

    def urlopen(req, timeout=0):
        sent.append(req.get_header("If-none-match"))
        if sent[-1]:
            raise urllib.error.HTTPError(req.full_url, 304, "", {}, io.BytesIO())
        return Resp(b'{"a": [1]}')
    monkeypatch.setattr(github.urllib.request, "urlopen", urlopen)
    gh = github.GitHub("t")
    first = gh.get("x")
    first["a"].append(2)                       # çağıranın değişikliği saklanan cevabı bozmaz
    assert gh.get("x") == {"a": [1]} and sent == [None, '"v1"'] and gh.calls == {"sent": 2, "unchanged": 1}
    gh.get("x", params={"page": 2})
    assert sent[-1] is None


def test_cut_download_is_repeated_but_a_write_is_not(monkeypatch):
    """conduit-hub#281: rapor indirmesi yarıda kesildi (IncompleteRead); iş o turu hatayla geçti."""
    calls = []

    class Cut(io.BytesIO):
        headers = {}
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, *a):
            if len(calls) < 2 or calls[-1] == "POST":
                raise github.http.client.IncompleteRead(b"x", 5)
            return b"{}"
    monkeypatch.setattr(github.urllib.request, "urlopen", lambda req, timeout=0: calls.append(req.get_method()) or Cut())
    monkeypatch.setattr(github.time, "sleep", lambda s: None)
    gh = github.GitHub("t")
    assert gh.get("x", raw=True) == b"{}" and calls == ["GET", "GET"]
    with pytest.raises(github.http.client.IncompleteRead):
        gh.post("x")
    assert calls == ["GET", "GET", "POST"]


@pytest.mark.parametrize("rerun,runs", [(True, 2), (False, 1)])
def test_red_run_is_not_repeated(tmp_path, monkeypatch, rerun, runs):
    fy = {"services": {}, "spec_home": "h", "deploy": {"adapter": "a.py"}, "acceptance": {"command": "pytest", "report": str(tmp_path / "acceptance.xml")}}
    write(tmp_path, {"acceptance.xml": '<testsuite><testcase classname="a" name="b"><failure/></testcase></testsuite>'})
    calls = []
    monkeypatch.setattr(ci_runner, "sh", lambda *a, **k: calls.append(a) or 1)
    monkeypatch.setattr(ci_runner, "adapter", lambda *a, **k: {"ok": True, "url": "u"})
    s = ci_runner.run_ci(fy, "", "c", tmp_path, "b", rerun)
    assert len(calls) == runs and not s["ok"] and s["acceptance"]["flaky"] == []
