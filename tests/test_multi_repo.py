"""Multi-repo: Vitest kuralı, PR set, merge order, birleşik acceptance ve proje bütçesi (Faz 2, E1–E4 ve E8).

Akış testi gerçek git repolarıyla (yerel bare repo) ve bellekteki bir GitHub'la koşar; agent runtime'ı sahtedir.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
import yaml

from checks import factory_yaml, intent_lint, tests_red
from checks.common.github import GitHubError
from checks.common.policy import Policy
from checks.common.spec import Change, pr_set
from checks.gate_policy import Commit, PRData, evaluate
from orchestrator.store import SCHEMA
from orchestrator import sessions
from orchestrator.gitops import Repo
from orchestrator.machine import Orchestrator

from . import helpers
from .helpers import INTENT, OPERATOR, PROPOSAL, WI, write

DATA = Path(__file__).parent / "data"
ORG = "tezgah-ai"
HUB, API, WEB = f"{ORG}/conduit-hub", f"{ORG}/conduit-api", f"{ORG}/conduit-web"
CH = "add-version"

FY = """\
schema: factory/project@1
project: conduit
spec_home: conduit-hub
repos: [conduit-hub, conduit-api, conduit-web]
services:
  api:
    repo: conduit-api
    path: "."
    test: {tool: pytest, command: "python -m pytest tests --continue-on-collection-errors -o junit_family=xunit1", report: reports/unit-api.xml}
  web:
    repo: conduit-web
    path: "."
    depends_on: [api]
    test: {tool: vitest, command: "npm test", report: reports/unit-web.xml}
acceptance: {tool: pytest, command: "python -m pytest acceptance --continue-on-collection-errors -o junit_family=xunit1", report: reports/acceptance.xml}
deploy: {adapter: deploy/adapter.py, environments: [preview, test]}
budgets: {work_item_usd: 10, project_usd: 20}
paths: {human: []}
protected_rules: []
quarantine: []
nondeterministic_repeat: 3
"""
PKG = json.dumps({"name": "web", "scripts": {"test": "vitest run"}, "dependencies": {"react": "19.3.1"}}, indent=2) + "\n"
TASKS = "## conduit-api\n\n- [ ] 1.1 Sürümü döndür\n\n## conduit-web\n\n- [ ] 2.1 Footer'da göster\n"
DELTA = """\
## Purpose
Kullanıcı çalışan API sürümünü sayfanın altında görür; böylece hangi sürümün yayında olduğu bilinir.

## ADDED Requirements

### Requirement: Sürüm
Sistem sürümü göstermelidir (SHALL).

