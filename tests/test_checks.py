from __future__ import annotations

import pytest
import yaml

from checks import factory_yaml, intent_lint, tests_red
from checks.common.paths import PathTable, glob_to_regex
from checks.common.policy import Policy
from checks.common.spec import Change, parse_spec_md
from checks.gate_policy import Commit, PRData, evaluate, kill_switch_on, manifest_scope_ok

from . import helpers as H

P = Policy()
BRANCH = f"wi/{H.WI}/spec"


def lint(tmp_path, **override):
    base = H.base_tree(tmp_path / "base")
    pr = H.spec_pr_tree(tmp_path / "pr", **override)
    return intent_lint.run(pr, base, H.CHANGE, BRANCH, P, skip_openspec=True)


def failed_rules(res):
    return sorted({i.rule for i in res.failed})


# --- policy verisi -------------------------------------------------------------------

def test_policy_data_is_valid():
    assert P.validate_agents() == []
    assert P.validate_humans() == []
    for rule, mode in P.rules.items():
        assert mode in ("off", "observe", "enforce"), rule


def test_path_classes():
    t = P.path_table()
    assert t.classify("services/api/src/app/x.py") == "code"
    assert t.classify("services/api/tests/test_x.py") == "test"
    assert t.classify("acceptance/notes/test_notes.py") == "test"
    assert t.classify("acceptance/conftest.py") == "human"
    assert t.classify("openspec/changes/add-x/intent.yaml") == "spec"
    assert t.classify("openspec/changes/archive/2026-01-01-add-x/intent.yaml") == "archive"
    assert t.classify("openspec/specs/notes/spec.md") == "archive"
    assert t.classify("factory.yaml") == "human"
    assert t.classify(".github/workflows/ci.yml") == "human"
    assert t.classify("README.md") == "human"


def test_glob():
    assert glob_to_regex("a/*/b").match("a/x/b") and not glob_to_regex("a/*/b").match("a/x/y/b")
    assert glob_to_regex("a/**").match("a/x/y/b")


# --- intent-lint ---------------------------------------------------------------------

def test_intent_lint_passes_on_reference_change(tmp_path):
    res = lint(tmp_path)
    assert res.ok, res.markdown()
    assert res.data["scenarios"] == ["AC-greeting-001", "AC-greeting-002"]


def test_intent_lint_open_questions(tmp_path):
    res = lint(tmp_path, **{"intent.yaml": H.INTENT.replace("open_questions: []", "open_questions: ['hangi dil?']")})
    assert failed_rules(res) == ["open-questions"]


def test_intent_lint_branch_mismatch(tmp_path):
    base = H.base_tree(tmp_path / "base")
    pr = H.spec_pr_tree(tmp_path / "pr")
    res = intent_lint.run(pr, base, H.CHANGE, "wi/WI-01JFG8Q2Z3X4Y5V6W7T8S9R0AC/spec", P, skip_openspec=True)
    assert "intent-schema" in failed_rules(res)


def test_intent_lint_unknown_section_rejected(tmp_path):
    res = lint(tmp_path, **{"specs/greeting/spec.md": H.DELTA + "\n## CHANGED Requirements\n"})
    assert failed_rules(res) == ["delta-sections"]


@pytest.mark.parametrize("running", [False, True])
def test_one_change_per_capability_only_binds_new_changes(tmp_path, running):
    """Main'deki change'in düzeltmesi öteki süren işin konusuna girebilir: yoksa birbirini bekleyen iki iş hiç bitmez (koşu 3)."""
    base = H.base_tree(tmp_path / "base")
    H.write(base, {"openspec/changes/other/specs/greeting/spec.md": H.DELTA} | (H.change_files() if running else {}))
    res = intent_lint.run(H.spec_pr_tree(tmp_path / "pr"), base, H.CHANGE, BRANCH, P, skip_openspec=True)
    assert ("one-change-per-capability" in failed_rules(res)) is not running


