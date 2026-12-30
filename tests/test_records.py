"""Biten işlerin private kayıt reposuna aktarımı."""
from __future__ import annotations

import json
import sqlite3

import pytest

from checks.common.github import GitHubError
from orchestrator import records
from tests.test_multi_repo import git
from tests.test_orchestrator import REPO, FakeGH, orch

REC = "tezgah-ai/factory-records"


class RecGH:
    token = "x"

    def __init__(self, private=True):
        self.private = private

    def get(self, path, **kw):
        assert path == f"repos/{REC}"
        return {"private": self.private}


@pytest.fixture
def world(tmp_path, monkeypatch):
    remotes = tmp_path / "remotes"
    for k, v in {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{remotes.as_uri()}/.insteadOf", "GIT_CONFIG_VALUE_0": "https://github.com/"}.items():
        monkeypatch.setenv(k, v)
    src = tmp_path / "src"
    src.mkdir()
    (src / "README.md").write_text("x\n")
    for a in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "ilk"]):
        git(*a, cwd=src)
    git("clone", "-q", "--bare", str(src), str(remotes / f"{REC}.git"))
    o = orch(tmp_path / "home", FakeGH())
    o.records = records.Records(o, RecGH())
    o.calls = []

    def reports(repo, run, dest, name="factory-reports"):
        o.calls.append((repo, run, name))
        if run == 404:
            raise GitHubError(404, "GET", "x", "yok")
        if run == 502:
            raise GitHubError(502, "GET", "x", "bad gateway")
        if run == 14:
            return False   # süresi dolmuş artifact
        dest.mkdir(parents=True)
        (dest / "r.xml").write_text(f"{repo} {run}")
        return True
    o.reports = reports
    return o, remotes / f"{REC}.git"


def job(o, issue, *run_ids, state="deployed_test", step="done"):
    wi = o.store.create("factory-drill-fixture", REPO, issue, "sha")
    wi.data["change_id"] = "add-x"
    for r in run_ids:
        o.store.audit(wi.id, "orchestrator", "ci.result", {"repo": REPO, "run": r})
    o.store.transition(wi, state, step)
    return wi


def files(remote):
    return git("ls-tree", "-r", "--name-only", "main", cwd=remote).splitlines()


def test_finished_job_is_published_once(world, tmp_path):
    o, remote = world
    wi = job(o, 7, 11, 14, 404)
    o.store.audit(wi.id, "orchestrator", "holdout.result", {"run": f"https://github.com/{REPO}-holdout/actions/runs/12"})
    wi.data.update(holdout={"repo": f"{REPO}-holdout"}, deploy_run=f"https://github.com/{REPO}/actions/runs/13")
    o.store.save(wi)
    job(o, 8, state="build", step="ci")   # süren iş aktarılmaz
    assert o.records.publish() == 1 and o.records.publish() == 0
    d = "jobs/factory-drill-fixture/0007-add-x"
    got = files(remote)
    assert {f"{d}/audit.jsonl", f"{d}/work-item.json", f"{d}/trace.md", f"{d}/trace.json", "chain/heads.jsonl", "db/factory.db", "README.md", f"{d}/reports/01-factory-drill-fixture-ci-11/r.xml",
            f"{d}/reports/04-factory-drill-fixture-holdout-holdout-12/r.xml", f"{d}/reports/05-factory-drill-fixture-deploy-13/r.xml"} == set(got)
    info = json.loads(git("show", f"main:{d}/work-item.json", cwd=remote))
    assert info["missing_reports"] == ["02-factory-drill-fixture-ci-14", "03-factory-drill-fixture-ci-404"]
    assert (f"{REPO}-holdout", 12, "holdout-reports") in o.calls and (REPO, 13, "factory-deploy") in o.calls
    ev = [r for r in o.store.audit_rows() if r["event"] == "records.published"]
    assert len(ev) == 1 and ev[0]["detail"]["reports"] == 3
    git("clone", "-q", str(remote), str(tmp_path / "kopya"))
    db = sqlite3.connect(tmp_path / "kopya" / "db" / "factory.db")
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and db.execute("SELECT COUNT(*) FROM work_items").fetchone()[0] == 2
    db.close()


def test_public_repo_gets_nothing(world):
    o, remote = world
    job(o, 7, 11)
    o.records._gh.private = False
    assert o.records.publish() == 0 and files(remote) == ["README.md"] and o.calls == []