#### Scenario: AC-version-001 Footer
- **WHEN** ana sayfa açılır
- **THEN** footer sürümü gösterir
"""


def change_tree(wi: str = WI, tasks: str = TASKS) -> dict[str, str]:
    d = f"openspec/changes/{CH}"
    intent = INTENT.replace(WI, wi).replace("change_id: add-greeting", f"change_id: {CH}").replace("[demo]", "[conduit-api, conduit-web]")
    return {f"{d}/intent.yaml": intent, f"{d}/tasks.md": tasks, f"{d}/specs/version/spec.md": DELTA, f"{d}/proposal.md": PROPOSAL}


def policy() -> Policy:
    p = Policy()
    p.__dict__["projects"] = {"org": ORG, "projects": {"conduit": {"hub": "conduit-hub", "repos": ["conduit-api", "conduit-web"]}}}
    return p


# --- E4: Vitest ---------------------------------------------------------------------------------
def test_vitest_rule_reads_real_report():
    abort, outs = tests_red.parse_junit(Policy().tool("vitest"), DATA / "vitest.xml", set())
    got = {o.file.split("/")[-1] + ("" if o.name.startswith("(") else o.name[:12]): (o.cls, o.tags) for o in outs}
    assert abort is None
    assert got["zz1.test.tsx"] == ("valid_red", [])            # yazılmamış proje modülü
    assert got["zz3.test.tsx"][0] == "invalid_red"             # kurulu olmayan paket
    assert got["zz4.test.tsx"][0] == "invalid_red"             # sözdizimi hatası
    assert got["zz2.test.tsx[add-x#1.2] "] == ("valid_red", ["add-x#1.2"])
    assert got["zz2.test.tsx[add-x#1.3] "][0] == "invalid_red"   # skip
    assert got["zz2.test.tsx[add-x#1.4] "][0] == "green"
    assert got["App.test.tsxnavbar links"] == ("green", [])


def test_conduit_manifest_is_valid_and_repos_resolve():
    p = policy()
    assert factory_yaml.validate(yaml.safe_load(FY), p) == []
    assert p.hub_of("conduit-web") == "conduit-hub" and p.hub_of("baska") is None


# --- E1/E2: sıra ve intent-lint -------------------------------------------------------------------
def test_order_and_lint(tmp_path, monkeypatch):
    base = write(tmp_path / "base", {"factory.yaml": FY})
    good = write(tmp_path / "good", {"factory.yaml": FY, **change_tree()})
    assert pr_set(Change(good, CH), yaml.safe_load(FY)) == ["conduit-api", "conduit-web", "conduit-hub"]

    monkeypatch.setattr(intent_lint, "openspec_validate", lambda *a: (True, ""))   # burada yalnızca tasks.md'ye bakılır

    def failed(root):
        res = intent_lint.run(root, base, CH, f"wi/{WI}/spec", policy())
        return [i.message for i in res.failed if i.rule == "tasks-repos"]
    assert failed(good) == []
    swapped = "## conduit-web\n\n- [ ] 1.1 x\n\n## conduit-api\n\n- [ ] 1.1 y\n"
    msgs = " ".join(failed(write(tmp_path / "bad", {"factory.yaml": FY, **change_tree(tasks=swapped)})))
    assert "merge order" in msgs and "tekrarsız" in msgs


# --- E2/E3: gate-policy ----------------------------------------------------------------------------
def gate(tmp_path, repo: str, merged: set[str], acceptance: str | None = "success", creator=OPERATOR):
    hub = write(tmp_path / "hub", {"factory.yaml": FY, **change_tree()})
    path = {"conduit-api": "src/conduit/v.py", "conduit-web": "src/Footer.tsx", "conduit-hub": "acceptance/version/x.py"}[repo]
    role = "test-writer" if repo == "conduit-hub" else "coder"
    pr_dir = write(tmp_path / "pr", {path: "x\n"})
    pr = {"number": 5, "state": "open", "user": OPERATOR,
          "head": {"sha": "a" * 40, "ref": f"wi/{WI}/work", "repo": {"full_name": f"{ORG}/{repo}"}}, "base": {"ref": "main"}}
    f = {"filename": path, "status": "added", "patch": "+x"}
    commit = Commit("a" * 40, f"x\n\nFactory-Work-Item: {WI}\nFactory-Role: {role}\n", ["b" * 40], [f], OPERATOR)
    st = {c: {"state": "success", "creator": OPERATOR} for c in ("factory/verifier", "factory/code-reviewer")}
    if acceptance:
        st["acceptance"] = {"state": acceptance, "creator": creator}
    d = PRData(f"{ORG}/{repo}", 5, pr, [f], [commit], [], st, pr_dir, hub if repo == "conduit-hub" else write(tmp_path / "base", {"README.md": "x"}), "off")
    d.hub_dir = None if repo == "conduit-hub" else hub
    d.pr_merged = lambda r: r in merged
    return evaluate(d, policy())


def bad_rules(res):
    return {i.rule for i in res.failed}


def test_gate_provider_passes_consumer_waits(tmp_path):
    assert gate(tmp_path / "1", "conduit-api", set()).ok
    assert bad_rules(gate(tmp_path / "2", "conduit-web", set())) == {"merge-order"}
    assert gate(tmp_path / "3", "conduit-web", {"conduit-api"}).ok
    assert "merge-order" in bad_rules(gate(tmp_path / "4", "conduit-hub", {"conduit-api"}))


def test_gate_requires_joint_acceptance(tmp_path):
    assert bad_rules(gate(tmp_path / "1", "conduit-api", set(), acceptance=None)) == {"acceptance-result"}
    assert bad_rules(gate(tmp_path / "2", "conduit-api", set(), acceptance="failure")) == {"acceptance-result"}
    other = {"login": "x", "id": 1, "type": "User"}
    assert bad_rules(gate(tmp_path / "3", "conduit-api", set(), creator=other)) == {"acceptance-result"}


# --- uçtan uca akış ------------------------------------------------------------------------------
def git(*a, cwd=None):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Hub:
    """Bellekteki GitHub: PR, status, workflow koşusu. gate-policy'yi merge order'a göre taklit eder."""
    token = "x"

    def __init__(self, remotes: Path):
        self.remotes, self.prs, self.statuses, self.runs, self.log, self.n = remotes, {}, {}, [], [], 0
        self.fail_acceptance = 0
        self.gate_fails, self.comments = {}, {}   # repo → merge order'dan bağımsız düşen kural
        self.order = [API, WEB, HUB]

    def head(self, repo, ref):
        return git("rev-parse", ref, cwd=self.remotes / f"{repo}.git")

    def get(self, path, params=None, **kw):
        if "/actions/variables/" in path:
            return {"value": "off"}
        repo = "/".join(path.split("/")[1:3])
        if path.endswith("/actions/runs"):
            if params.get("head_sha"):
                return {"workflow_runs": [{"id": f"ci|{repo}|{params['head_sha']}", "name": "ci", "run_number": 1, "run_attempt": 1, "status": "completed", "conclusion": self.ci(repo, params["head_sha"])}]}
            return {"workflow_runs": self.runs}
        if "/pulls/" in path:
            return self.prs[repo][int(path.split("/")[-1])]
        if "/issues/" in path:
            return {"state": "open", "labels": [], "title": "Sürüm", "body": ""}
        raise AssertionError(path)

    def tree(self, repo, sha):
        return git("ls-tree", "-r", "--name-only", sha, cwd=self.remotes / f"{repo}.git").splitlines()

    def ci(self, repo, sha):
        files = self.tree(repo, sha)
        return "success" if (repo == HUB and len(self.order) > 1) or any("src/new" in f for f in files) else "failure"

    def paginate(self, path, params=None, **kw):
        if path.endswith("/statuses"):
            return self.statuses.get(path.split("/")[-2], [])
        if path.endswith("/comments"):
            return self.comments.get((path.split("/")[2], path.split("/")[-2]), [])
        return []

    def post(self, path, body=None, **kw):
        repo = "/".join(path.split("/")[1:3])
        if path.endswith("/pulls"):
            self.n += 1
            self.prs.setdefault(repo, {})[self.n] = {"number": self.n, "merged": False, "state": "open", "head": {"ref": body["head"]}}
            return {"number": self.n}
        if "/statuses/" in path:
            self.statuses.setdefault(path.split("/")[-1], []).insert(0, {**body, "created_at": "2099-01-01T00:00:00Z"})
        if path.endswith("acceptance.yml/dispatches"):
            i = body["inputs"]
            refs = json.loads(i["refs"])
            assert body["ref"] == f"wi/{self.wi}/work" and i["sha"] == self.head(HUB, body["ref"])
            assert refs["conduit-api"] == self.head(API, f"wi/{self.wi}/work") and refs["conduit-web"] == self.head(WEB, f"wi/{self.wi}/work")
            ok = all(self.ci(f"{ORG}/{r}", s) == "success" for r, s in refs.items())
            if ok and self.fail_acceptance:
                self.fail_acceptance, ok = self.fail_acceptance - 1, False
            self.runs.append({"id": f"acc|{ok}", "display_title": f"acceptance {i['work_item']} {i['run_key']}", "status": "completed", "conclusion": "success" if ok else "failure"})
            self.log.append(("acceptance", ok))
        if path.endswith("factory-checks.yml/dispatches"):
            pr = self.prs[repo][int(body["inputs"]["pr"])]
            order = self.order
            rules = ["merge-order"] if not all(any(p["merged"] for p in self.prs.get(r, {}).values()) for r in order[: order.index(repo)]) else []
            rules += [self.gate_fails[repo]] if repo in self.gate_fails else []
            ok = not rules
            sha = self.head(repo, pr["head"]["ref"])
            self.comments[(repo.split("/")[1], body["inputs"]["pr"])] = [{"id": 1, "user": OPERATOR, "body": "<!-- factory:gate-policy -->\n" + "\n".join(f"| ❌ | `{r}` | x | |" for r in rules) + f"\nhead `{sha[:7]}`"}]
            self.log.append(("gate", repo, ok))
            self.post(f"repos/{repo}/statuses/{self.head(repo, pr['head']['ref'])}", {"state": "success" if ok else "failure", "context": "gate-policy"})
        return {}

    def put(self, path, body=None):
        repo, n = "/".join(path.split("/")[1:3]), int(path.split("/")[-2])
        if self.prs[repo][n]["merged"]:
            raise GitHubError(405, "PUT", path, "merge edilmiş")
        self.prs[repo][n].update(merged=True, state="closed", merge_commit_sha="m" * 40)
        self.log.append(("merge", repo))
        return {"sha": "m" * 40}

    def delete(self, path, **kw):
        return None


def junit(path: Path, cases: list[tuple[str, str, str, bool]]) -> None:
    """(classname, ad, etiket, geçti)"""
    rows = "".join(f'<testcase classname="{c}" name="{n}"><properties><property name="wi" value="{t}"/></properties>' + ("" if ok else '<failure message="yok">yok</failure>') + "</testcase>" for c, n, t, ok in cases)
    path.write_text(f"<testsuites><testsuite>{rows}</testsuite></testsuites>", encoding="utf-8")


@pytest.fixture(autouse=True)
def fetch_once(monkeypatch):
    """Uzak repoya yalnızca orchestrator push eder ve push kendi branch'ini zaten fetch eder; yinelenen fetch atlanır (Windows'ta yavaş)."""
    real = Repo.sync
    monkeypatch.setattr(Repo, "sync", lambda self: None if (self.dir / ".git").is_dir() else real(self))


@pytest.fixture
def world(tmp_path, monkeypatch):
    remotes = tmp_path / "remotes"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{remotes.as_uri()}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")
    gh = Hub(remotes)
    o = Orchestrator(tmp_path / "home", policy(), gh)
    wi = o.store.create("conduit", HUB, 1, "sha")
    gh.wi = wi.id
    trees = {HUB: {"factory.yaml": FY, "conftest.py": "x\n", "deploy/adapter.py": "x\n", "docs/product/api.md": "API\n", **change_tree(wi.id)},
             API: {"README.md": "api\n", "src/conduit/app.py": "gizli\n"}, WEB: {"README.md": "web\n", "src/App.tsx": "x\n", "package.json": PKG, "package-lock.json": "eski\n"}}
    for full, files in trees.items():
        src = write(tmp_path / "src" / full.split("/")[1], files)
        git("init", "-q", "-b", "main", cwd=src)
        git("add", "-A", cwd=src)
        git("commit", "-q", "-m", "ilk", cwd=src)
        git("clone", "-q", "--bare", str(src), str(remotes / f"{full}.git"))
    seen = []

    def agent(ws, prompt, role, pol, home):
        repo = next(r for r in ("conduit-hub", "conduit-api", "conduit-web") if not (ws / "context" / r).exists())
        name = "coder" if prompt.startswith("# Rol: coder") else prompt.split("\n")[0].removeprefix("# Rol: ")
        seen.append((name, repo, sorted(p.relative_to(ws / "context").as_posix() for p in (ws / "context").rglob("*") if p.is_file())))
        new = {("test writer", "conduit-hub"): ("acceptance/version/test_version.py", 'def test_v(page): record_property("wi", "AC-version-001")\n'),
               ("test writer", "conduit-api"): ("tests/test_v.py", f'record_property("wi", "{CH}#1.1")\n'),
               ("test writer", "conduit-web"): ("tests/Footer.test.tsx", f"test('[{CH}#2.1] footer', () => {{}});\n"),
               ("coder", "conduit-api"): ("src/new.py", "1\n"), ("coder", "conduit-web"): ("src/new.tsx", "1\n")}.get((name, repo))
        if new and not (name == "coder" and "Geri bildirim" in prompt.split("# Bu session'ın görevi")[1] and repo == "conduit-web"):
            f = ws / "repo" / new[0]
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text((f.read_text(encoding="utf-8") if f.is_file() else "") + new[1], encoding="utf-8")
        (ws / "outbox" / "request.json").write_text('{"type": "done"}', encoding="utf-8")
        if name in ("verifier", "code reviewer"):
            (ws / "outbox" / "verdict.json").write_text(json.dumps({"schema": "factory/review-findings@1", "verdict": "pass", "summary": "ok", "findings": []}), encoding="utf-8")
        return {"total_cost_usd": 0.1, "num_turns": 1}
    monkeypatch.setattr(sessions, "run_agent", agent)

    def reports(repo, run_id, dest, name="factory-reports"):
        kind, *rest = run_id.split("|")
        if kind == "acc":
            junit(dest / "acceptance.xml", [("acceptance.version.test_version", "test_v", "AC-version-001", rest[0] == "True")])
            (dest / "ci-summary.json").write_text(json.dumps({"preview": {"health": True}, "acceptance": {"flaky": []}}), encoding="utf-8")
        else:
            ok = gh.ci(*rest) == "success"
            if rest[0] == API:
                junit(dest / "unit-api.xml", [("tests.test_v", "test_v", f"{CH}#1.1", ok)])
            else:
                junit(dest / "unit-web.xml", [("tests/Footer.test.tsx", f"[{CH}#2.1] footer", "", ok)])
        return True
    monkeypatch.setattr(o, "reports", reports)
    wi.data.update(change_id=CH, spec_pr=99)
    o.store.transition(wi, "tests_red")
    return o, gh, wi, seen


def drive(o, wi, until, limit=40):
    for _ in range(limit):
        wi = o.store.get(wi.id)
        if wi.state in until:
            return wi
        o.advance(wi)
    raise AssertionError(f"{wi} {until} state'ine gelmedi; {o.store.audit_rows(wi.id)[-3:]}")


@pytest.mark.parametrize("width", [1, 3])
def test_pr_set_end_to_end(world, width):
    o, gh, wi, seen = world
    o.policy.limits["session"]["parallel"] = width
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert [x[1] for x in gh.log if x[0] == "merge"] == [API, WEB, HUB]
    assert [x for x in gh.log if x[0] == "gate"] == [
        ("gate", API, True), ("gate", WEB, False), ("gate", HUB, False),   # set'in tamamı ilk merge'den önce denetlenir
        ("gate", WEB, True), ("gate", HUB, True)]
    ran = [(r, n) for r, n, _ in seen]
    steps = [[("test writer", "conduit-api"), ("test writer", "conduit-web"), ("test writer", "conduit-hub")],
             [("coder", "conduit-api"), ("coder", "conduit-web")], [("verifier", "conduit-hub"), ("code reviewer", "conduit-hub")]]
    if width == 1:
        assert ran == sum(steps, [])
    else:   # adımlar sırayla, adımın içindeki session'lar aynı anda
        assert [sorted(ran[:3]), sorted(ran[3:5]), sorted(ran[5:])] == [sorted(x) for x in steps]
    # yazan roller öteki repoların yalnızca interface dosyalarını görür; verifier kodu görmez, code reviewer görür
    web_coder = next(c for r, n, c in seen if (r, n) == ("coder", "conduit-web"))
    assert "conduit-api/README.md" in web_coder and not any(p.startswith("conduit-api/src") for p in web_coder)
    assert f"conduit-hub/openspec/changes/{CH}/tasks.md" in web_coder
    verifier, reviewer = (next(c for r, _, c in seen if r == x) for x in ("verifier", "code reviewer"))
    assert "conduit-api/tests/test_v.py" in verifier and not any("/src/" in p for p in verifier)
    assert "conduit-web/src/new.tsx" in reviewer
    for full in (API, WEB, HUB):
        sha = o.pr_field(wi, full, "work_head")
        latest = {s["context"]: s["state"] for s in reversed(gh.statuses[sha])}
        assert latest["acceptance"] == latest["factory/verifier"] == "success"


def test_failed_acceptance_returns_to_coders_and_unchanged_repo_is_ok(world):
    o, gh, wi, seen = world
    gh.fail_acceptance = 1
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert sorted(n for r, n, _ in seen if r == "coder") == ["conduit-api"] * 2 + ["conduit-web"] * 2   # web ikinci turda dosya değiştirmedi
    assert wi.data["rounds"]["build"] == 1


def test_partly_merged_set_resumes_with_next_pr(world):
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    while not any(p["merged"] for p in gh.prs[API].values()):
        o.advance(wi)
        wi = o.store.get(wi.id)
    o.park(wi, "deneme")
    o.store.transition(wi, "verify", "", "resume")
    before = len(seen)
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test" and len(seen) == before   # yeni session koşmaz
    assert [x[1] for x in gh.log if x[0] == "merge"] == [API, WEB, HUB]


# --- aynı anda iki iş: merge'den önce güncel main -----------------------------------------------------
def advance_main(o, tmp_path, full: str, files: dict[str, str]) -> None:
    """Başka bir iş main'e girer (uzak repoda) ve orchestrator bunu fetch eder."""
    src = write(tmp_path / "src" / full.split("/")[1], files)
    git("add", "-A", cwd=src)
    git("commit", "-q", "-m", "başka iş", cwd=src)
    git("push", "-q", str(tmp_path / "remotes" / f"{full}.git"), "main", cwd=src)
    o.repo(full).git("fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")