def test_separate_additions_to_one_capability_pass_lint(tmp_path):
    base = H.base_tree(tmp_path / "base")
    H.write(base, {"openspec/changes/other/specs/greeting/spec.md": "## ADDED Requirements\n\n### Requirement: Uzak kural\nSistem x yapmalıdır (SHALL).\n\n#### Scenario: AC-greeting-900 Uzak\n- **THEN** y\n"})
    ours = "## ADDED Requirements\n\n### Requirement: Yakın kural\nSistem z yapmalıdır (SHALL).\n\n#### Scenario: AC-greeting-901 Yakın\n- **THEN** z\n"
    pr = H.spec_pr_tree(tmp_path / "pr")
    H.write(pr, {f"openspec/changes/{H.CHANGE}/specs/greeting/spec.md": ours})
    assert "one-change-per-capability" not in failed_rules(intent_lint.run(pr, base, H.CHANGE, BRANCH, P, skip_openspec=True))


def test_intent_lint_reused_id(tmp_path):
    res = lint(tmp_path, **{"specs/notes/spec.md": "## ADDED Requirements\n\n### Requirement: Yeni\nX (SHALL).\n\n#### Scenario: AC-notes-001 Tekrar\n- **WHEN** a\n- **THEN** b\n"})
    assert "id-unique" in failed_rules(res)


def test_intent_lint_scenario_without_then(tmp_path):
    res = lint(tmp_path, **{"specs/greeting/spec.md": H.DELTA.replace("- **THEN** mesaj `Merhaba!` olur", "")})
    assert "scenario-then" in failed_rules(res)


def test_intent_lint_proposal_headings(tmp_path):
    res = lint(tmp_path, **{"proposal.md": H.PROPOSAL.replace("## Kullanıcı", "## Kullanıcılar")})
    assert failed_rules(res) == ["proposal-sections"]


def test_intent_lint_evidence_required(tmp_path):
    res = lint(tmp_path, **{"proposal.md": H.PROPOSAL.replace(" Kanıt: demo:services/api/src/app/server.py:35", "")})
    assert failed_rules(res) == ["proposal-sections"]


def test_intent_lint_affected_examples_park(tmp_path):
    res = lint(tmp_path, **{"proposal.md": H.PROPOSAL.replace("### Etkilenen mevcut acceptance example'ler\n\nYok", "### Etkilenen mevcut acceptance example'ler\n\n- `AC-notes-001`")})
    assert failed_rules(res) == ["affected-examples"]


def test_intent_lint_unknown_repo_and_tasks(tmp_path):
    res = lint(tmp_path, **{"intent.yaml": H.INTENT.replace("repos: [demo]", "repos: [other]")})
    assert failed_rules(res) == ["repos", "tasks-repos"]


def test_intent_lint_task_asks_for_a_file_no_agent_can_write(tmp_path):
    """conduit-hub#531: görev `vite.config.ts` istedi; coder yazamadı ve iş testler yazıldıktan sonra park edildi."""
    assert "task-paths" not in failed_rules(lint(tmp_path / "a"))
    tasks = H.TASKS.rstrip() + "\n- [ ] 9.1 `vite.config.ts` içindeki `proxy`'ye kural ekle\n- [ ] 9.2 `.github/workflows/ci.yml:12` adımını değiştir\n"
    d = f"openspec/changes/{H.CHANGE}"
    pr, base = H.spec_pr_tree(tmp_path / "pr"), H.base_tree(tmp_path / "base")
    (pr / d / "tasks.md").write_text(tasks, encoding="utf-8")
    res = intent_lint.run(pr, base, H.CHANGE, BRANCH, P, skip_openspec=True)
    assert "task-paths" in failed_rules(res)
    assert intent_lint.human_task_paths(tasks, P) == [("9.1", "vite.config.ts"), ("9.2", ".github/workflows/ci.yml")]


def test_ordinary_names_in_tasks_are_not_taken_for_human_files():
    text = "## web\n\n- [ ] 1.1 `api.ts`'te `user.password` alanını oku, `src/App.tsx` ve `public/styles.css`'i değiştir\n- [ ] 1.2 `web/src/app.config.ts`'i değiştir\n"
    assert intent_lint.human_task_paths(text, P) == []                    # src/ altındaki config'i coder yazabilir
    fy = {"paths": {"human": ["src/legal"]}}
    assert intent_lint.human_task_paths("- [ ] 2.1 `src/legal/kvkk.md`'yi güncelle\n", P, fy) == [("2.1", "src/legal/kvkk.md")]


def test_intent_lint_extra_file(tmp_path):
    res = lint(tmp_path, **{"outbox/pr.md": "x"})
    assert failed_rules(res) == ["change-files"]


