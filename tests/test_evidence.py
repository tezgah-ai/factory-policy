"""Biten işin kanıtı: pytest eklentisi, görüntülerin `evidence` branch'i ve issue yorumu."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from orchestrator import evidence
from tests.test_multi_repo import git
from tests.test_orchestrator import REPO, FakeGH, orch

PLUGIN = Path(__file__).parent.parent / "checks" / "evidence"
CONFTEST = '''
import pytest
class Page:
    url = "http://x/"
    def is_closed(self): return False
    def screenshot(self, path=None, **k): return open(path, "wb").write(b"jpg") if path else b"kapanan"
class Context:
    def __init__(self, owner): self.owner, self.pages = owner, [Page()]
    def close(self): self.owner.contexts.remove(self)
class Browser:
    def __init__(self): self.contexts = [Context(self)]
    def new_context(self, **k): self.contexts.append(Context(self)); return self.contexts[-1]
class Api:
    def call(self, method, path, body=None, token=None): return 200, {"user": {"token": "gizli", "name": "ada"}}
    def post(self, path, body=None): return self.call("POST", path, body)
@pytest.fixture
def browser(): return Browser()
@pytest.fixture
def page(browser): return browser.contexts[0].pages[0]
@pytest.fixture(scope="session")
def api(): return Api()
'''
TESTS = '''
def test_ui(page, record_property):
    record_property("wi", "AC-x-001")
def test_api(api, record_property):
    record_property("wi", "AC-x-002")
    assert api.post("/api/users?token=abc", {"password": "p", "name": "ada"})[0] == 200
def test_red(page, record_property):
    record_property("wi", "AC-x-003")
    assert False
def test_second_device(page, browser, record_property):
    record_property("wi", "AC-x-004")
    other = browser.new_context(viewport={})
    other.close()
    assert len(browser.contexts) == 1
def test_other(page, record_property):
    record_property("wi", "AC-x-009")
'''


def test_plugin_records_only_the_jobs_scenarios_and_masks_secrets(tmp_path):
    (tmp_path / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (tmp_path / "test_x.py").write_text(TESTS, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(PLUGIN), "PYTEST_ADDOPTS": "-p factory_evidence", "FACTORY_EVIDENCE_DIR": str(tmp_path / "e"), "FACTORY_EVIDENCE_IDS": "AC-x-001 AC-x-002 AC-x-003 AC-x-004"}
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)], env=env, cwd=tmp_path, capture_output=True, text=True)
    assert "1 failed, 4 passed" in p.stdout, p.stdout + p.stderr
    rows = {r["scenarios"][0]: r for r in (json.loads(f.read_text(encoding="utf-8")) for f in (tmp_path / "e").glob("*.json"))}
    assert set(rows) == {"AC-x-001", "AC-x-002", "AC-x-003", "AC-x-004"}
    first, last = rows["AC-x-004"]["images"]      # testin kapattığı pencere de kanıttadır (conduit-hub#248)
    assert (tmp_path / "e" / first).read_bytes() == b"kapanan" and (tmp_path / "e" / last).read_bytes() == b"jpg"
    assert len(rows["AC-x-001"]["images"]) == 1 and rows["AC-x-003"]["outcome"] == "failed"
    call = rows["AC-x-002"]["calls"][0]
    assert call["status"] == 200 and call["body"] == {"password": "***", "name": "ada"} and call["path"] == "/api/users?token=***"
    assert call["answer"]["user"]["token"] == "***"


@pytest.fixture
def world(tmp_path, monkeypatch):
    remotes = tmp_path / "remotes"
    for k, v in {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{remotes.as_uri()}/.insteadOf", "GIT_CONFIG_VALUE_0": "https://github.com/"}.items():
        monkeypatch.setenv(k, v)
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("x\n")
    for a in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "ilk"]):
        git(*a, cwd=src)
    git("clone", "-q", "--bare", str(src), str(remotes / f"{REPO}.git"))
    o = orch(tmp_path / "home", FakeGH())
    o.evidence = evidence.Evidence(o, FakeGH())
    said = []
    monkeypatch.setattr(o, "comment", lambda repo, n, body: said.append((n, body)))

    def reports(repo, run, dest, name="factory-reports"):
        (dest / "evidence").mkdir(parents=True)
        if run == 2:   # son koşu arşivindir, kanıt taşımaz
            return True
        (dest / "evidence" / "a-1.jpg").write_bytes(b"jpg")
        for n, row in enumerate([{"test": "t1", "file": "f", "scenarios": ["AC-x-001"], "outcome": "passed", "images": ["a-1.jpg"], "calls": []},
                                 {"test": "t2", "file": "f", "scenarios": ["AC-x-002"], "outcome": "passed", "images": [], "calls": [{"method": "GET", "path": "/a", "body": None, "status": 200, "answer": {"n": 1}}]},
                                 {"test": "t9", "file": "f", "scenarios": ["AC-x-009"], "outcome": "passed", "images": [], "calls": []}]):
            (dest / "evidence" / f"{n}.json").write_text(json.dumps(row), encoding="utf-8")
        return True
    o.reports = reports
    return o, remotes / f"{REPO}.git", said


def job(o, issue):
    wi = o.store.create("factory-drill-fixture", REPO, issue, "sha")
    wi.data.update(evidence="pending", own_scenarios={"AC-x-001": "Ekran", "AC-x-002": "API", "AC-x-003": "Eksik"})
    o.store.transition(wi, "deployed_test", "done")
    for run in (1, 2):
        o.store.audit(wi.id, "orchestrator", "ci.result", {"repo": REPO, "run": run})
    return wi


def test_images_go_to_their_own_branch_and_issue_shows_them(world):
    o, remote, said = world
    wi = job(o, 7)
    assert o.evidence.publish() == 1 and o.evidence.publish() == 0
    data = o.store.get(wi.id).data["evidence"]
    assert (data["images"], data["covered"], data["scenarios"]) == (1, 2, 3)
    assert git("ls-tree", "-r", "--name-only", "evidence", cwd=remote).split() == ["0007/a-1.jpg", "README.md"]   # ürün kodu yok
    n, body = said[0]
    assert n == 7 and f"{REPO}/{data['commit']}/0007/a-1.jpg" in body and "GET /a" in body and "`AC-x-003`" in body and "AC-x-009" not in body
    job(o, 8)
    o.evidence.publish()
    assert {"0007/a-1.jpg", "0008/a-1.jpg"} <= set(git("ls-tree", "-r", "--name-only", "evidence", cwd=remote).split())


def test_error_is_retried_and_does_not_stop_the_factory(world):
    o, remote, said = world
    wi = job(o, 7)
    o.reports = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ağ"))
    assert o.evidence.publish() == 0 and not o.evidence.pending()       # bir süre sonra yeniden denenir
    assert o.store.get(wi.id).data["evidence"] == "pending" and not said


def shot(d: Path, name: str, ids: list[str], data: bytes, outcome: str = "passed") -> None:
    (d / "evidence").mkdir(exist_ok=True)
    (d / "evidence" / f"{name}.jpg").write_bytes(data)
    (d / "evidence" / f"{name}.json").write_text(json.dumps({"scenarios": ids, "outcome": outcome, "images": [f"{name}.jpg"], "calls": []}), encoding="utf-8")


def test_reviewer_sees_only_the_jobs_own_distinct_screens(tmp_path):
    for name, ids, data, outcome in (("a", ["AC-x-001"], b"1", "passed"), ("b", ["AC-x-002"], b"1", "passed"), ("c", ["AC-x-003"], b"3", "passed"), ("d", ["AC-y-001"], b"4", "passed"), ("e", ["AC-x-004"], b"5", "failed")):
        shot(tmp_path, name, ids, data, outcome)
    own = {f"AC-x-00{n}": f"Senaryo {n}" for n in range(1, 5)}
    got = evidence.screens(tmp_path, own, 10)
    assert {k: v for k, v in got.items() if k.endswith(".jpg")} == {"screens/1.jpg": b"1", "screens/2.jpg": b"3"}
    assert "Senaryo 3" in got["screens.md"] and "AC-y-001" not in got["screens.md"]
    assert len([k for k in evidence.screens(tmp_path, own, 1) if k.endswith(".jpg")]) == 1
    assert evidence.screens(tmp_path, own, 0) == {} and evidence.screens(tmp_path / "yok", own, 5) == {}