def test_policy_pin_or_document_on_main_does_not_restart_the_job(world, tmp_path):
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    advance_main(o, tmp_path, API, {".github/workflows/factory-checks.yml": "pin\n", "docs/x.md": "x\n"})
    assert o.refresh(wi) is False
    advance_main(o, tmp_path, API, {"src/other.py": "2\n"})
    assert o.refresh(wi) is True


def test_moved_main_is_merged_in_and_retested_without_new_review(world, tmp_path):
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    while wi.step != "gate":
        o.advance(wi)
        wi = o.store.get(wi.id)
    sessions_before, old = len(seen), o.pr_field(wi, API, "work_head")
    advance_main(o, tmp_path, API, {"src/other.py": "2\n"})
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    head = o.pr_field(wi, API, "work_head")
    assert head != old and {"src/other.py", "src/new.py"} <= set(gh.tree(API, head))
    assert len(seen) == sessions_before                                        # değişiklik aynı: reviewer'lar yeniden koşmaz
    assert [x for x in gh.log if x[0] == "acceptance"][-1] == ("acceptance", True) and len(gh.runs) == 3   # kırmızı, yeşil, birleşik yeşil
    events = [r["event"] for r in o.store.audit_rows(wi.id, 500)]
    assert events.count("branch.refreshed") == events.count("verdict.carried") == 1


def test_conflict_with_main_goes_to_coder_and_is_reviewed_again(world, tmp_path):
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    advance_main(o, tmp_path, API, {"src/new.py": "başka\n"})
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert (wi.state, wi.step, wi.data["todo"]) == ("build", "", [API]) and "src/new.py" in wi.data["feedback"]
    assert wi.data["merging_main"] and o.near(wi) == 0      # conflict çözülürken merge sırasındaki yerini korur (conduit-hub#530)
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test" and "merging_main" not in wi.data, wi.parked_reason
    assert [n for r, n, _ in seen if r == "coder"] .count("conduit-api") == 2


def test_test_conflict_goes_to_test_writer_and_spec_only_change_is_ignored(world, tmp_path):
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    advance_main(o, tmp_path, HUB, {"openspec/changes/baska/proposal.md": "x\n"})
    assert o.refresh(wi) is False
    advance_main(o, tmp_path, API, {"tests/test_v.py": "başka\n", "src/new.py": "başka\n"})
    assert o.refresh(wi) is True
    assert (wi.state, wi.step, wi.data["todo"]) == ("verify", "test_fix", [API]) and "tests/test_v.py" in wi.data["feedback"] and "src/new.py" not in wi.data["feedback"].split("Conflict")[1]
    assert wi.data["after_tests"]["todo"] == [API] and "src/new.py" in wi.data["after_tests"]["feedback"]


def test_conflict_no_agent_may_write_still_parks(world, tmp_path):
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    repo, head = o.repo(API), o.pr_field(wi, API, "work_head")
    real = repo.merge_base_into
    repo.merge_base_into = lambda *a, **k: (None, ["factory.yaml"])
    advance_main(o, tmp_path, API, {"src/other.py": "2\n"})
    assert o.refresh(wi) is True and wi.state == "parked" and "factory.yaml" in wi.parked_reason and gh.head(API, f"wi/{wi.id}/work") == head
    repo.merge_base_into = real


def idle_coders(monkeypatch) -> list[str]:
    """Geri bildirim alan coder dosya değiştirmez ve nedenini yazar. Görev metinlerini döndürür."""
    real, tasks = sessions.run_agent, []

    def agent(ws, prompt, role, pol, home):
        task = prompt.split("# Bu session'ın görevi")[1]
        if prompt.startswith("# Rol: coder") and "Geri bildirim" in task:
            (ws / "outbox" / "request.json").write_text('{"type": "done", "summary": "kodda sorun yok, zamanlama olabilir"}', encoding="utf-8")
            return {"total_cost_usd": 0.1, "num_turns": 1}
        if prompt.startswith("# Rol: test writer"):
            tasks.append(task)
        return real(ws, prompt, role, pol, home)
    monkeypatch.setattr(sessions, "run_agent", agent)
    return tasks


def test_red_that_is_not_in_the_code_is_retried_once(world, monkeypatch):
    o, gh, wi, seen = world
    idle_coders(monkeypatch)
    gh.fail_acceptance = 1
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    rows = [r["detail"] for r in o.store.audit_rows(wi.id, 500) if r["event"] == "code.unchanged"]
    assert len(rows) == 1 and all("zamanlama" in n for n in rows[0]["notes"]) and "no_change" not in wi.data


def test_resume_in_build_keeps_only_code_repos(world, monkeypatch):
    o, gh, wi, seen = world
    monkeypatch.setattr(o, "code_repos", lambda w: [API, WEB])
    wi.data["todo"] = [HUB]
    assert o.resume_step(wi, "build") == "" and wi.data["todo"] == []       # boş liste: bütün kod repoları
    wi.data["todo"] = [WEB]
    assert o.resume_step(wi, "build") == "" and wi.data["todo"] == [WEB]    # API bitmişti


@pytest.mark.parametrize("written,step", [([HUB, API, WEB], "ci"), ([HUB, API], ""), ([], "")])
def test_resume_in_tests_red_measures_first_when_all_tests_are_written(world, monkeypatch, written, step):
    o, gh, wi, seen = world
    wi.data["pr_set"] = [HUB, API, WEB] if written else []
    monkeypatch.setattr(o, "pr_field", lambda w, r, k: "a" * 40 if r in written else None)
    assert o.resume_step(wi, "tests_red") == step


@pytest.mark.parametrize("values,state,accepted", [
    ({HUB: "green", API: "valid_red", WEB: "valid_red"}, "build", [HUB]),      # korunan davranışın acceptance test'i
    ({HUB: "green", API: "green", WEB: "green"}, "tests_red", []),             # işin hiç kırmızı testi yok
    ({HUB: "no_tests", API: "valid_red", WEB: "valid_red"}, "tests_red", []),  # eksik test kabul edilmez
    ({HUB: "invalid_red", API: "valid_red", WEB: "green"}, "tests_red", [WEB]),
])
def test_red_is_required_once_per_work_item(world, monkeypatch, values, state, accepted):
    o, gh, wi, seen = world
    wi.step = "ci"
    heads = {r: f"{i}" * 40 for i, r in enumerate(values)}
    said = []
    monkeypatch.setattr(o, "results", lambda *a: {r: (None, None) for r in values})
    monkeypatch.setattr(o, "classify_repo", lambda w, r, d, fy: {"value": values[r], "reason": "", "tests": []})
    monkeypatch.setattr(o, "pr_field", lambda w, r, k: heads[r])
    monkeypatch.setattr(o, "digest", lambda *a: "")
    monkeypatch.setattr(o, "set_status", lambda r, sha, ctx, ok, d, role=None: said.append((r, sha, ctx, ok)))
    wi.data.update(work_head=heads[HUB], todo=[HUB])   # önceki tur hub'ı geri çevirmişti
    o.s_tests_red(wi, {})
    got = o.store.get(wi.id)
    assert (got.state, got.step) == (state, "")
    assert said == [(r, heads[r], "tests-red", True) for r in accepted]
    assert (state != "build" or "todo" not in got.data) and got.data.get("todo", []) == ([] if state == "build" else [r for r in values if values[r] != "valid_red" and r not in accepted])


def test_repeated_red_goes_to_test_writer_with_the_coders_reasons(world, monkeypatch):
    o, gh, wi, seen = world
    tasks = idle_coders(monkeypatch)
    gh.fail_acceptance = 2
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert "zamanlama olabilir" in tasks[-1] and "nedenin kodda olmadığını" in tasks[-1]