def test_then_lines():
    d = parse_spec_md(H.DELTA)
    s = d["sections"]["ADDED Requirements"][0]
    assert len(s.then_lines) == 2  # GIVEN'e bağlı AND sayılmaz, THEN'i izleyen sayılır


# --- factory.yaml ---------------------------------------------------------------------

def fy(**kw):
    d = yaml.safe_load(H.FACTORY_YAML)
    d.update(kw)
    return d


def test_factory_yaml_valid():
    assert factory_yaml.validate(fy(), P) == []


def test_factory_yaml_budget_cannot_widen():
    assert any("budget cap" in e for e in factory_yaml.validate(fy(budgets={"work_item_usd": 999}), P))


def test_factory_yaml_unknown_field_rejected():
    assert factory_yaml.validate(fy(extra=1), P)


def test_factory_yaml_required_args():
    d = fy()
    d["acceptance"]["command"] = "python -m pytest acceptance"
    assert any("zorunlu argüman" in e for e in factory_yaml.validate(d, P))


# --- gate-policy ----------------------------------------------------------------------

def commit(sha, files, role=None, pusher=H.OPERATOR, wi=H.WI, status="modified"):
    msg = "iş\n\n" + (f"Factory-Work-Item: {wi}\n" if wi else "") + (f"Factory-Role: {role}\n" if role else "")
    return Commit(sha, msg, ["p"], [{"filename": f, "status": status} for f in files], pusher)


def prdata(tmp_path, commits, *, branch, pr_tree, base_tree, opener=H.OPERATOR, reviews=(), statuses=None, kill="off", patches=None):
    names = sorted({f["filename"] for c in commits for f in c.files})
    files = [{"filename": n, "status": "added", "patch": (patches or {}).get(n, "")} for n in names]
    pr = {"head": {"sha": "h" * 40, "ref": branch, "repo": {"full_name": "tezgah-ai/demo"}}, "base": {"ref": "main"}, "user": opener, "state": "open"}
    return PRData("tezgah-ai/demo", 1, pr, files, list(commits), list(reviews), statuses or {}, pr_tree, base_tree, kill)


def spec_pr(tmp_path, **kw):
    base = H.base_tree(tmp_path / "base")
    pr = H.spec_pr_tree(tmp_path / "pr")
    c = commit("a" * 40, list(H.change_files()), role="intent-agent")
    d = prdata(tmp_path, [c], branch=BRANCH, pr_tree=pr, base_tree=base, **kw)
    d.intent_lint = intent_lint.run(pr, base, H.CHANGE, BRANCH, P, skip_openspec=True)
    return d


def approve(sha="h" * 40, user=H.OPERATOR, body="/approve", state="COMMENTED"):
    return {"user": user, "state": state, "body": body, "commit_id": sha}


def test_kill_switch_values():
    assert kill_switch_on(None) and kill_switch_on("on") and kill_switch_on("garip")
    assert not kill_switch_on("off") and kill_switch_on("")


def test_spec_pr_needs_approval(tmp_path):
    res = evaluate(spec_pr(tmp_path), P)
    assert res.data["kind"] == "spec"
    assert failed_rules(res) == ["point1-approval"]
    assert [i.rule for i in res.observed] == ["identity-verified"]


def test_spec_pr_approved(tmp_path):
    res = evaluate(spec_pr(tmp_path, reviews=[approve()]), P)
    assert res.ok, res.markdown()


def test_spec_pr_stale_approval(tmp_path):
    res = evaluate(spec_pr(tmp_path, reviews=[approve(sha="old")]), P)
    assert failed_rules(res) == ["point1-approval"]


def test_spec_pr_approval_by_stranger_ignored(tmp_path):
    res = evaluate(spec_pr(tmp_path, reviews=[approve(user=H.STRANGER, state="APPROVED")]), P)
    assert failed_rules(res) == ["point1-approval"]


def test_kill_switch_blocks(tmp_path):
    res = evaluate(spec_pr(tmp_path, reviews=[approve()], kill="on"), P)
    assert failed_rules(res) == ["kill-switch"]


def work_pr(tmp_path, commits, statuses=None, extra=None, patches=None, branch=f"wi/{H.WI}/work"):
    base = H.approved_base(tmp_path / "base")
    pr = H.work_pr_tree(tmp_path / "pr", extra)
    return prdata(tmp_path, commits, branch=branch, pr_tree=pr, base_tree=base, statuses=statuses, patches=patches)


