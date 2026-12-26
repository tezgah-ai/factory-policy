"""Session gateway'in path ownership ön kontrolü. Agent runtime'ı ve git yerine sahteleri kullanılır."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from checks.common.policy import Policy
from orchestrator import sessions

P = Policy()
WI = "WI-01JFG8Q2Z3X4Y5V6W7T8S9R0AB"
TREE = {
    "services/api/src/app/server.py": "code\n",
    "services/api/tests/test_server.py": "unit\n",
    "acceptance/notes/test_notes.py": "acceptance\n",
    "openspec/specs/notes/spec.md": "spec\n",
    ".github/workflows/ci.yml": "ci\n",
}


class FakeRepo:
    """Repo'nun session'ın kullandığı yüzü; dosyalar bellekten gelir, push kaydedilir."""

    def __init__(self):
        self.pushed = None

    def has_branch(self, branch):
        return False

    def changed_files(self, base, head):
        return []

    def export(self, ref, dest: Path, keep=lambda p: True):
        out = []
        for rel, text in TREE.items():
            if keep(rel):
                (dest / rel).parent.mkdir(parents=True, exist_ok=True)
                (dest / rel).write_text(text, encoding="utf-8")
                out.append(rel)
        return out

    def commit_and_push(self, branch, base_ref, apply, message, author, token=None, refresh=False):
        self.pushed = (branch, message, author)
        return "0" * 40


def run(tmp_path, monkeypatch, role, writes=(), request=None):
    """`writes` agent'ın repo/ altında yazdığı (yol, içerik) çiftleridir; içerik None ise dosya silinir."""

    def agent(ws, prompt, role_def, policy, home):
        for rel, text in writes:
            f = ws / "repo" / rel
            if text is None:
                f.unlink()
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(text, encoding="utf-8")
        (ws / "outbox" / "request.json").write_text(json.dumps(request or {"type": "done"}), encoding="utf-8")
        return {"is_error": False, "total_cost_usd": 0.01, "num_turns": 1}

    monkeypatch.setattr(sessions, "run_agent", agent)
    repo = FakeRepo()
    res = sessions.run_session(policy=P, home=tmp_path, repo=repo, table=P.path_table(), role_name=role,
                               work_item=WI, task="görev", inputs={})
    return res, repo


def push(res, repo):
    return sessions.push(res, repo, branch=f"wi/{WI}/work", base_ref="origin/main", work_item=WI, summary="özet", policy=P)


def test_coder_writes_code(tmp_path, monkeypatch):
    res, repo = run(tmp_path, monkeypatch, "coder", [("services/api/src/app/notes.py", "x\n")])
    assert res.ok and res.changed == ["services/api/src/app/notes.py"] and res.violations == []
    assert push(res, repo) and "Factory-Role: coder" in repo.pushed[1]


def test_coder_cannot_touch_tests(tmp_path, monkeypatch):
    res, repo = run(tmp_path, monkeypatch, "coder", [("services/api/src/app/notes.py", "x\n"), ("acceptance/notes/test_notes.py", "zayıf\n")])
    assert res.violations == ["acceptance/notes/test_notes.py (test)"]
    with pytest.raises(PermissionError):
        push(res, repo)
    assert repo.pushed is None  # ihlal varsa izinli dosyalar da push edilmez


def test_coder_cannot_delete_tests(tmp_path, monkeypatch):
    res, repo = run(tmp_path, monkeypatch, "coder", [("services/api/tests/test_server.py", None)])
    assert res.deleted == ["services/api/tests/test_server.py"] and res.violations
    with pytest.raises(PermissionError):
        push(res, repo)


def test_delete_request_is_checked(tmp_path, monkeypatch):
    res, _ = run(tmp_path, monkeypatch, "coder", request={"type": "done", "delete": ["repo/acceptance/notes/test_notes.py", "../../outside.txt"]})
    assert res.deleted == ["acceptance/notes/test_notes.py"] and res.violations == ["acceptance/notes/test_notes.py (test)"]


def test_test_writer_cannot_touch_code_or_human(tmp_path, monkeypatch):
    res, _ = run(tmp_path, monkeypatch, "test-writer", [("acceptance/notes/test_new.py", "t\n"), ("services/api/src/app/server.py", "y\n"),
                                                         (".github/workflows/ci.yml", "z\n")])
    assert res.violations == [".github/workflows/ci.yml (human)", "services/api/src/app/server.py (code)"]


def test_verifier_cannot_change_repo(tmp_path, monkeypatch):
    def agent(ws, prompt, role_def, policy, home):
        (ws / "repo" / "acceptance/notes/test_notes.py").write_text("değişti\n", encoding="utf-8")
        (ws / "outbox" / "request.json").write_text('{"type": "blocked"}', encoding="utf-8")
        return {"is_error": False}

    monkeypatch.setattr(sessions, "run_agent", agent)
    res = sessions.run_session(policy=P, home=tmp_path, repo=FakeRepo(), table=P.path_table(), role_name="verifier",
                               work_item=WI, task="görev", inputs={})
    assert res.violations == ["acceptance/notes/test_notes.py (test)"]


def test_verifier_does_not_see_code(tmp_path, monkeypatch):
    res, _ = run(tmp_path, monkeypatch, "verifier", request={"type": "blocked"})
    seen = (res.workspace / "input" / "tree.txt").read_text(encoding="utf-8").split()
    assert "acceptance/notes/test_notes.py" in seen and "services/api/src/app/server.py" not in seen


def test_unknown_request_type_is_invalid(tmp_path, monkeypatch):
    res, _ = run(tmp_path, monkeypatch, "intent-agent", request={"type": "scope_change"})
    assert not res.ok and "request type" in res.error