@pytest.mark.parametrize("stays_red", [False, True])
def test_flaky_unit_test_of_a_service_is_rerun_in_its_own_repo(world, monkeypatch, stays_red):
    """conduit-hub#376: coder iki kez "CI yeniden koşulmalı" dedi; yalnızca acceptance yinelendi, servisin eski kırmızı sonucu okundu ve iş park edildi."""
    o, gh, wi, seen = world
    idle_coders(monkeypatch)
    wi = drive(o, wi, {"build"})
    while wi.step != "ci":
        o.advance(wi)
        wi = o.store.get(wi.id)
    ci, post, head, reruns = gh.ci, gh.post, o.pr_field(wi, API, "work_head"), []
    monkeypatch.setattr(gh, "ci", lambda repo, sha: "failure" if (repo, sha) == (API, head) and (stays_red or not reruns) else ci(repo, sha))
    monkeypatch.setattr(gh, "post", lambda path, body=None, **kw: reruns.append(path) if path.endswith("/rerun-failed-jobs") else post(path, body, **kw))
    if stays_red:
        while wi.step != "test_fix":
            assert wi.state in ("build", "verify"), wi.parked_reason
            o.advance(wi)
            wi = o.store.get(wi.id)
        assert wi.data["todo"] == [API] and "zamanlama olabilir" in wi.data["feedback"]     # testi yazabilen repo, hub değil
    else:
        wi = drive(o, wi, {"merged_test", "parked"})
        assert wi.state == "merged_test", wi.parked_reason
    assert len(reruns) == 1 and API in reruns[0]


def test_coder_is_told_what_entered_main_when_ci_is_red(world, tmp_path):
    o, gh, wi, seen = world
    wi = drive(o, wi, {"build"})
    while wi.step != "ci":
        o.advance(wi)
        wi = o.store.get(wi.id)
    gh.fail_acceptance, before = 1, len(seen)
    o.advance(wi)                                       # koşu istendi
    advance_main(o, tmp_path, HUB, {"acceptance/baska/test_baska.py": "x\n"})
    o.advance(o.store.get(wi.id))
    wi = o.store.get(wi.id)
    assert (wi.state, wi.step, len(seen)) == ("build", "", before) and wi.data["rounds"] == {"build": 1}
    assert "acceptance/baska/test_baska.py" in wi.data["feedback"]      # PR'ın koşusu main ile birleşik hâli sınar: neden bu olabilir


def test_resume_after_build_loop_retests_before_coding(world):
    o, gh, wi, seen = world
    assert o.resume_step(wi, "build") == ""            # kod hiç yazılmamış
    gh.fail_acceptance = 1
    wi = drive(o, wi, {"build"})
    while "only_acceptance" not in wi.data:
        o.advance(wi)
        wi = o.store.get(wi.id)
    assert wi.data["only_acceptance"] is True and o.resume_step(wi, "build") == "ci"


def ask_once(monkeypatch, role: str, repo: str):
    """Rol o repoda ilk kez koşarken onaylı spec'in çeliştiğini bildirir; sonraki session'lar olağan sürer."""
    real, asked, prompts = sessions.run_agent, [], []

    def agent(ws, prompt, r, pol, home):
        out = real(ws, prompt, r, pol, home)
        if prompt.startswith(f"# Rol: {role}") and not (ws / "context" / repo).exists():
            prompts.append(prompt)
            if not asked:
                asked.append(1)
                (ws / "outbox" / "request.json").write_text(json.dumps({"type": "example_change", "scenario": "AC-version-001", "reason": "main'de sayfa boyutu 10 oldu"}), encoding="utf-8")
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    return prompts


@pytest.mark.parametrize("role,repo,back", [("coder", "conduit-web", ("verify", "test_fix")), ("test writer", "conduit-hub", ("tests_red", ""))])
def test_contradiction_in_approved_spec_reopens_it_and_work_goes_on(world, tmp_path, monkeypatch, role, repo, back):
    """conduit-hub#76: onaylı spec 20'lik sayfa varsayıyordu, main'e giren iş 10 yaptı."""
    o, gh, wi, seen = world
    prompts = ask_once(monkeypatch, role, repo)
    wi = drive(o, wi, {"intent"})
    assert wi.data["spec_pr"] is None and "sayfa boyutu 10" in wi.data["feedback"] and wi.data["amend"]["pr"] == 99
    advance_main(o, tmp_path, HUB, {f"openspec/changes/{CH}/specs/version/spec.md": DELTA.replace("footer sürümü gösterir", "footer sürümü 10 karakterle gösterir")})
    wi.data["spec_pr"] = 98   # intent agent'ın düzeltmesi onaylandı ve merge oldu
    before = len(seen)
    o.amended(wi)
    assert (wi.state, wi.step) == back
    if back[0] == "verify":
        assert "10 karakterle" in git("show", f"{wi.data['work_head']}:openspec/changes/{CH}/specs/version/spec.md", cwd=gh.remotes / f"{HUB}.git")
    wi = drive(o, wi, {"merged_test"})
    assert {"spec_amended", "amend", "after_tests"}.isdisjoint(wi.data) and [n for n, *_ in seen[before:]].count("test writer") == 3
    assert len(events_of(o, wi, "spec.amended")) == 1


def test_written_code_is_measured_again_before_the_coder_after_an_amendment(world, tmp_path):
    """conduit-hub#76: testler düzeldi, coder eski koşunun raporuyla üç kez boşa çağrıldı."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    wi.state, wi.step = "build", ""
    wi.data.update(todo=["tezgah-ai/conduit-web"], feedback="eski rapor", amend={"from": "build", "why": "w", "pr": 99, "after": {"todo": ["tezgah-ai/conduit-web"], "feedback": "eski rapor"}}, spec_pr=98)
    advance_main(o, tmp_path, HUB, {f"openspec/changes/{CH}/specs/version/spec.md": DELTA.replace("footer sürümü gösterir", "footer sürümü 10 karakterle gösterir")})
    before = len(seen)
    o.amended(wi)
    wi = drive(o, wi, {"build"})
    assert (wi.step, wi.data["todo"], wi.data["feedback"]) == ("ci", [], "") and "coder" not in [n for n, *_ in seen[before:]]


def test_revision_before_the_first_test_still_gets_tests_in_every_repo(world):
    """conduit-hub#375: `/revise` PR set kurulmadan geldi; yalnızca hub'ın testleri yazıldı ve iş olmayan bir commit'i arayıp durdu."""
    o, gh, wi, seen = world
    assert wi.state == "tests_red" and "pr_set" not in wi.data
    wi.data.update(amend={"from": "tests_red", "why": "w", "pr": 99, "after": {}, "new": True}, spec_pr=98)
    o.amended(wi)
    wi = drive(o, wi, {"build"})
    assert all(o.pr_field(wi, r, "work_head") for r in (API, WEB, HUB)) and [n for n, *_ in seen].count("test writer") == 3


def test_amended_spec_in_tests_red_takes_main_before_the_tests_are_rewritten(world, tmp_path):
    """conduit-hub#604: branch, biten işten önce açılmıştı; coder o işin kodunu bulamadı ve iş park edildi."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"build"})
    o.store.transition(wi, "tests_red", "")
    wi.data.update(amend={"from": "tests_red", "why": "w", "pr": 99, "after": None, "new": True}, spec_pr=98)
    advance_main(o, tmp_path, HUB, {f"openspec/changes/{CH}/specs/version/spec.md": DELTA.replace("footer sürümü gösterir", "footer sürümü 10 karakterle gösterir")})
    advance_main(o, tmp_path, API, {"src/history.py": "2\n"})
    before = len(seen)
    o.amended(wi)
    wi = o.store.get(wi.id)
    assert (wi.state, wi.step) == ("tests_red", "")
    o.advance(wi)
    wi = o.store.get(wi.id)
    head = o.pr_field(wi, API, "work_head")
    assert "src/history.py" in gh.tree(API, head) and "tests/test_v.py" in gh.tree(API, head)
    rows = [r for r in o.store.audit_rows(wi.id) if r["event"] == "branch.refreshed"]
    assert len(rows) == 1 and len(seen) > before
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason


def test_first_tests_do_not_look_for_a_branch(world, monkeypatch):
    o, gh, wi, seen = world
    monkeypatch.setattr(o, "behind", lambda *a: (_ for _ in ()).throw(AssertionError("branch henüz yok")))
    assert o.tests_take_main(wi) is False


def test_code_repos_take_main_before_ci_after_an_amendment(world, tmp_path):
    """conduit-hub#188: hub biten işin testlerini aldı, web kodunu almadı; koşu 13 dakika boşa kırmızı koştu."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    wi.data.update(amend={"from": "verify", "why": "w", "pr": 99, "after": None}, spec_pr=98)
    advance_main(o, tmp_path, HUB, {f"openspec/changes/{CH}/specs/version/spec.md": DELTA.replace("footer sürümü gösterir", "footer sürümü 10 karakterle gösterir")})
    advance_main(o, tmp_path, API, {"src/other.py": "2\n"})
    runs = len([x for x in gh.log if x[0] == "acceptance"])
    o.amended(wi)
    wi = drive(o, wi, {"build"})
    assert wi.step == "ci" and wi.data["hub_ahead"]
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert "src/other.py" in gh.tree(API, o.pr_field(wi, API, "work_head"))
    assert len([x for x in gh.log if x[0] == "acceptance"]) == runs   # eski kodla koşu başlatılmadı
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test" and "hub_ahead" not in wi.data, wi.parked_reason