TESTS = ["acceptance/greeting/trace.yaml", "acceptance/greeting/test_greeting.py"]
OK = lambda: {"state": "success", "creator": H.OPERATOR, "description": "pass"}  # noqa: E731


def test_work_pr_passes(tmp_path):
    cs = [commit("a" * 40, TESTS, role="test-writer"), commit("b" * 40, ["services/api/src/app/greeting.py"], role="coder")]
    res = evaluate(work_pr(tmp_path, cs, statuses={"factory/verifier": OK(), "factory/code-reviewer": OK()}), P)
    assert res.data["kind"] == "other"
    assert res.ok, res.markdown()


def test_work_pr_missing_verdicts(tmp_path):
    cs = [commit("a" * 40, TESTS, role="test-writer"), commit("b" * 40, ["services/api/src/app/greeting.py"], role="coder")]
    res = evaluate(work_pr(tmp_path, cs), P)
    assert failed_rules(res) == ["code-reviewer-verdict", "verifier-verdict"]


def test_verdict_by_wrong_identity_not_counted(tmp_path):
    cs = [commit("a" * 40, TESTS, role="test-writer")]
    st = {"factory/verifier": {"state": "success", "creator": H.STRANGER}}
    assert failed_rules(evaluate(work_pr(tmp_path, cs, statuses=st), P)) == ["verifier-verdict"]


def test_coder_cannot_touch_tests(tmp_path):
    cs = [commit("b" * 40, ["acceptance/greeting/test_greeting.py"], role="coder")]
    res = evaluate(work_pr(tmp_path, cs, statuses={"factory/verifier": OK()}), P)
    assert "path-ownership" in failed_rules(res)


def test_test_writer_cannot_touch_code_or_human(tmp_path):
    cs = [commit("a" * 40, ["services/api/src/app/x.py", "acceptance/conftest.py"], role="test-writer")]
    res = evaluate(work_pr(tmp_path, cs), P)
    assert len([i for i in res.failed if i.rule == "path-ownership"]) == 2


def test_unknown_pusher_fails(tmp_path):
    cs = [commit("a" * 40, TESTS, pusher=H.STRANGER)]
    assert "path-ownership" in failed_rules(evaluate(work_pr(tmp_path, cs), P))


def test_missing_trailer(tmp_path):
    cs = [commit("a" * 40, TESTS, role="test-writer", wi=None)]
    res = evaluate(work_pr(tmp_path, cs, statuses={"factory/verifier": OK()}), P)
    assert failed_rules(res) == ["correlation-id"]


def test_approved_change_untouched(tmp_path):
    cs = [commit("b" * 40, [f"openspec/changes/{H.CHANGE}/tasks.md"], role="intent-agent"), commit("c" * 40, TESTS, role="test-writer")]
    res = evaluate(work_pr(tmp_path, cs, statuses={"factory/verifier": OK()}), P)
    assert failed_rules(res) == ["spec-integrity"]


def test_coverage_missing_line_tag(tmp_path):
    cs = [commit("a" * 40, TESTS, role="test-writer")]
    extra = {"acceptance/greeting/test_greeting.py": H.ACC_TEST.replace("  # AC-greeting-001/2", "")}
    res = evaluate(work_pr(tmp_path, cs, statuses={"factory/verifier": OK()}, extra=extra), P)
    assert failed_rules(res) == ["acceptance-coverage"]


@pytest.mark.parametrize("line, ok", [
    ("+    # dar ekranda kısalır (AC-eski-001)", True),           # mevcut senaryoya atıf
    ("+    # dar ekranda kısalır (AC-yok-001)", False),           # böyle bir senaryo yok
    ("+    assert x  # AC-eski-001/1", False),                    # başka senaryonun satır etiketi
    ('+    record_property("wi", "AC-eski-001")', False)])
def test_mentioning_an_existing_scenario_is_not_a_tag(tmp_path, line, ok):
    """conduit-hub#416: test writer'ın yorumdaki atfı sahte etiket sayıldı ve iş park oldu."""
    cs = [commit("a" * 40, TESTS, role="test-writer")]
    pr = work_pr(tmp_path, cs, statuses={"factory/verifier": OK()}, patches={"acceptance/greeting/test_greeting.py": line})
    H.write(pr.base_dir, {"openspec/specs/eski/spec.md": "## Requirements\n\n### Requirement: Eski\nX (SHALL).\n\n#### Scenario: AC-eski-001 Eski\n- **THEN** y\n"})
    assert ("acceptance-coverage" not in failed_rules(evaluate(pr, P))) is ok


