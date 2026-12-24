"""Negatif drill'lerin GitHub'sız denenebilen parçaları: kurgusal change geçerlidir, yorumdaki başarısız kurallar doğru okunur."""
from __future__ import annotations

from checks import intent_lint
from checks.common.policy import Policy
from drills import faz1_negative as d


def lint(tmp_path, questions=()):
    base, pr = tmp_path / "base", tmp_path / "pr"
    for root in (base, pr):
        root.mkdir()
        d.write(root, "factory.yaml", "repos: [r]\n")
    repo = d.yaml.safe_load((base / "factory.yaml").read_text(encoding="utf-8"))["repos"][0]
    d.write_change(pr, repo, "drillsoru", d.WI_Q, list(questions))
    return intent_lint.run(pr, base, "add-drillsoru", f"wi/{d.WI_Q}/spec", Policy(), skip_openspec=True)


def test_drill_change_fails_only_for_the_open_question(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert [i.rule for i in lint(tmp_path / "a").failed] == []
    assert [i.rule for i in lint(tmp_path / "b", ["Soru?"]).failed] == ["open-questions"]


def test_failures_reads_enforced_rows_and_prefixes_intent_lint():
    body = "### ❌ gate-policy: 1\n| ❌ | `scope` | a |  |\n| ❌ | `scope` | b |  |\n| 👀 | `holdout` | x |  |\n### ❌ intent-lint: 1\n| ❌ | `open-questions` | 1 açık soru |  |"
    assert d.failures(body) == {"scope": "a |  | ¦ b |  |", "intent-lint/open-questions": "1 açık soru |  |"}