@pytest.mark.parametrize("new,moved", [(True, True), (True, False), (False, True)])
def test_new_behavior_in_an_amended_spec_goes_to_the_coder_before_ci(world, tmp_path, monkeypatch, new, moved):
    """conduit-hub#213: biten işin alanı spec'e ve teste girdi, kodu yoktu; düşeceği belli iki koşuya 17 dakika gitti."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    real, tasks = sessions.run_agent, []

    def agent(ws, prompt, r, pol, home):
        if prompt.startswith("# Rol: test writer") and not moved:   # testler yeni metne zaten uyuyor
            (ws / "outbox" / "request.json").write_text(json.dumps({"type": "done", "summary": "uyuyor"}), encoding="utf-8")
            return {"is_error": False, "total_cost_usd": 0, "num_turns": 1}
        out = real(ws, prompt, r, pol, home)
        if prompt.startswith("# Rol: test writer") and (ws / "repo" / "acceptance").is_dir():
            (ws / "repo" / "acceptance" / "version" / "test_version.py").write_text('def test_v(page): record_property("wi", "AC-version-001")  # yeni\n', encoding="utf-8")
        elif prompt.startswith("# Rol: coder"):
            tasks.append(prompt)
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    wi.data.update(amend={"from": "verify", "why": "parentId de olmalı", "pr": 99, "after": None, "new": new}, spec_pr=98)
    advance_main(o, tmp_path, HUB, {f"openspec/changes/{CH}/specs/version/spec.md": DELTA.replace("footer sürümü gösterir", "footer sürümü 10 karakterle gösterir")})
    o.amended(wi)
    runs = len([x for x in gh.log if x[0] == "acceptance"])
    for _ in range(12):
        if tasks or len([x for x in gh.log if x[0] == "acceptance"]) > runs:
            break
        o.advance(o.store.get(wi.id))
    assert bool(tasks) == (new and moved)
    if tasks:
        assert "parentId de olmalı" in tasks[0] and len([x for x in gh.log if x[0] == "acceptance"]) == runs
    wi = drive(o, o.store.get(wi.id), {"merged_test", "parked"})
    assert wi.state == "merged_test" and {"coder_first", "tests_moved", "spec_amended"}.isdisjoint(wi.data), wi.parked_reason


def events_of(o, wi, name):
    return [r for r in o.store.audit_rows(wi.id) if r["event"] == name]


def test_endless_spec_fixes_park(world, monkeypatch):
    o, gh, wi, seen = world
    wi.data["rounds"] = {"spec_fix": o.policy.limits["rounds"]["spec_fix"]}
    o.store.save(wi)
    ask_once(monkeypatch, "coder", "conduit-api")
    wi = drive(o, wi, {"parked"})
    assert "sayfa boyutu 10" in wi.parked_reason and "rounds.spec_fix" in wi.parked_reason


def test_preview_that_never_started_is_rerun_without_a_coder(world, monkeypatch):
    o, gh, wi, seen = world
    wi = drive(o, wi, {"build"})
    real, down = o.reports, [1]

    def reports(repo, run_id, dest, name="factory-reports"):
        if run_id.startswith("acc") and gh.log[-1] == ("acceptance", False) and down:
            down.pop()
            return False   # koşu raporlardan önce düştü
        return real(repo, run_id, dest, name)
    monkeypatch.setattr(o, "reports", reports)
    gh.fail_acceptance = 1
    wi = drive(o, wi, {"verify"})
    assert [n for n, *_ in seen].count("coder") == 2 and len(events_of(o, wi, "acceptance.rerun")) == 1


def test_problem_in_the_last_pr_stops_the_set_before_the_first_merge(world):
    """conduit-hub#97: web merge oldu, sonra hub'ın gate-policy'si düştü ve set yarım kaldı."""
    o, gh, wi, seen = world
    gh.gate_fails[HUB] = "acceptance-coverage"
    wi = drive(o, wi, {"parked", "merged_test"})
    assert wi.state == "parked" and "acceptance-coverage" in wi.parked_reason and not [x for x in gh.log if x[0] == "merge"]
    gh.gate_fails.clear()
    o.store.transition(wi, "verify", o.resume_step(wi, "verify"), "resume")
    wi = drive(o, wi, {"merged_test"})
    assert [x[1] for x in gh.log if x[0] == "merge"] == [API, WEB, HUB]


def test_half_merged_set_is_not_pulled_in(world, tmp_path):
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    other = o.store.create("conduit", HUB, 2, "sha")
    other.data.update(pr_set=[API, WEB, HUB], prs={API: {"merge_sha": "m"}, WEB: {}})
    o.store.transition(other, "verify", "gate")
    advance_main(o, tmp_path, API, {"src/other.py": "2\n"})
    head = o.pr_field(wi, API, "work_head")
    assert o.refresh(wi) is True and o.pr_field(wi, API, "work_head") == head and wi.state == "verify"


def test_only_one_pr_set_merges_at_a_time(world):
    o, gh, wi, seen = world
    other = o.store.create("conduit", HUB, 2, "sha")
    other.data.update(pr_set=[API, WEB, HUB], prs={API: {"merge_sha": "m"}, WEB: {}})
    o.store.transition(other, "verify", "gate")
    assert o.others_merging(wi) is True
    o.store.transition(other, "parked")
    assert o.others_merging(wi) is False


# --- E8 ----------------------------------------------------------------------------------------
def test_project_budget_stops_new_work_only(world):
    o, gh, wi, seen = world
    wi.cost_usd = 20.5
    o.store.save(wi)
    new = o.store.create("conduit", HUB, 2, "sha")
    o.advance(new)
    assert new.state == "parked" and "proje bütçesi doldu" in new.parked_reason and seen == []
    wi.cost_usd = 5   # başlamış iş sürer; sınırın altında yeni iş de başlar
    o.store.save(wi)
    assert o.store.project_cost("conduit") < 20


# --- tek repolu iş aynı yoldan, bugünkü davranışla geçer --------------------------------------------------
def test_single_repo_flow_is_unchanged(tmp_path, monkeypatch):
    remotes = tmp_path / "remotes"
    for v in [("GIT_CONFIG_COUNT", "1"), ("GIT_CONFIG_KEY_0", f"url.{remotes.as_uri()}/.insteadOf"), ("GIT_CONFIG_VALUE_0", "https://github.com/")]:
        monkeypatch.setenv(*v)
    gh = Hub(remotes)
    demo = f"{ORG}/demo"
    gh.order = [demo]
    p = policy()
    p.__dict__["projects"] = {"org": ORG, "projects": {"demo": {"hub": "demo"}}}
    o = Orchestrator(tmp_path / "home", p, gh)
    wi = o.store.create("demo", demo, 1, "sha")
    src = write(tmp_path / "src", {"factory.yaml": helpers.FACTORY_YAML, "services/api/src/app/server.py": "x\n",
                                   **{k: v.replace(WI, wi.id) for k, v in helpers.change_files().items()}})
    git("init", "-q", "-b", "main", cwd=src)
    git("add", "-A", cwd=src)
    git("commit", "-q", "-m", "ilk", cwd=src)
    git("clone", "-q", "--bare", str(src), str(remotes / f"{demo}.git"))
    seen = []

    def agent(ws, prompt, role, pol, home):
        name = prompt.split("\n")[0].removeprefix("# Rol: ")
        seen.append((name, (ws / "context").exists(), "Multi-repo\n" in prompt))
        new = {"test writer": ("acceptance/greeting/test_greeting.py", 'record_property("wi", "AC-greeting-001")\n'), "coder": ("services/api/src/new.py", "1\n")}.get(name)
        if new:
            f = ws / "repo" / new[0]
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(new[1], encoding="utf-8")
        (ws / "outbox" / "request.json").write_text('{"type": "done"}', encoding="utf-8")
        if name in ("verifier", "code reviewer"):
            (ws / "outbox" / "verdict.json").write_text(json.dumps({"schema": "factory/review-findings@1", "verdict": "pass", "summary": "ok", "findings": []}), encoding="utf-8")
        return {"total_cost_usd": 0.1, "num_turns": 1}
    monkeypatch.setattr(sessions, "run_agent", agent)

    def reports(repo, run_id, dest, name="factory-reports"):
        ok = gh.ci(*run_id.split("|")[1:]) == "success"
        junit(dest / "acceptance.xml", [("acceptance.greeting.test_greeting", "t", "AC-greeting-001", ok)])
        junit(dest / "unit-api.xml", [])
        (dest / "ci-summary.json").write_text(json.dumps({"preview": {"health": True}, "acceptance": {"flaky": []}}), encoding="utf-8")
        return True
    monkeypatch.setattr(o, "reports", reports)
    wi.data.update(change_id=helpers.CHANGE, spec_pr=99)
    o.store.transition(wi, "tests_red")
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert sorted(seen) == sorted((r, False, False) for r in ("test writer", "coder", "verifier", "code reviewer"))   # reviewer'lar yan yana koşar, sıraları değişir
    assert gh.log == [("gate", demo, True), ("merge", demo)] and "prs" not in wi.data   # acceptance workflow'u istenmez
    assert not any(s["context"] == "acceptance" for ss in gh.statuses.values() for s in ss)


def test_unreachable_project_does_not_stop_others(tmp_path, monkeypatch):
    class GH(Hub):
        def paginate(self, path, params=None, **kw):
            if path.startswith(f"repos/{HUB}/"):
                raise GitHubError(404, "GET", path, "Not Found")
            if path.endswith("/issues"):
                return [{"number": 7, "user": OPERATOR, "title": "t"}]
            return []
    p = policy()
    p.__dict__["projects"]["projects"]["demo"] = {"hub": "demo"}
    o = Orchestrator(tmp_path, p, GH(tmp_path))
    o.discover()
    o.discover()
    assert o.store.by_issue(f"{ORG}/demo", 7) and [r["event"] for r in o.store.audit_rows()].count("error") == 1


def test_ci_runner_leaves_service_repo_tests_to_their_ci(monkeypatch, tmp_path):
    from checks import ci_runner
    ran = []
    monkeypatch.setattr(ci_runner, "sh", lambda c, env=None: ran.append(c) or 0)
    monkeypatch.setattr(ci_runner, "adapter", lambda fy, step, *a: {"ok": True, "url": "http://x"})
    s = ci_runner.run_ci(yaml.safe_load(FY), WI, "a" * 40, tmp_path, "")
    assert s["ok"] and s["unit"] == {} and len(ran) == 1 and "acceptance" in ran[0]


HUMAN = {"login": "sahinaksoy", "id": 34480726, "type": "User"}


def say(gh, monkeypatch, *bodies):
    rows = [{"id": 100 + i, "body": b, "user": HUMAN, "created_at": f"2099-01-01T00:00:0{i}Z"} for i, b in enumerate(bodies)]
    real = Hub.paginate
    monkeypatch.setattr(gh, "paginate", lambda path, params=None, **kw: rows if path.endswith("/issues/1/comments") else real(gh, path, params, **kw))
    return rows