def test_acceptance_skip_marker(tmp_path):
    cs = [commit("a" * 40, TESTS, role="test-writer")]
    res = evaluate(work_pr(tmp_path, cs, statuses={"factory/verifier": OK()},
                           patches={"acceptance/greeting/test_greeting.py": "+@pytest.mark.skip\n+def test_x(): pass"}), P)
    assert failed_rules(res) == ["acceptance-skip"]


def test_human_pr(tmp_path):
    base = H.base_tree(tmp_path / "base")
    c = Commit("a" * 40, "README", ["p"], [{"filename": "README.md", "status": "modified"}], H.OPERATOR)
    res = evaluate(prdata(tmp_path, [c], branch="readme", pr_tree=base, base_tree=base), P)
    assert res.data["kind"] == "human" and res.ok


def test_manifest_scope():
    base = "[project]\nname='x'\ndependencies=[]\n[tool.pytest.ini_options]\naddopts=''\n"
    assert manifest_scope_ok("pyproject.toml", base, base.replace("dependencies=[]", "dependencies=['requests']"), P)[0]
    assert not manifest_scope_ok("pyproject.toml", base, base.replace("addopts=''", "addopts='-k x'"), P)[0]


def test_archive_pr(tmp_path):
    base = H.approved_base(tmp_path / "base")
    d = f"openspec/changes/{H.CHANGE}"
    files = [{"filename": f"{d}/intent.yaml", "status": "removed"},
             {"filename": f"openspec/changes/archive/2026-12-22-{H.CHANGE}/intent.yaml", "status": "added"},
             {"filename": "openspec/specs/greeting/spec.md", "status": "added"}]
    c = Commit("a" * 40, f"archive\n\nFactory-Work-Item: {H.WI}\nFactory-Role: archive\n", ["p"], files, H.OPERATOR)
    data = prdata(tmp_path, [c], branch=f"wi/{H.WI}/archive", pr_tree=base, base_tree=base)
    data.files = files
    res = evaluate(data, P)
    assert res.data["archive"] and res.ok, res.markdown()


# --- tests-red ------------------------------------------------------------------------

JUNIT = """<testsuites><testsuite>
<testcase classname="acceptance.greeting.test_greeting" name="test_AC_greeting_001"><properties><property name="wi" value="AC-greeting-001"/></properties>{body}</testcase>
<testcase classname="acceptance.notes.test_notes" name="test_AC_notes_001"><properties><property name="wi" value="AC-notes-001"/></properties></testcase>
</testsuite></testsuites>"""


def classify(tmp_path, body, classes={"test"}, files={"acceptance/greeting/test_greeting.py"}):
    rep = tmp_path / "r.xml"
    rep.write_text(JUNIT.format(body=body), encoding="utf-8")
    return tests_red.classify_pr(reports=[(P.tool("pytest"), rep, "")], work_item_tags={"AC-greeting-001"},
                                 work_item_files=set(files), project_mods={"app"}, diff_classes=set(classes))


def test_valid_red(tmp_path):
    assert classify(tmp_path, '<failure message="assert 404 == 200">x</failure>')["value"] == "valid_red"


def test_green(tmp_path):
    assert classify(tmp_path, "")["value"] == "green"


def test_skip_is_invalid(tmp_path):
    assert classify(tmp_path, "<skipped/>")["value"] == "invalid_red"


def test_not_baseline(tmp_path):
    assert classify(tmp_path, "", classes={"test", "code"})["value"] == "not_baseline"


def test_no_tests(tmp_path):
    rep = tmp_path / "r.xml"
    rep.write_text(JUNIT.format(body=""), encoding="utf-8")
    r = tests_red.classify_pr(reports=[(P.tool("pytest"), rep, "")], work_item_tags={"AC-x-001"}, work_item_files=set(),
                              project_mods=set(), diff_classes={"test"})
    assert r["value"] == "no_tests"


