"""Main alındıktan sonra agent'sız düzeltmeler (orchestrator kuralı 73)."""
import subprocess

import pytest

from orchestrator import merges

GLOBS, ADD = ["migrations/versions/*.py"], ["**/*.py", "**/*.yaml"]


def mig(rev, down, doc="x"):
    return f'"""{doc}\n\nRevision ID: {rev}\nRevises: {down or ""}\n"""\nrevision = "{rev}"\ndown_revision = {repr(down).replace(chr(39), chr(34))}\n'


def v(name):
    return f"migrations/versions/{name}.py"


MAIN = {v("0001_a"): mig("0001", None), v("0002_b"): mig("0002", "0001"), v("0003_main"): mig("0003", "0002")}


def test_colliding_migration_moves_behind_main():
    got = merges.renumber(MAIN, {v("0003_is"): mig("0003", "0002")})
    assert got == {v("0003_is"): None, v("0004_is"): mig("0004", "0003")}


def test_a_chain_of_migrations_keeps_its_order():
    got = merges.renumber(MAIN, {v("0004_son"): mig("0004", "0003"), v("0003_ilk"): mig("0003", "0002")})
    assert got == {v("0003_ilk"): None, v("0004_ilk"): mig("0004", "0003"), v("0004_son"): None, v("0005_son"): mig("0005", "0004")}


def test_named_revision_only_changes_its_parent():
    got = merges.renumber(MAIN, {v("ab12_is"): mig("ab12", "0002")})
    assert got == {v("ab12_is"): mig("ab12", "0003")}


@pytest.mark.parametrize("ours", [{}, {v("0004_is"): mig("0004", "0003")}])
def test_a_correct_chain_is_left_alone(ours):
    assert merges.renumber(MAIN, ours) == {}


@pytest.mark.parametrize("main, ours", [
    (MAIN | {v("0003_c"): mig("0003b", "0002")}, {v("0003_is"): mig("0003", "0002")}),         # main'in iki ucu var
    (MAIN, {v("0003_x"): mig("0003", "0002"), v("0004_y"): mig("0004", "0002")}),              # işin zinciri dallanıyor
    (MAIN, {v("0003_is"): 'revision = "0003"\ndown_revision = ("0001", "0002")\n'}),           # birleştirme migration'ı
    (MAIN, {v("0003_is"): "bozuk\n"})])
def test_anything_unusual_is_left_to_the_agent(main, ours):
    assert merges.renumber(main, ours) is None


@pytest.mark.parametrize("base, main, ours, want", [
    ("from m import a, c\n", "from m import a, b, c\n", "from m import a, c, d\n", "from m import a, b, c, d\n"),
    ("", '    "tags",\n', '    "prefs",\n', '    "tags",\n    "prefs",\n'),
    ('"x": f(a),\n', '"x": f(a, b),\n', '"y": 1,\n"x": f(a),\n', '"y": 1,\n"x": f(a, b),\n'),
    ("def f(\n    a,\n    z):\n", "def f(\n    a,\n    b: int,\n    z):\n", "def f(\n    a,\n    c: int,\n    z):\n", "def f(\n    a,\n    b: int,\n    c: int,\n    z):\n"),
    ("f(a, z)\n", "f(a, b, z)\n", "f(a, c, z)\n", None),    # argüman sırası belirsiz
    ("x = 1\n", "x = 2\n", "x = 1\ny = 3\n", None),           # main değiştirdi
    ("a, b\n", "a\n", "a, b, c\n", None)])                    # main sildi
def test_only_additions_are_combined(base, main, ours, want):
    assert merges.combine(base, main, ours) == want


@pytest.mark.parametrize("path, text, ok", [
    ("a.py", "f(x=1)\n", True), ("a.py", "f(x=1, x=2)\n", False), ("a.yaml", "a: 1\n", True), ("a.yaml", "a: [1\n", False), ("a.tsx", "<a/>\n", False), ("a.css", "a{}\n", False)])
def test_only_files_whose_syntax_can_be_checked(path, text, ok):
    assert merges.parses(path, text) is ok


def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@x", "-c", "core.autocrlf=false", *a], cwd=cwd, capture_output=True, text=True, encoding="utf-8").stdout.strip()


def merged(tmp_path, base, main, ours):
    """Conflict işaretleriyle commit'lenmiş merge -> (repo, işin commit'i, merge commit'i, conflict'ler)."""
    def put(files):
        for f, text in files.items():
            p = tmp_path / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(text.encode("utf-8"))
        git(tmp_path, "add", "-A")
        git(tmp_path, "commit", "-q", "-m", "x")
        return git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "init", "-q", "-b", "main")
    put(base)
    git(tmp_path, "checkout", "-q", "-b", "is")
    mine = put(ours)
    git(tmp_path, "checkout", "-q", "main")
    put(main)
    git(tmp_path, "checkout", "-q", "is")
    git(tmp_path, "merge", "-q", "--no-ff", "--no-commit", "main")
    conflicts = [f for f in git(tmp_path, "diff", "--name-only", "--diff-filter=U").split("\n") if f]
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "merge")
    return tmp_path, mine, git(tmp_path, "rev-parse", "HEAD"), conflicts


BASE = {"m.py": "import a, c\n", "s.css": "a{}\n", v("0001_a"): mig("0001", None)}


def test_plan_solves_both_and_leaves_the_rest(tmp_path):
    args = merged(tmp_path, BASE, {"m.py": "import a, b, c\n", "s.css": "a{}\nb{}\n", v("0002_main"): mig("0002", "0001")},
                  {"m.py": "import a, c, d\n", "s.css": "a{}\nc{}\n", v("0002_is"): mig("0002", "0001")})
    assert sorted(args[3]) == ["m.py", "s.css"]
    edits, solved, moved = merges.plan(*args, GLOBS, ADD)
    assert solved == ["m.py"] and moved == [v("0003_is")]
    assert edits == {"m.py": "import a, b, c, d\n", v("0002_is"): None, v("0003_is"): mig("0003", "0002")}
    assert merges.plan(*args, [], []) == ({}, [], [])


def test_file_both_jobs_created_goes_to_the_agent(tmp_path):
    args = merged(tmp_path, {"x": "1\n"}, {"yeni.py": "a = 1\n"}, {"yeni.py": "b = 1\n"})
    assert args[3] == ["yeni.py"] and merges.plan(*args, GLOBS, ADD) == ({}, [], [])


def test_number_used_elsewhere_goes_to_the_agent(tmp_path):
    args = merged(tmp_path, BASE, {v("0002_main"): mig("0002", "0001")}, {v("0002_is"): mig("0002", "0001"), "tests/t.py": 'upgrade("0002")\n'})
    assert merges.plan(*args, GLOBS, ADD) == ({}, [], [])