def test_plain_comment_after_approval_is_answered_once_and_revise_reopens_the_spec(world, tmp_path, monkeypatch):
    """factory-drill-fixture#229: onaydan sonra yazılan istek sessizce düşüyordu."""
    o, gh, wi, seen = world
    said = []
    monkeypatch.setattr(o, "comment", lambda repo, n, body: said.append(body))
    wi.data["read_upto"] = 0
    o.store.save(wi)
    wi = drive(o, wi, {"verify"})
    rows = say(gh, monkeypatch, "Bir de sürümün tarihi görünsün.")
    assert o.late_comments(wi) is False and o.late_comments(wi) is False
    assert len([b for b in said if "yalnızca `/revise`" in b]) == 1 and wi.state == "verify"
    rows.append({"id": 200, "body": "/revise", "user": HUMAN, "created_at": "2099-01-02T00:00:00Z"})
    o.advance(wi)
    assert wi.data["spec_seen"] == "2099-01-02T00:00:00Z"   # düzeltilen spec onaya gelince aynı `/revise` ikinci kez işlenmez
    assert wi.state == "intent" and "insan şunu istedi" in wi.data["feedback"] and wi.data["amend"]["pr"] == 99
    advance_main(o, tmp_path, HUB, {f"openspec/changes/{CH}/specs/version/spec.md": DELTA.replace("footer sürümü gösterir", "footer sürümü ve tarihi gösterir")})
    wi.data["spec_pr"] = 98
    o.amended(wi)
    wi = drive(o, wi, {"merged_test"})
    assert len(events_of(o, wi, "spec.amended")) == 1


def test_cancelled_job_cleans_up_after_itself(world, monkeypatch):
    o, gh, wi, seen = world
    monkeypatch.setattr(gh, "patch", lambda path, body=None, **kw: gh.prs["/".join(path.split("/")[1:3])][int(path.split("/")[-1])].update(body), raising=False)
    wi = drive(o, wi, {"verify"})
    opened = {full: dict(p) for full, p in gh.prs.items()}
    o.cancel(wi, "issue kapatıldı")
    monkeypatch.setattr(o, "checks_green", lambda repo, sha: True)
    gh.order = [HUB]
    for _ in range(6):
        if wi.step:
            o.advance(wi)
    assert (wi.state, wi.step) == ("cancelled", "") and all(gh.prs[f][n]["state"] == "closed" for f, p in opened.items() for n in p)
    assert not [f for f in gh.tree(HUB, f"wi/{wi.id}/archive") if f.startswith(f"openspec/changes/{CH}/")]
    assert ("merge", HUB) in gh.log and o.store.all(active_only=True) == []


@pytest.mark.parametrize("accepted", [True, False])
def test_coders_test_change_request_goes_to_the_test_writer(world, monkeypatch, accepted):
    """conduit-hub#132: eski bir unit test cevabın alanlarını birebir karşılaştırıyordu; iş park edilmişti."""
    o, gh, wi, seen = world
    real, asked, prompts = sessions.run_agent, [], []

    def agent(ws, prompt, r, pol, home):
        out = real(ws, prompt, r, pol, home)
        if prompt.startswith("# Rol: coder"):
            prompts.append(prompt)
            if not asked:
                asked.append(1)
                (ws / "outbox" / "request.json").write_text(json.dumps({"type": "test_change", "path": "tests/test_old.py", "reason": "yeni alanı beklemiyor"}), encoding="utf-8")
        elif "çeliştiğini söylüyor" in prompt:
            assert "tests/test_old.py" in prompt and "yeni alanı beklemiyor" in prompt
            if not accepted:
                (ws / "outbox" / "request.json").write_text(json.dumps({"type": "blocked", "reason": "test doğru, alan adı yanlış"}), encoding="utf-8")
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    wi = drive(o, wi, {"merged_test"})
    assert wi.state == "merged_test" and wi.data["rounds"]["test_change"] == 1 and "test_change" not in wi.data
    assert any("test doğru, alan adı yanlış" in p for p in prompts) is (not accepted)
    assert bool(o.late_tests(wi)) is accepted   # verifier bu testler için kırmızı kanıt istemez


@pytest.mark.parametrize("path, reason, repos", [
    ("tests/test_old.py", "metin eski; acceptance/version/test_version.py de eski metni bekliyor", 2),
    ("context/conduit-hub/acceptance/version/test_version.py", "eski metni bekliyor", 1)])
def test_request_reaches_the_repo_that_owns_the_test(world, monkeypatch, path, reason, repos):
    """conduit-hub#97: istek hem web'in unit test'ini hem hub'ın acceptance testini anlatıyordu; ikincisi kimseye gitmedi."""
    o, gh, wi, seen = world
    real, asked = sessions.run_agent, []

    def agent(ws, prompt, r, pol, home):
        out = real(ws, prompt, r, pol, home)
        if prompt.startswith("# Rol: coder") and not asked:
            asked.append(1)
            (ws / "outbox" / "request.json").write_text(json.dumps({"type": "test_change", "path": path, "reason": reason}), encoding="utf-8")
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    wi = drive(o, wi, {"merged_test"})
    asks = [json.loads(r["detail"]) if isinstance(r["detail"], str) else r["detail"] for r in o.store.audit_rows() if r["event"] == "test_change.requested"]
    assert len(asks) == 1 and len(asks[0]["asks"]) == repos and HUB.split("/")[1] in asks[0]["asks"]
    assert wi.state == "merged_test"


def test_blocked_naming_a_red_acceptance_test_is_a_test_change_request(world, monkeypatch):
    """conduit-hub#97: coder testi adıyla gösterdi ama `blocked` gönderdi; iş park edildi."""
    o, gh, wi, seen = world
    real, asked = sessions.run_agent, []

    def agent(ws, prompt, r, pol, home):
        out = real(ws, prompt, r, pol, home)
        if prompt.startswith("# Rol: coder") and "## Geri bildirim" in prompt and not asked:
            asked.append(1)
            (ws / "outbox" / "request.json").write_text(json.dumps({"type": "blocked", "reason": "kod doğru; conduit-hub/acceptance/version/test_version.py satır 5 eski metni bekliyor"}), encoding="utf-8")
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    gh.fail_acceptance = 1
    wi = drive(o, wi, {"merged_test"})
    asks = events_of(o, wi, "test_change.requested")
    assert asked and len(asks) == 1 and "acceptance/version/test_version.py" in json.dumps(dict(asks[0]) if not isinstance(asks[0], (str, dict)) else asks[0])
    assert wi.state == "merged_test"


@pytest.mark.parametrize("convinced", [True, False])
def test_writers_objection_reaches_the_reviewer_once(world, monkeypatch, convinced):
    """factory-drill-fixture#243: verifier üretilemeyecek bir kanıt istedi, test writer haklı olarak dosya değiştirmedi, iş park edildi."""
    o, gh, wi, seen = world
    real, tasks = sessions.run_agent, []
    bad = {"schema": "factory/review-findings@1", "verdict": "fail", "summary": "kanıt yok",
           "findings": [{"id": "V1", "severity": "high", "category": "fidelity", "target": "test", "path": "acceptance/version/test_version.py", "summary": "kanıt yok"}]}

    def agent(ws, prompt, r, pol, home):
        out = real(ws, prompt, r, pol, home)
        if prompt.startswith("# Rol: verifier"):
            tasks.append(prompt)
            if not (convinced and "bu kanıt üretilemez" in prompt):
                (ws / "outbox" / "verdict.json").write_text(json.dumps(bad), encoding="utf-8")
        elif "Verifier ya da code reviewer testleri" in prompt:
            (ws / "outbox" / "request.json").write_text(json.dumps({"type": "blocked", "reason": "bu kanıt üretilemez"}), encoding="utf-8")
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == ("merged_test" if convinced else "parked"), wi.parked_reason
    assert len(tasks) == 2 and "bu kanıt üretilemez" in tasks[1] and "objection" not in wi.data


def test_conflict_that_keeps_ci_from_starting_is_not_waited_for(world, tmp_path, monkeypatch):
    """conduit-hub#147: kod, başka iş merge olduktan hemen sonra push edildi; GitHub çakışan PR'da `ci` başlatmadı, iş 15 dakika bekledi."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"build"})
    while wi.step != "ci":
        o.advance(wi)
        wi = o.store.get(wi.id)
    old, real = o.pr_field(wi, API, "work_head"), o.ci_run
    advance_main(o, tmp_path, API, {"src/new.py": "başka\n"})
    gh.prs[API][o.pr_field(wi, API, "work_pr")]["mergeable"] = False
    monkeypatch.setattr(o, "ci_run", lambda repo, sha, *a, **k: None if sha == old else real(repo, sha, *a, **k))
    for _ in range(3):
        o.advance(wi)
        wi = o.store.get(wi.id)
    assert (wi.state, wi.step) == ("build", "ci")   # ilk dakika beklenir: koşu geç de başlayabilir
    wi.data["waits"] = {k: t - 61 for k, t in wi.data["waits"].items()}
    o.store.save(wi)
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert (wi.state, wi.step, wi.data["todo"]) == ("build", "", [API]) and "src/new.py" in wi.data["feedback"]
    assert drive(o, wi, {"merged_test", "parked"}).state == "merged_test"


def test_waiting_for_a_merge_turn_is_not_waiting_for_ci(world, tmp_path, monkeypatch):
    """conduit-hub#714: çakışan iş sırada beklerken CI süresi doldu; sırası gelmeden park edildi."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"build"})
    while wi.step != "ci":
        o.advance(wi)
        wi = o.store.get(wi.id)
    old, real = o.pr_field(wi, API, "work_head"), o.ci_run
    advance_main(o, tmp_path, API, {"src/new.py": "başka\n"})
    pr = gh.prs[API][o.pr_field(wi, API, "work_pr")]
    pr["mergeable"] = False
    monkeypatch.setattr(o, "ci_run", lambda repo, sha, *a, **k: None if sha == old else real(repo, sha, *a, **k))
    turn = {"yields": True}
    monkeypatch.setattr(o, "yields", lambda w: turn["yields"])
    limit = o.policy.limits["orchestrator"]["ci_wait_minutes"] * 60

    def later():
        nonlocal wi
        wi.data["waits"] = {k: t - limit - 1 for k, t in wi.data["waits"].items()}
        o.store.save(wi)
        o.advance(wi)
        wi = o.store.get(wi.id)
    for _ in range(3):
        o.advance(wi)
        wi = o.store.get(wi.id)
    later()
    assert (wi.state, wi.step) == ("build", "ci")
    pr["mergeable"] = None                    # main az önce değişti, GitHub çakışmayı daha hesaplamadı
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert (wi.state, wi.step) == ("build", "ci")
    pr["mergeable"], turn["yields"] = False, False
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert (wi.state, wi.step, wi.data["todo"]) == ("build", "", [API])
    assert drive(o, wi, {"merged_test", "parked"}).state == "merged_test"


