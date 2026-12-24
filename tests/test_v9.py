"""V9 koşucusunun saf parçaları."""
from __future__ import annotations

from drills.v9 import reset_entries, streak


def blob(sha):
    return {"mode": "100644", "sha": sha}


def test_reset_deletes_restores_and_leaves_other_paths():
    main = {"src/a.py": blob("2"), "src/new.py": blob("3"), "src/same.py": blob("4"), "factory.yaml": blob("9")}
    base = {"src/a.py": blob("1"), "src/same.py": blob("4"), "src/gone.py": blob("5"), "factory.yaml": blob("8")}
    assert [(e["path"], e["sha"]) for e in reset_entries(main, base, ["src/"])] == [("src/a.py", "1"), ("src/gone.py", "5"), ("src/new.py", None)]
    assert reset_entries(base, base, ["src/"]) == []


def test_streak_counts_trailing_successes_only():
    assert streak([]) == 0
    assert streak([True, False, True, True]) == 2
    assert streak([True, True, None]) == 2
    assert streak([True, False]) == 0
