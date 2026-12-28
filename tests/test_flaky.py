"""Aralıklı düşen test: tekrar koşusu, ağ izi ve agent'a giden metin (conduit-hub#203)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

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


SHARDED = """import os, pytest
@pytest.mark.parametrize("n", range(7))
def test_n(n):
    with open(os.environ["PREVIEW_URL"], "a") as f:
        f.write(f"{n}\\n")
    assert n != 3 or not os.path.exists("dus")
"""


@pytest.mark.parametrize("fail", [False, True])
def test_parallel_acceptance_splits_tests_over_separate_environments(project, monkeypatch, fail):
    fy, reports = project
    fy["acceptance"]["parallel"] = 3
    write = Path("acceptance/test_x.py").write_text
    write(SHARDED, encoding="utf-8")
    Path("acceptance/test_kirik.py").write_text("import olmayan_modul\n" if fail else "", encoding="utf-8")
    if fail:
        fy["acceptance"]["command"] += " --continue-on-collection-errors"
        Path("dus").touch()
    steps = []
    monkeypatch.setattr(ci_runner, "adapter", lambda fy, step, env, *a: steps.append((step, env)) or {"ok": True, "url": str(reports / f"{env}.txt")})
    s = ci_runner.run_ci(fy, "WI", "c", reports, "b", rerun=False)
    envs = ["preview-WI", "preview-WI-p2", "preview-WI-p3"]
    assert [e for st, e in steps if st == "build"] == envs[:1] and [e for st, e in steps if st == "destroy"] == envs
    ran = [(reports / f"{e}.txt").read_text().split() for e in envs]
    assert ran == [["0", "3", "6"], ["1", "4"], ["2", "5"]]   # her test bir kez, kendi environment'ında
    cases = [c.get("name") for c in ET.parse(reports / "acceptance.xml").getroot().iter("testcase")]
    assert len(cases) == len(set(cases)) == (8 if fail else 7) and s["ok"] is not fail
    assert (len(ci_runner.failed_tests(reports / "acceptance.xml")) == 2) is fail


def test_a_missing_part_leaves_no_half_report(tmp_path):
    (tmp_path / "p1.xml").write_text("<testsuites/>")
    ci_runner.merge_reports([tmp_path / "p1.xml", tmp_path / "p2.xml"], tmp_path / "all.xml")
    assert not (tmp_path / "all.xml").exists()


RERUN = """import os, pytest
class TestA:
    @pytest.mark.parametrize("yol", ["a::b/[c]", "d"])
    def test_n(self, yol):
        with open("kosan.txt", "a", encoding="utf-8") as f:
            f.write(yol + "\\n")
        assert yol == "d"
def test_ok():
    open("kosan.txt", "a").write("ok\\n")
"""


@pytest.mark.parametrize("limit,again", [(40, ["a::b/[c]"]), (0, ["a::b/[c]", "d", "ok"])])
def test_red_run_repeats_only_the_failed_tests(project, monkeypatch, limit, again):
    """conduit-hub#312: 9 test düştü, flaky ayrımı için 895 testin tamamı yeniden koştu (her kırmızı koşuda 4 dakika)."""
    fy, reports = project
    monkeypatch.setattr(ci_runner, "RERUN_MAX", limit)
    Path("acceptance/test_x.py").write_text(RERUN, encoding="utf-8")
    s = ci_runner.run_ci(fy, "WI", "c", reports, "b")
    assert Path("kosan.txt").read_text(encoding="utf-8").split() == ["a::b/[c]", "d", "ok", *again]
    assert not s["ok"] and s["acceptance"]["flaky"] == []


def test_machines_share_the_tests_and_their_reports_merge(project, monkeypatch, tmp_path):
    """Her makine kendi payını, içindeki environment'lara bölerek koşar; birleşen rapor bütün testleri bir kez içerir."""
    fy, reports = project
    fy["acceptance"]["parallel"] = 2
    Path("acceptance/test_x.py").write_text(SHARDED, encoding="utf-8")
    monkeypatch.setattr(ci_runner, "adapter", lambda fy, step, env, *a: {"ok": True, "url": str(tmp_path / "iz.txt")})
    parts = tmp_path / "parts"
    for k in (1, 2):
        s = ci_runner.run_ci(fy, "WI", "c", reports, "b", shard=(k, 2))
        (reports / "ci-summary.json").write_text(json.dumps(s), encoding="utf-8")
        shutil.copytree(reports, parts / f"factory-part-{k}")
        shutil.rmtree(reports)
        reports.mkdir()
    assert sorted((tmp_path / "iz.txt").read_text().split()) == [str(n) for n in range(7)]
    out = tmp_path / "out"
    s = ci_runner.merge_parts(parts, 2, "acceptance.xml", out)
    assert s["ok"] and s["preview"]["health"] and len(list(ET.parse(out / "acceptance.xml").getroot().iter("testcase"))) == 7
    missing = ci_runner.merge_parts(parts, 3, "acceptance.xml", tmp_path / "eksik")
    assert not missing["ok"] and not missing["preview"]["health"] and not (tmp_path / "eksik" / "acceptance.xml").exists()


def test_run_before_the_code_loads_only_the_files_of_the_work_item(project, monkeypatch):
    fy, reports = project
    Path("acceptance/test_x.py").write_text("def test_a(): pass\n", encoding="utf-8")
    Path("acceptance/test_y.py").write_text("def test_b(): pass\n", encoding="utf-8")
    monkeypatch.setattr(ci_runner, "own_files", lambda acc, wi: ["acceptance/test_y.py"])
    s = ci_runner.run_ci(fy, "WI", "c", reports, "b", own_only=True)
    assert s["ok"] and [c.get("name") for c in ET.parse(reports / "acceptance.xml").getroot().iter("testcase")] == ["test_b"]