def test_ci_that_never_starts_still_parks_the_job(world, monkeypatch):
    """Çakışma yoksa sınır geçerlidir: bekleyiş sonsuza uzamaz."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"build"})
    while wi.step != "ci":
        o.advance(wi)
        wi = o.store.get(wi.id)
    old, real = o.pr_field(wi, API, "work_head"), o.ci_run
    monkeypatch.setattr(o, "ci_run", lambda repo, sha, *a, **k: None if sha == old else real(repo, sha, *a, **k))
    for _ in range(3):
        o.advance(wi)
        wi = o.store.get(wi.id)
    wi.data["waits"] = {k: 0 for k in wi.data["waits"]}
    o.store.save(wi)
    o.advance(wi)
    assert o.store.get(wi.id).state == "parked"


def test_late_gate_names_the_pr_whose_result_is_missing(world, monkeypatch):
    """conduit-hub#710: beklenen sonuç web PR'ınındı, park metni hazır olan api PR'ını gösterdi."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    while wi.step != "gate":
        o.advance(wi)
        wi = o.store.get(wi.id)
        assert wi.state == "verify"
    real, api = o.gate_ok, o.pr_field(wi, API, "work_pr")
    monkeypatch.setattr(o, "gate_ok", lambda w, sha, pr=None, full=None: None if full != API else real(w, sha, pr, full))
    wi.data["waits"] = {"gate": 0}
    o.store.save(wi)
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert wi.state == "parked" and "gate-policy sonucu" in wi.parked_reason and f"{API}#{api}" not in wi.parked_reason


@pytest.mark.parametrize("disputed", [False, True])
def test_rejection_of_code_and_tests_reaches_both_writers_and_the_next_review(world, monkeypatch, disputed):
    """conduit-hub#203: ret kodu ve testi birlikte hedefledi; bulgu yalnızca coder'a gitti, sonraki inceleme onu görmedi, zayıf test merge oldu."""
    o, gh, wi, seen = world
    real, reviews, fixes, coded = sessions.run_agent, [], [], []
    bad = {"schema": "factory/review-findings@1", "verdict": "fail", "summary": "ikisi de", "findings": [
        {"id": "V1", "severity": "high", "category": "fidelity", "target": "test", "path": "acceptance/version/test_version.py", "summary": "zayıf test"},
        {"id": "V2", "severity": "high", "category": "fidelity", "target": "code", "path": "conduit-api/src/new.py", "summary": "hatalı kod"}]}

    def agent(ws, prompt, r, pol, home):
        out = real(ws, prompt, r, pol, home)
        if prompt.startswith("# Rol: verifier"):
            reviews.append(prompt)
            if len(reviews) == 1:
                (ws / "outbox" / "verdict.json").write_text(json.dumps(bad), encoding="utf-8")
        elif "Verifier ya da code reviewer testleri" in prompt:
            fixes.append(prompt)
            if disputed:
                (ws / "outbox" / "request.json").write_text(json.dumps({"type": "blocked", "reason": "test yeterli"}), encoding="utf-8")
            else:
                (ws / "repo" / "acceptance" / "version" / "test_version.py").write_text('def test_v(page): record_property("wi", "AC-version-001")  # güçlü\n', encoding="utf-8")
        elif fixes and prompt.startswith("# Rol: coder"):
            coded.append(prompt)
            (ws / "repo" / "src" / "new.py").write_text("2\n", encoding="utf-8")
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert len(fixes) == 1 and "zayıf test" in fixes[0] and "hatalı kod" not in fixes[0]
    assert len(coded) == 1 and "hatalı kod" in coded[0] and "zayıf test" not in coded[0]
    assert len(reviews) == 2 and "Önceki incelemenin bulguları" not in reviews[0]
    assert all(x in reviews[1] for x in ("Önceki incelemenin bulguları", "zayıf test", "hatalı kod")) and ("test yeterli" in reviews[1]) == disputed
    assert not {"rejected", "after_tests", "objection"} & set(wi.data)


@pytest.mark.parametrize("severity, category, fixed", [("low", "green_on_main", False), ("low", "fidelity", True), ("medium", "green_on_main", True)])
def test_test_finding_is_fixed_in_its_own_repo(world, monkeypatch, severity, category, fixed):
    """conduit-hub#341: hub'daki zayıf test için `low` notun geçtiği web'e session açıldı; "burada iş yok" cevabı hub'ın düzeltmesini iptal etti.
    conduit-hub#751: kabul notu olmayan `low` bulgunun reposuna session açılmadı, bulgu sonraki incelemede yeniden soruldu."""
    o, gh, wi, seen = world
    real, reviews, fixes = sessions.run_agent, [], []
    bad = {"schema": "factory/review-findings@1", "verdict": "fail", "summary": "zayıf", "findings": [
        {"id": "V1", "severity": "high", "category": "fidelity", "target": "test", "path": "acceptance/version/test_version.py", "summary": "zayıf test"},
        {"id": "V2", "severity": severity, "category": category, "target": "test", "path": "conduit-api/tests/test_v.py", "summary": "kabul edildi"}]}

    def agent(ws, prompt, r, pol, home):
        out = real(ws, prompt, r, pol, home)
        if prompt.startswith("# Rol: verifier"):
            reviews.append(prompt)
            if len(reviews) == 1:
                (ws / "outbox" / "verdict.json").write_text(json.dumps(bad), encoding="utf-8")
        elif "Verifier ya da code reviewer testleri" in prompt:
            hub = (ws / "repo" / "acceptance").is_dir()
            fixes.append(hub)
            if hub:
                (ws / "repo" / "acceptance" / "version" / "test_version.py").write_text('def test_v(page): record_property("wi", "AC-version-001")  # güçlü\n', encoding="utf-8")
            else:
                (ws / "outbox" / "request.json").write_text(json.dumps({"type": "blocked", "reason": "burada iş yok"}), encoding="utf-8")
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert sorted(fixes) == ([False, True] if fixed else [True]) and len(reviews) == 2
    assert "güçlü" in o.repo(HUB).git("show", o.pr_field(wi, HUB, "work_head") + ":acceptance/version/test_version.py") and "tests_fixed" not in wi.data


@pytest.mark.parametrize("broken", [False, True])
def test_code_reviewer_gets_the_screens_and_a_broken_report_does_not_stop_the_review(world, monkeypatch, broken):
    o, gh, wi, seen = world
    real, reviews, reports = sessions.run_agent, [], o.reports

    def with_shots(full, run_id, dest, *a, **k):
        ok = reports(full, run_id, dest, *a, **k)
        (dest / "evidence").mkdir(parents=True, exist_ok=True)
        (dest / "evidence" / "x.jpg").write_bytes(b"\xff\xd8resim")
        (dest / "evidence" / "x.json").write_text("{" if broken else json.dumps({"scenarios": ["AC-version-001"], "outcome": "passed", "images": ["x.jpg"], "calls": []}), encoding="utf-8")
        return ok

    def agent(ws, prompt, r, pol, home):
        if prompt.startswith(("# Rol: code reviewer", "# Rol: verifier")):
            f = ws / "input" / "screens" / "1.jpg"
            reviews.append((prompt.startswith("# Rol: code"), f.read_bytes() if f.is_file() else None, "input/screens.md`'de; her birini" in prompt))
        return real(ws, prompt, r, pol, home)
    monkeypatch.setattr(o, "reports", with_shots)
    monkeypatch.setattr(sessions, "run_agent", agent)
    assert drive(o, wi, {"merged_test", "parked"}).state == "merged_test"
    assert (True, None, False) in reviews if broken else (True, b"\xff\xd8resim", True) in reviews
    assert (False, None, False) in reviews
    assert len(events_of(o, wi, "screens.shown")) == (0 if broken else 1)


def test_verifier_and_holdout_writer_read_the_docs_of_main_but_not_the_code(world, monkeypatch):
    o, gh, wi, seen = world
    real, got = sessions.run_agent, {}

    def agent(ws, prompt, r, pol, home):
        got.setdefault(prompt.split("\n")[0].removeprefix("# Rol: "), set()).update(p.relative_to(ws / "repo").as_posix() for p in (ws / "repo").rglob("*") if p.is_file())
        return real(ws, prompt, r, pol, home)
    monkeypatch.setattr(sessions, "run_agent", agent)
    assert drive(o, wi, {"merged_test", "parked"}).state == "merged_test"
    assert "docs/product/api.md" in got["verifier"] and "deploy/adapter.py" not in got["verifier"]
    assert all(o.policy.role(r)["sees"]["main_paths"] == ["docs/**"] for r in ("verifier", "holdout-writer"))


def test_blocked_coder_keeps_its_code_and_asks_the_whole_question(world, monkeypatch):
    """conduit-hub#245: soru yorumda yarıda kesildi, `resume` da bitmiş kodu baştan yazdıracaktı."""
    o, gh, wi, seen = world
    real, asked = sessions.run_agent, []
    question = "Şu bölümü ekler misin? " + "lisans metni " * 100 + "SON"

    def agent(ws, prompt, r, pol, home):
        out = real(ws, prompt, r, pol, home)
        if prompt.startswith("# Rol: coder") and not asked:
            asked.append(1)
            (ws / "outbox" / "request.json").write_text(json.dumps({"type": "blocked", "reason": "kod hazır", "questions": [question]}), encoding="utf-8")
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    wi = drive(o, wi, {"parked"})
    assert question in wi.parked_reason and "Senden beklenen" in wi.parked_reason
    assert len(asked) == 1 and wi.data["round_changed"] and o.resume_step(wi, "build") == "ci"