def test_collection_failure(tmp_path):
    xml = """<testsuites><testsuite><testcase classname="" name="services.api.tests.test_greeting">
<error message="collection failure">ModuleNotFoundError: No module named '{mod}'</error></testcase></testsuite></testsuites>"""
    for mod, want in (("app.greeting", "valid_red"), ("requests", "invalid_red")):
        rep = tmp_path / "c.xml"
        rep.write_text(xml.format(mod=mod), encoding="utf-8")
        r = tests_red.classify_pr(reports=[(P.tool("pytest"), rep, "")], work_item_tags={"add-greeting#1.1"},
                                  work_item_files={"services/api/tests/test_greeting.py"}, project_mods={"app"}, diff_classes={"test"})
        assert r["value"] == want, r


def test_missing_report_is_invalid(tmp_path):
    r = tests_red.classify_pr(reports=[(P.tool("pytest"), tmp_path / "yok.xml", "")], work_item_tags={"AC-greeting-001"},
                              work_item_files={"acceptance/greeting/test_greeting.py"}, project_mods=set(), diff_classes={"test"})
    assert r["value"] == "invalid_red"


def test_change_helpers(tmp_path):
    ch = Change(H.approved_base(tmp_path), H.CHANGE)
    assert ch.task_numbers() == ["1.1", "1.2"] and ch.task_repos() == ["demo"]


# --- archive-bytes, secret-scan ----------------------------------------------------------

def archive_data(tmp_path):
    base = H.approved_base(tmp_path / "base")
    d = f"openspec/changes/{H.CHANGE}"
    files = [{"filename": f"{d}/intent.yaml", "status": "removed"},
             {"filename": f"openspec/changes/archive/2026-12-22-{H.CHANGE}/intent.yaml", "status": "added"}]
    c = Commit("a" * 40, f"archive\n\nFactory-Work-Item: {H.WI}\nFactory-Role: archive\n", ["p"], files, H.OPERATOR)
    data = prdata(tmp_path, [c], branch=f"wi/{H.WI}/archive", pr_tree=base, base_tree=base)
    data.files = files
    return data


def test_archive_bytes_same_ignores_date(tmp_path):
    from checks.archive_replay import openspec_tree
    data = archive_data(tmp_path)
    tree = openspec_tree(data.pr_dir)
    tree[f"openspec/changes/archive/2026-12-22-{H.CHANGE}/x.md"] = b"x"
    (data.pr_dir / f"openspec/changes/archive/2026-12-23-{H.CHANGE}").mkdir(parents=True)
    (data.pr_dir / f"openspec/changes/archive/2026-12-23-{H.CHANGE}/x.md").write_bytes(b"x")
    data.archive_replay = lambda cid: tree
    res = evaluate(data, P)
    assert [i.status for i in res.items if i.rule == "archive-bytes"] == ["pass"], res.markdown()


def test_archive_bytes_difference_is_observed(tmp_path):
    from checks.archive_replay import openspec_tree
    data = archive_data(tmp_path)
    tree = openspec_tree(data.pr_dir)
    tree["openspec/specs/greeting/spec.md"] = b"baska icerik"
    data.archive_replay = lambda cid: tree
    res = evaluate(data, P)
    item = next(i for i in res.items if i.rule == "archive-bytes")
    assert item.status == "observe" and "openspec/specs/greeting/spec.md" in item.message and res.ok


@pytest.mark.parametrize("closed,extra,ok", [(True, None, True), (False, None, False), (True, "openspec/changes/baska/intent.yaml", False)], ids=["iptal", "acik-issue", "yabanci-change"])
def test_cancelled_change_is_withdrawn_only_when_its_issue_is_closed(tmp_path, closed, extra, ok):
    data = archive_data(tmp_path)
    files = [f for f in data.files if f["status"] == "removed"] + ([{"filename": extra, "status": "removed"}] if extra else [])
    data.files, data.commits[0].files = files, files
    data.issue_closed = lambda n: closed
    got = {i.status for i in evaluate(data, P).items if i.rule == "spec-integrity"}
    assert (got == {"pass"}) is ok


def test_archive_bytes_cli_error_is_reported(tmp_path):
    data = archive_data(tmp_path)

    def boom(cid):
        raise RuntimeError("cli yok")
    data.archive_replay = boom
    assert next(i for i in evaluate(data, P).items if i.rule == "archive-bytes").status == "observe"