def test_failure_is_logged_once_and_retried(world, monkeypatch):
    o, remote = world
    job(o, 7, 502)
    assert o.records.publish() == 0
    o.records.publish()                       # bekleme süresi dolmadan yeniden denenmez
    assert len(o.calls) == 1
    o.records._next = 0
    o.records.publish()
    assert len(o.calls) == 2 and files(remote) == ["README.md"]
    assert len([r for r in o.store.audit_rows() if r["event"] == "error"]) == 1
    ok = o.reports
    o.reports = lambda repo, run, dest, name="": ok(repo, 11, dest, name)
    o.records._next = 0
    assert o.records.publish() == 1


def test_batch_limit_cancelled_jobs_and_switch(world):
    o, remote = world
    for i in range(1, 5):
        job(o, i, state="cancelled" if i == 1 else "deployed_test", step="" if i == 1 else "done")
    assert o.records.publish() == 3 and o.records.publish() == 1
    assert len([f for f in files(remote) if f.endswith("audit.jsonl")]) == 4
    o.policy.limits["orchestrator"]["records_repo"], keep = "", o.policy.limits["orchestrator"]["records_repo"]
    try:
        job(o, 9)
        assert o.records.publish() == 0
    finally:
        o.policy.limits["orchestrator"]["records_repo"] = keep


def test_repo_copies_go_after_the_record_is_published_and_evidence_stays(world):
    """conduit-hub#470: 2.873 session'ın repo kopyaları diski doldurdu, kayıt yayımlanamadı."""
    o, _ = world
    wi, other = job(o, 7, 11), job(o, 8, state="build", step="ci")
    for w in (wi, other):
        for d in ("repo/a", "context/b", "input", "outbox"):
            (o.home / "sessions" / f"{w.id}-coder-1" / d).mkdir(parents=True)
            (o.home / "sessions" / f"{w.id}-coder-1" / d / "x.txt").write_bytes(b"x" * 600_000)
        o.store.audit(w.id, "coder", "session.finished", {"session": f"{w.id}-coder-1", "ok": True})
    o.store.audit(wi.id, "coder", "session.finished", {"session": "../..", "ok": True})   # sessions klasörünün dışına çıkılmaz
    (o.home / "repo").mkdir()
    assert o.records.publish() == 1
    assert sorted(p.name for p in (o.home / "sessions" / f"{wi.id}-coder-1").iterdir()) == ["input", "outbox"]
    assert sorted(p.name for p in (o.home / "sessions" / f"{other.id}-coder-1").iterdir()) == ["context", "input", "outbox", "repo"]
    assert (o.home / "repo").is_dir()
    assert [r["detail"] for r in o.store.audit_rows(wi.id) if r["event"] == "session.copies_dropped"] == [{"mb": 1}]


def test_low_disk_is_written_once_an_hour(world, monkeypatch):
    o, _ = world
    free = [9e9]
    monkeypatch.setattr(records.shutil, "disk_usage", lambda p: type("D", (), {"free": free[0]}))
    o.records.watch_disk()
    assert not o.store.last_event("disk.low")
    free[0] = 1.5e9
    o.records.watch_disk()
    o.records.watch_disk()
    rows = [r["detail"] for r in o.store.audit_rows() if r["event"] == "disk.low"]
    assert rows == [{"free_gb": 1.5, "limit_gb": 5}]


def test_only_the_written_paths_are_checked_out_and_the_rest_stays(world, monkeypatch):
    """Kayıt reposu büyür: tek satır için bütün dosyaları açmak orchestrator'ı dakikalarca durdurur."""
    o, remote = world
    job(o, 7, 11)
    assert o.records.publish() == 1
    before = files(remote)
    seen = []
    real = records.export

    def export(o_, wi, dest):
        wt = dest.parents[2]
        seen.extend(p.relative_to(wt).as_posix() for p in wt.rglob("*") if p.is_file() and p.name != ".git")
        return real(o_, wi, dest)
    monkeypatch.setattr(records, "export", export)
    job(o, 8, 13)
    assert o.records.publish() == 1
    assert sorted(seen) == ["chain/heads.jsonl", "db/factory.db"]
    after = files(remote)
    assert set(before) < set(after) and "README.md" in after and any(f.startswith("jobs/factory-drill-fixture/0008") for f in after)
    assert len(git("show", "main:chain/heads.jsonl", cwd=remote).splitlines()) == 2