def test_red_ci_is_fixed_before_main_is_taken(world, tmp_path):
    """Koşu 9: kırmızıda önce main alınan dört koşunun dördü de yine kırmızıydı. Main ancak aynı test düzeltmeden sonra da kırmızıysa alınır."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"build"})
    while wi.step != "ci":
        o.advance(wi)
        wi = o.store.get(wi.id)
    real, n = o.refresh, []

    def red(before: tuple) -> None:
        """Bir kırmızı koşuyu işler; `before`: önceki kırmızıdan kalan testler."""
        gh.fail_acceptance = 1
        o.store.transition(wi, "build", "ci")
        wi.data.pop("acceptance", None)
        wi.data["red_before"] = list(before)
        for _ in range(40):
            o.advance(wi)
            if wi.step == "" or n:
                return

    def refresh(w, **k):
        n.append(1)
        advance_main(o, tmp_path, API, {f"src/other{len(n)}.py": "2\n"})   # her bakışta main ilerlemiş
        return real(w, **k)
    o.refresh = refresh
    red(())
    assert (wi.state, wi.step, n) == ("build", "", []) and "test_v" in wi.data["feedback"]
    same = wi.data["red_before"]
    assert same
    red(("başka bir test",))                                    # düzeltme işe yaradı, başka test kırmızı: yine coder
    assert (wi.step, n, wi.data["red_before"]) == ("", [], same)
    red(tuple(same))                                            # aynı test düzeltmeden sonra da kırmızı: main bir kez alınır
    assert (wi.state, wi.step, n) == ("build", "ci", [1]) and "red_before" not in wi.data


def test_repo_without_tests_to_change_does_not_park_the_amendment(world, tmp_path, monkeypatch):
    """conduit-hub#245: acceptance testi hub'da düzeltildi; web'in test writer'ı "burada yapacak iş yok" deyince iş park edildi."""
    o, gh, wi, seen = world
    wi = drive(o, wi, {"verify"})
    real = sessions.run_agent

    def agent(ws, prompt, r, pol, home):
        if prompt.startswith("# Rol: test writer") and not (ws / "repo" / "acceptance").is_dir():
            assert "öteki repoların testleri ayrı session'larda" in prompt
            (ws / "outbox" / "request.json").write_text(json.dumps({"type": "blocked", "reason": "test bu repoda değil"}), encoding="utf-8")
            return {"is_error": False, "total_cost_usd": 0, "num_turns": 1}
        return real(ws, prompt, r, pol, home)
    monkeypatch.setattr(sessions, "run_agent", agent)
    wi.data.update(amend={"from": "verify", "why": "w", "pr": 99, "after": None}, spec_pr=98)
    advance_main(o, tmp_path, HUB, {f"openspec/changes/{CH}/specs/version/spec.md": DELTA.replace("footer sürümü gösterir", "footer sürümü 10 karakterle gösterir")})
    o.amended(wi)
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert "tests.unaffected" in [r["event"] for r in o.store.audit_rows(wi.id)]


def test_reopened_issue_starts_a_new_job(tmp_path):
    """conduit-hub#312: insan vazgeçip issue'yu kapattı, sonra yeniden açtı; fabrika hiçbir şey yapmadı."""
    class GH(Hub):
        def paginate(self, path, params=None, **kw):
            return [{"number": 7, "user": OPERATOR, "title": "t"}] if path == f"repos/{HUB}/issues" else []
    db = sqlite3.connect(tmp_path / "factory.db")   # bugünkü kayıt: issue başına tek iş kısıtı olan tablo
    db.executescript(SCHEMA.replace("updated TEXT NOT NULL);", "updated TEXT NOT NULL, UNIQUE(repo, issue));", 1))
    db.execute("INSERT INTO work_items (id, project, repo, issue, state, cost_usd, created, updated) VALUES ('WI-ESKI','conduit',?,7,'build',2.5,'2026-01-01','2026-01-01')", (HUB,))
    db.commit()
    db.close()
    o = Orchestrator(tmp_path, policy(), GH(tmp_path))
    old = o.store.get("WI-ESKI")
    assert old.cost_usd == 2.5
    o.discover()
    assert len(o.store.all()) == 1
    o.store.transition(old, "cancelled", "cleanup", "issue kapatıldı")
    o.discover()
    assert len(o.store.all()) == 1      # temizlik bitmeden başlamaz
    o.store.transition(old, "cancelled", "", "onaylı change main'den kaldırıldı")
    o.discover()
    o.discover()
    new = o.store.by_issue(HUB, 7)
    assert len(o.store.all()) == 2 and new.id != old.id and (new.state, new.cost_usd) == ("intent", 0)
    o.store.transition(new, "cancelled", "", "spec PR'ı merge edilmeden kapatıldı")
    o.discover()
    assert len(o.store.all()) == 2      # issue'su kapanmadan iptal edilen iş kendiliğinden başlamaz


ROW = "| ❌ | `{}` | açıklama | `acceptance/x.py` |"


@pytest.mark.parametrize("failed, to", [
    (("merge-order", "acceptance-coverage"), "test_fix"), (("acceptance-coverage", "secret-scan"), "gate"), (("merge-order",), "gate")])
def test_gate_rejecting_only_test_labels_goes_to_the_test_writer(world, failed, to):
    """conduit-hub#416: bir yorum satırı yüzünden bitmiş iş park oldu."""
    o, gh, wi, seen = world
    o.store.transition(wi, "verify", "gate")
    report = "\n".join(ROW.format(r) for r in failed)
    assert o.gate_to_tests(wi, HUB, report) is (to == "test_fix") and wi.step == to
    if to == "test_fix":
        assert wi.data["todo"] == [HUB] and "acceptance-coverage" in wi.data["feedback"] and "merge-order" not in wi.data["feedback"]
        wi.data["rounds"]["verify_test_fix"] = o.policy.limits["rounds"]["verify_test_fix"]
        assert not o.gate_to_tests(wi, HUB, report)      # tur sınırı dolunca park


def test_settled_conflicts_skip_the_agents(world, tmp_path):
    """Koşu 5: yan yana koşan işler her merge'den sonra coder'a dönüyordu. Çözülen satırlar ayrı commit'tir ve sahibi olan rolü taşır."""
    o, gh, wi, seen = world
    m = lambda rev, down: f'revision = "{rev}"\ndown_revision = "{down}"\n'  # noqa: E731
    first = 'revision = "0001"\ndown_revision = None\n'
    wi = drive(o, wi, {"verify"})
    advance_main(o, tmp_path, API, {"src/m.py": "import a, c\n", "tests/liste.py": "X = [\n]\n", "migrations/versions/0001_a.py": first})
    o.refresh(wi)
    wi = drive(o, o.store.get(wi.id), {"verify"})
    repo, branch = o.repo(API), f"wi/{wi.id}/work"
    who = ("factory coder", "x@x")

    def mine(wt):
        for f, text in {"src/m.py": "import a, c, d\n", "tests/liste.py": 'X = [\n    "is",\n]\n', "migrations/versions/0002_is.py": m("0002", "0001")}.items():
            (wt / f).parent.mkdir(parents=True, exist_ok=True)
            (wt / f).write_text(text, encoding="utf-8")   # `advance_main` ile aynı satır sonu
    o.set_pr_field(wi, API, "work_head", repo.commit_and_push(branch, "origin/main", mine, "iş", who))
    advance_main(o, tmp_path, API, {"src/m.py": "import a, b, c\n", "tests/liste.py": 'X = [\n    "main",\n]\n', "migrations/versions/0002_main.py": m("0002", "0001")})
    before = len(seen)
    assert o.refresh(wi) is True and (wi.state, wi.step) == ("build", "ci") and len(seen) == before
    head = o.pr_field(wi, API, "work_head")
    show = lambda f: repo.git("show", f"{head}:{f}")  # noqa: E731
    assert show("src/m.py") == "import a, b, c, d\n" and show("tests/liste.py") == 'X = [\n    "main",\n    "is",\n]\n'
    assert show("migrations/versions/0003_is.py") == m("0003", "0002") and "migrations/versions/0002_is.py" not in repo.files(head)
    log = [(repo.git("log", "-1", "--format=%(trailers:key=Factory-Role,valueonly)", c).strip(), sorted(repo.git("diff", "--name-only", "--no-renames", f"{c}^", c).split()))
           for c in (f"{head}^", head)]
    assert log == [("coder", ["migrations/versions/0002_is.py", "migrations/versions/0003_is.py", "src/m.py"]), ("test-writer", ["tests/liste.py"])]
    row = [r for r in o.store.audit_rows(wi.id, 500) if r["event"] == "branch.refreshed"][-1]
    assert "renumbered" in str(row["detail"]) and "0003_is.py" in str(row["detail"])


def test_no_temporary_folder_outlives_its_step(world, scratch, monkeypatch):
    """Diski dolduran buydu: her adım bir repo kopyası ve bir rapor klasörü bırakıyordu. Hata alan adım da temizlenir."""
    o, gh, wi, seen = world
    made, real = [], o.scratch
    monkeypatch.setattr(o, "scratch", lambda prefix: made.append(real(prefix)) or made[-1])
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert len(made) > 5 and not [p.name for p in scratch.iterdir() if p.name.startswith("factory-")]

    def broken(w):
        real("factory-")
        raise RuntimeError("yarıda kaldı")
    monkeypatch.setattr(o, "_advance", broken)
    with pytest.raises(RuntimeError):
        o.advance(wi)
    assert not list(scratch.glob("factory-*"))
