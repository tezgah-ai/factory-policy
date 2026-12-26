"""Merge commit'te kimsenin yazmadığı dosya kimseye yazılmaz; elle değişen dosya yazılır (conduit-api#29)."""
from __future__ import annotations

import subprocess

import pytest

from checks.gate_policy.__main__ import commit_files

BASE = "\n".join(f"satır {i}" for i in range(30)) + "\n"


def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false", *a], cwd=cwd, capture_output=True, text=True, encoding="utf-8").stdout.strip()


def commit(cwd, text, msg):
    (cwd / "tests").mkdir(exist_ok=True)
    (cwd / "tests/test_a.py").write_text(text, encoding="utf-8", newline="\n")
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


class GH:
    def __init__(self, cwd):
        self.cwd = cwd

    def get(self, path):
        a, b = path.split("/compare/")[1].split("...")
        return {"files": [{"filename": n, "status": "modified"} for n in git(self.cwd, "diff", "--name-only", a, b).splitlines()]}


@pytest.mark.parametrize("ours,theirs,extra,blamed", [
    (("satır 2\n", "bizim 2\n"), ("satır 25\n", "onların 25\n"), "", False),   # farklı satırlar: git birleştirir
    (("satır 2\n", "bizim 2\n"), ("satır 2\n", "onların 2\n"), "", False),     # conflict: işaretleriyle bırakıldı
    (("satır 2\n", "bizim 2\n"), ("satır 25\n", "onların 25\n"), "assert True\n", True),
], ids=["otomatik", "isaretli", "elle-ek"])
def test_only_hand_written_content_of_a_merge_has_an_author(tmp_path, ours, theirs, extra, blamed):
    git(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path, BASE, "ilk")
    git(tmp_path, "checkout", "-q", "-b", "work")
    mine = commit(tmp_path, BASE.replace(*ours), "iş")
    git(tmp_path, "checkout", "-q", "main")
    other = commit(tmp_path, BASE.replace(*theirs), "başka iş")
    git(tmp_path, "checkout", "-q", "work")
    git(tmp_path, "merge", "-q", "--no-ff", "--no-commit", "main")
    f = tmp_path / "tests/test_a.py"
    sha = commit(tmp_path, f.read_text(encoding="utf-8") + extra, "main ile birleştir")
    c = {"sha": sha, "parents": [{"sha": mine}, {"sha": other}]}
    assert [x["filename"] for x in commit_files(GH(tmp_path), "a/b", c)] == ["tests/test_a.py"]   # ağaç yoksa eski davranış
    assert bool(commit_files(GH(tmp_path), "a/b", c, tmp_path)) is blamed
