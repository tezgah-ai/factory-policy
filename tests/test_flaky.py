"""Aralıklı düşen test: tekrar koşusu, ağ izi ve agent'a giden metin (conduit-hub#203)."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from checks import ci_runner
from orchestrator.machine import FLAKY_HEAD, flaky_text

CONFTEST = '''
import pytest
class Request:
    method, url, failure = "POST", "http://127.0.0.1:8210/api/notifications/read?token=gizli", None
    def __init__(self, kind="fetch"): self.resource_type = kind
class Response:
    request, status = Request(), 200
class Context:
    def __init__(self): self.on_ = {}
    def on(self, event, f): self.on_[event] = f
    def fire(self, event, x): self.on_.get(event, lambda x: None)(x)
class Page:
    url = "about:blank"
    def __init__(self): self.context = Context()
    def is_closed(self): return True
@pytest.fixture
def page(): return Page()
'''
TESTS = '''
from pathlib import Path
from conftest import Request, Response
def turn():
    f = Path(__file__).with_name("n.txt")
    n = int(f.read_text()) + 1 if f.exists() else 1
    f.write_text(str(n))
    return n
def test_sometimes(page):
    page.context.fire("request", Request()); page.context.fire("request", Request("image")); page.context.fire("response", Response())
    assert turn() % 2 == 0
def test_always(page):
    page.context.fire("request", Request())
'''


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "acceptance").mkdir()
    (tmp_path / "acceptance" / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (tmp_path / "acceptance" / "test_x.py").write_text(TESTS, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.setattr(ci_runner, "adapter", lambda *a, **k: {"ok": True, "url": "http://x"})
    monkeypatch.setattr(ci_runner, "evidence_env", lambda acc, wi, r: {"PYTHONPATH": str((ci_runner.Path(ci_runner.__file__).parent / "evidence").resolve()),
                        "FACTORY_EVIDENCE_DIR": str(r / "evidence"), "FACTORY_EVIDENCE_IDS": "", "PYTEST_ADDOPTS": "-p factory_evidence"})
    fy = {"services": {}, "spec_home": "h", "deploy": {"adapter": "a.py"},
          "acceptance": {"tool": "pytest", "command": "python -m pytest acceptance -q -p no:cacheprovider -o junit_family=xunit1 --junitxml=reports/acceptance.xml", "report": "reports/acceptance.xml"}}
    return fy, reports


def test_flaky_test_is_repeated_and_both_outcomes_are_traced(project):
    fy, reports = project
    s = ci_runner.run_ci(fy, "WI", "c", reports, "b")
    name = "acceptance.test_x::test_sometimes"
    assert not s["ok"] and s["acceptance"]["flaky"] == [name]
    row, = s["acceptance"]["flaky_detail"]
    assert (row["test"], row["runs"], row["failed"]) == (name, 7, 4)
    for key in ("failing", "passing"):
        first, second = row[key]["trace"]
        assert "-> POST /api/notifications/read?token=***" in first and "<- POST" in second and second.endswith("200")
    assert (project[1] / "acceptance.xml").read_text(encoding="utf-8") == (project[1] / "acceptance.first.xml").read_text(encoding="utf-8")   # tests-red ilk koşuyu okur
    text = flaky_text(s["acceptance"]["flaky_detail"])
    assert FLAKY_HEAD in text and "7 denemenin 4 tanesinde" in text and "Düşen deneme" in text and "Geçen deneme" in text and "gizli" not in text


def test_failed_repeat_does_not_change_the_result(project, monkeypatch):
    fy, reports = project
    monkeypatch.setattr(ci_runner, "flaky_detail", lambda *a: 1 / 0)
    s = ci_runner.run_ci(fy, "WI", "c", reports, "b")
    assert s["acceptance"]["flaky"] and s["acceptance"]["flaky_detail"] == [] and not s["ok"]
    assert flaky_text([]) == ""


def test_green_run_writes_no_trace(project):
    fy, reports = project
    fy["acceptance"]["command"] += " -k test_always"
    s = ci_runner.run_ci(fy, "WI", "c", reports, "b")
    assert s["ok"] and not (reports / "trace").exists()