def test_secret_scan_reports_pattern_not_value(tmp_path):
    from checks.gate_policy import secret_hits
    token = "gh" + "p_" + "a" * 36   # parçalı yazılır: gerçek bir token deseni repoya girmesin
    hits = secret_hits({"services/api/src/app/x.py": f"TOKEN = '{token}'", "README.md": "temiz"}, P)
    assert hits == [("services/api/src/app/x.py", "github-token")]
    c = commit("c" * 40, ["services/api/src/app/x.py"], role="coder")
    data = work_pr(tmp_path, [c], patches={"services/api/src/app/x.py": f"+TOKEN = '{token}'"})
    item = next(i for i in evaluate(data, P).items if i.rule == "secret-scan")
    assert item.status == "observe" and token not in item.message


# --- main PR'dan sonra ilerlemiş (conduit-hub#490) ------------------------------------------

def trace_of(*ids: str) -> str:
    return "schema: factory/trace@1\nscenarios:\n" + "".join(
        f"  {i}:\n    level: api\n    then:\n      - {{line: 1, kind: positive, test: t, file: acceptance/greeting/test_old.py}}\n" for i in ids)


def coverage(tmp_path, *, fork=("AC-greeting-010",), main=("AC-greeting-010",), pr=("AC-greeting-010",), fork_spec=None, main_spec=None) -> list[str]:
    """Önceki işlerin kayıtları: `fork` PR'ın ayrıldığı commit'te, `main` main'in ucunda, `pr` PR'da duranlar."""
    from checks import acceptance_coverage
    from checks.common.result import Result

    def tree(name, ids, spec):
        root = H.approved_base(tmp_path / name)
        return H.write(root, {"acceptance/greeting/trace.yaml": trace_of(*ids), "openspec/specs/greeting/spec.md": "## Requirements\n\n### Requirement: X\nY (SHALL).\n"
                              + "".join(f"\n#### Scenario: {i} Eski\n- **THEN** y\n" for i in (ids if spec is None else spec))})
    f, m, p = tree("fork", fork, fork_spec), tree("main", main, main_spec), H.work_pr_tree(tmp_path / "pr")
    H.write(p, {"acceptance/greeting/trace.yaml": H.TRACE + trace_of(*pr).split("scenarios:\n")[1]})
    res = Result("t")
    acceptance_coverage.run(p, m, Change(m, H.CHANGE), P, res, fork_dir=f)
    return [i.message for i in res.failed if "ID" in i.message]


def test_record_added_to_main_after_the_fork_is_not_removed_by_the_pr(tmp_path):
    assert coverage(tmp_path, main=("AC-greeting-010", "AC-greeting-025")) == []


def test_record_removed_by_the_pr_is_still_reported(tmp_path):
    both = ("AC-greeting-010", "AC-greeting-025")
    msgs = coverage(tmp_path, fork=both, main=both)
    assert len(msgs) == 2 and all("AC-greeting-025" in m for m in msgs)


def test_unknown_record_added_by_the_pr_is_still_reported(tmp_path):
    assert any("fazla: ['AC-greeting-030']" in m for m in coverage(tmp_path, pr=("AC-greeting-010", "AC-greeting-030")))


def test_record_whose_job_is_not_archived_yet_is_not_extra(tmp_path):
    both = ("AC-greeting-010", "AC-greeting-025")
    assert coverage(tmp_path, fork=both, main=both, pr=both, fork_spec=both[:1], main_spec=both[:1]) == []


def test_fork_is_downloaded_only_if_main_moved_on(tmp_path, monkeypatch):
    from checks.gate_policy import __main__ as gate
    got = []

    class GH:
        token = "t"
        fork = "main1"

        def get(self, path, **k):
            if "/compare/" in path:
                assert path.endswith("/compare/main1...head1")
                return {"merge_base_commit": {"sha": self.fork}}
            if "/branches/" in path:
                return {"commit": {"sha": "main1"}}
            return {"head": {"sha": "head1", "ref": "b", "repo": {"full_name": "o/r"}}, "base": {"ref": "main"}}

        def paginate(self, *a, **k):
            return []
    monkeypatch.setattr(gate, "checkout", lambda repo, sha, dest, token: got.append(sha) or dest)
    gh = GH()
    assert gate.collect(gh, "o/r", 1, tmp_path, None).fork_dir is None and got == ["head1", "main1"]
    gh.fork = "old1"
    assert gate.collect(gh, "o/r", 1, tmp_path, None).fork_dir == tmp_path / "fork-1" and got[-1] == "old1"
