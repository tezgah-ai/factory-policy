"""Davranış değiştiren intent, observe kuralları ve süreç metrikleri (Faz 2, E5–E7)."""
from __future__ import annotations

import json
import shutil

import pytest

from checks import contract_break, intent_lint
from checks.common.delta import side_by_side, spec_effect
from checks.common.policy import Policy
from checks.common.spec import Change
from checks.gate_policy import Commit, PRData, evaluate
from orchestrator import report
from orchestrator.store import Store

from . import helpers as H
from .test_multi_repo import API, CH, HUB, WEB, drive, fetch_once, git, world  # noqa: F401

P = Policy()
BRANCH = f"wi/{H.WI}/spec"

SPEC = """\
# notes Specification

## Purpose
Kullanıcı kısa metin notları oluşturur ve oluşturduğu notu kimliğiyle geri okur.

## Requirements

### Requirement: Not oluşturma
Sistem notu kaydetmelidir (SHALL).

#### Scenario: AC-notes-001 Not oluşturma
- **WHEN** `POST /notes` istenir
- **THEN** cevap 201 olur

#### Scenario: AC-notes-002 Boş not
- **WHEN** boş not gönderilir
- **THEN** cevap 400 olur

### Requirement: Not okuma
Sistem notu döndürmelidir (SHALL).

#### Scenario: AC-notes-003 Okuma
- **WHEN** `GET /notes/1` istenir
- **THEN** cevap 200 olur

#### Scenario: AC-notes-004 Eski biçim
- **WHEN** `GET /notes/1.txt` istenir
- **THEN** cevap düz metin olur
"""
MODIFIED = """\
## MODIFIED Requirements

### Requirement: Not oluşturma
Sistem notu kaydetmelidir (SHALL).

#### Scenario: AC-notes-001 Not oluşturma
- **WHEN** `POST /notes` istenir
- **THEN** cevap 201 olur

#### Scenario: AC-notes-002 Boş not
- **WHEN** boş not gönderilir
- **THEN** cevap 422 olur

#### Scenario: AC-notes-005 Uzun not
- **WHEN** 501 karakterlik not gönderilir
- **THEN** cevap 422 olur
"""
SPLIT = """\

## REMOVED Requirements

### Requirement: Not okuma
**Reason**: Düz metin biçimi kullanılmıyor.
**Migration**: JSON cevabı okunur.

## ADDED Requirements

### Requirement: Notu JSON olarak okuma
Sistem notu döndürmelidir (SHALL).

#### Scenario: AC-notes-003 Okuma
- **WHEN** `GET /notes/1` istenir
- **THEN** cevap 200 olur
"""
CHANGES = "behavior_changes:\n  - {scenario: AC-notes-002, kind: modified}\n  - {scenario: AC-notes-004, kind: removed}\n"


def proposal(affected="- `AC-notes-002`\n- `AC-notes-004`", body="- `AC-notes-002`: bugün 400 → bu işten sonra 422\n- `AC-notes-004`: bugün düz metin → kaldırılıyor, kullanılmıyor"):
    return H.PROPOSAL.replace("### Etkilenen mevcut acceptance example'ler\n\nYok", f"### Etkilenen mevcut acceptance example'ler\n\n{affected}") \
        .replace("## Davranış değişiklikleri\n\nYok", f"## Davranış değişiklikleri\n\n{body}")


def trees(tmp_path, delta=MODIFIED + SPLIT, intent=CHANGES, prop=None, mine=SPEC):
    d = f"openspec/changes/{H.CHANGE}"
    common = {"factory.yaml": H.FACTORY_YAML, "openspec/specs/notes/spec.md": SPEC}
    base = H.write(tmp_path / "base", common)
    pr = H.write(tmp_path / "pr", common | {"openspec/specs/notes/spec.md": mine, f"{d}/intent.yaml": H.INTENT.replace("behavior_changes: []\n", intent),
                                            f"{d}/proposal.md": prop or proposal(), f"{d}/tasks.md": H.TASKS, f"{d}/specs/notes/spec.md": delta})
    return base, pr


def lint(tmp_path, *, cli=False, **kw):
    base, pr = trees(tmp_path, **kw)
    return intent_lint.run(pr, base, H.CHANGE, BRANCH, P, skip_openspec=not cli)


def bad(res):
    return sorted({i.rule for i in res.failed})


# --- E5: etki ve intent-lint --------------------------------------------------------------------
def test_effect_separates_new_modified_removed_and_carried(tmp_path):
    base, pr = trees(tmp_path)
    e = spec_effect(base, Change(pr, H.CHANGE))
    assert (e.added, e.modified, e.removed, e.carried) == (["AC-notes-005"], ["AC-notes-002"], ["AC-notes-004"], ["AC-notes-001", "AC-notes-003"])
    assert not e.errors and not e.duplicates and e.own == ["AC-notes-002", "AC-notes-005"]
    table = side_by_side(e)
    assert "cevap 400 olur" in table and "cevap 422 olur" in table and "`AC-notes-004` **kalkıyor**" in table


@pytest.mark.skipif(not (shutil.which("npx") or shutil.which("openspec")), reason="OpenSpec CLI yok")
def test_lint_accepts_declared_change_with_real_cli(tmp_path):
    res = lint(tmp_path, cli=True)
    assert res.ok, res.markdown()
    assert res.data["behavior"]["removed"] == ["AC-notes-004"]


@pytest.mark.parametrize("kw, rule", [
    ({"intent": "behavior_changes: []\n"}, "behavior-changes"),                                                    # sessiz değişiklik
    ({"intent": CHANGES.replace("AC-notes-002, kind: modified", "AC-notes-001, kind: modified")}, "behavior-changes"),
    ({"prop": proposal(body="Yok")}, "proposal-sections"),
    ({"prop": proposal(affected="Yok")}, "affected-examples"),
    ({"delta": MODIFIED.replace("Requirement: Not oluşturma", "Requirement: Not olusturma") + SPLIT}, "delta-applies"),   # ad tutmuyor
    ({"delta": MODIFIED.split("#### Scenario: AC-notes-002")[0] + SPLIT}, "delta-applies"),                          # bloktan senaryo düşmüş
    ({"mine": SPEC.replace("cevap 201 olur", "cevap 200 olur")}, "base-fresh"),
    ({"delta": MODIFIED + SPLIT.replace("AC-notes-003", "AC-notes-001")}, "id-unique"),
])
def test_lint_catches(tmp_path, kw, rule):
    assert rule in bad(lint(tmp_path, **kw))


def test_names_in_behavior_section_need_no_backticks(tmp_path):
    """Gece deneylerinde 18 dönüşün 15'i yalnızca ters tırnak yüzündendi; eksik ya da uydurma ad yine reddedilir."""
    body = "- **AC-notes-002**: bugün 400 → bu işten sonra 422\n- AC-notes-004: bugün düz metin → kaldırılıyor, kullanılmıyor"
    assert "proposal-sections" not in bad(lint(tmp_path / "a", prop=proposal(body=body)))
    assert "proposal-sections" in bad(lint(tmp_path / "b", prop=proposal(body=body.split("\n")[0])))
    assert "proposal-sections" in bad(lint(tmp_path / "c", prop=proposal(body=body + "\n- AC-notes-001: bugün a → bu işten sonra b")))
    assert "proposal-sections" not in bad(lint(tmp_path / "d", prop=proposal(body=body + "\n- Silme onayı: bugün kalıcı der → bu işten sonra 30 gün der")))   # conduit-hub#299: ek açıklama


def test_carried_scenario_with_altered_text_is_a_silent_change(tmp_path):
    res = lint(tmp_path, delta=MODIFIED.replace("cevap 201 olur", "cevap 200 olur") + SPLIT)
    assert "behavior-changes" in bad(res) and "AC-notes-001" in " ".join(i.message for i in res.failed)


def test_statement_only_change_is_named(tmp_path):
    delta = MODIFIED.replace("Sistem notu kaydetmelidir", "Sistem notu şifreleyip kaydetmelidir").replace("cevap 422 olur\n\n#### Scenario: AC-notes-005", "cevap 400 olur\n\n#### Scenario: AC-notes-005")
    kw = {"delta": delta, "intent": "behavior_changes: []\n"}
    assert bad(lint(tmp_path / "1", **kw, prop=proposal("Yok", "Yok"))) == ["proposal-sections"]
    assert lint(tmp_path / "2", **kw, prop=proposal("Yok", "- `Not oluşturma`: bugün düz → bu işten sonra şifreli")).ok


# --- E5/E6: work item PR'ı ---------------------------------------------------------------------------
def entry(sid):
    return f"  {sid}:\n    level: api\n    then:\n      - {{line: 1, kind: positive, test: test_{sid.replace('-', '_')}, file: acceptance/notes/test_notes.py}}\n"


def case(sid, status):
    return f'def test_{sid.replace("-", "_")}(api, record_property):\n    record_property("wi", "{sid}")\n    assert api.get("/x")[0] == {status}  # {sid}/1\n\n\n'


OLD = {f"AC-notes-00{i}": s for i, s in ((1, 201), (2, 400), (3, 200), (4, 200))}
NEW = {"AC-notes-001": 201, "AC-notes-002": 422, "AC-notes-003": 200, "AC-notes-005": 422}
OPENAPI = {"openapi": "3.1.0", "paths": {"/notes/{id}": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {
    "type": "object", "properties": {"id": {"type": "integer"}, "text": {"type": "string"}}}}}}}}}}}


def acceptance(cases):
    return {"acceptance/notes/test_notes.py": "".join(case(k, v) for k, v in cases.items()),
            "acceptance/notes/trace.yaml": "schema: factory/trace@1\nscenarios:\n" + "".join(entry(k) for k in cases)}


def patch(old: dict, new: dict, path: str) -> str:
    import difflib
    return "\n".join(list(difflib.unified_diff(old.get(path, "").splitlines(), new.get(path, "").splitlines(), lineterm=""))[2:])


def work(tmp_path, new, *, extra=None, role="test-writer", delta=MODIFIED + SPLIT, contracts=None, fy=H.FACTORY_YAML):
    base, _ = trees(tmp_path, delta=delta)
    d = f"openspec/changes/{H.CHANGE}"
    old = acceptance(OLD) | {"services/api/pyproject.toml": '[project]\nname = "a"\ndependencies = ["fastapi==1.0.0"]\n', "services/api/tests/test_a.py": "def test_a(): pass\n"}
    shutil.copytree(tmp_path / "pr" / d, base / d)
    H.write(base, old | {"factory.yaml": fy})
    head = shutil.copytree(base, tmp_path / "head")
    files = acceptance(new) | (extra or {})
    H.write(head, files)
    names = [n for n in files if files[n] != old.get(n)]
    rows = [{"filename": n, "status": "modified", "patch": patch(old, files, n)} for n in names]
    c = Commit("a" * 40, f"iş\n\nFactory-Work-Item: {H.WI}\nFactory-Role: {role}\n", ["p"], rows, H.OPERATOR)
    pr = {"head": {"sha": "h" * 40, "ref": f"wi/{H.WI}/work", "repo": {"full_name": "tezgah-ai/demo"}}, "base": {"ref": "main"}, "user": H.OPERATOR, "state": "open"}
    st = {k: {"state": "success", "creator": H.OPERATOR} for k in ("factory/verifier", "factory/code-reviewer")}
    data = PRData("tezgah-ai/demo", 1, pr, rows, [c], [], st, head, base, "off")
    data.contracts = contracts
    return evaluate(data, P)


def seen(res):
    return {i.rule for i in res.observed} - {"identity-verified", "task-unit-tests"}


def test_approved_behavior_change_passes_and_is_linked(tmp_path):
    res = work(tmp_path, NEW)
    assert res.ok and not seen(res), res.markdown()
    msg = next(i.message for i in res.items if i.rule == "existing-test-changed")
    assert "onaylı intent'e bağlı" in msg and "AC-notes-002" in msg and "AC-notes-004" in msg


def test_removed_example_must_leave_no_test(tmp_path):
    assert [i.rule for i in work(tmp_path, NEW | {"AC-notes-004": 200}).failed] == ["acceptance-coverage"] * 2


def test_unlinked_assertion_change_is_reported(tmp_path):
    res = work(tmp_path, NEW | {"AC-notes-001": 200})
    assert res.ok and seen(res) == {"existing-test-changed"} and res.data["unlinked_tests"] == ["AC-notes-001"]


def test_unit_skip_and_dependency_are_reported(tmp_path):
    res = work(tmp_path / "1", NEW, extra={"services/api/tests/test_a.py": "import pytest\n\n\n@pytest.mark.skip\ndef test_a(): pass\n"})
    assert res.ok and seen(res) == {"unit-test-skip"}
    res = work(tmp_path / "2", OLD, role="coder", extra={"services/api/pyproject.toml": '[project]\nname = "a"\ndependencies = ["fastapi==1.0.0", "left-pad==1.0.0"]\n'})
    assert seen(res) == {"dependency-added"} and "left-pad" in res.markdown()


def test_lost_acceptance_test_is_reported(tmp_path):
    files = {k: v for k, v in NEW.items() if k not in ("AC-notes-003", "AC-notes-005")}
    res = work(tmp_path, files)
    assert "acceptance-count" in seen(res)
    msg = next(i.message for i in res.observed if i.rule == "acceptance-count")
    assert "2 silinen, 0 eklenen" in msg and "test_AC_notes_003" in msg and "test_AC_notes_004" not in msg


def test_branch_behind_main_is_not_a_lost_test(tmp_path):
    from checks.acceptance_coverage import lost_tests
    base, head = H.write(tmp_path / "b", acceptance(OLD)), H.write(tmp_path / "h", acceptance({"AC-notes-001": 201}))
    f = "acceptance/notes/test_notes.py"
    assert lost_tests(base, head, [{"filename": f, "patch": "+# yorum"}], P, "pytest") == ([], 0)
    assert len(lost_tests(base, head, [{"filename": f, "patch": None}], P, "pytest")[0]) == 3


def test_contract_break_is_reported_and_unreadable_contract_does_not_block(tmp_path):
    fy = H.FACTORY_YAML.replace("    path: services/api\n", "    path: services/api\n    contract: reports/openapi.json\n")
    new = json.loads(json.dumps(OPENAPI))
    del new["paths"]["/notes/{id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["text"]
    res = work(tmp_path / "1", NEW, fy=fy, contracts=lambda p: (json.dumps(OPENAPI), json.dumps(new)))
    assert res.ok and seen(res) == {"contract-break"} and "GET /notes/{} 200.text" in res.markdown()

    def broken(p):
        raise RuntimeError("rapor yok")
    res = work(tmp_path / "2", NEW, fy=fy, contracts=broken)
    assert res.ok and not seen(res) and any("contract" in n for n in res.notes)


def test_contract_rules():
    def doc(**op):
        return {"paths": {"/a/{x}": {"post": op}}}
    body = lambda req, **props: {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/B"}}}}  # noqa: E731
    a = doc(requestBody=body(None), responses={"200": {}}) | {"components": {"schemas": {"B": {"type": "object", "properties": {"t": {"type": "string"}}, "required": []}}}}
    b = json.loads(json.dumps(a))
    assert contract_break.breaks(a, b) == []
    b["components"]["schemas"]["B"]["properties"]["u"] = {"type": "string"}
    b["paths"]["/b"] = {"get": {"responses": {"200": {}}}}
    b["paths"]["/a/{y}"] = b["paths"].pop("/a/{x}")
    assert contract_break.breaks(a, b) == []                       # isteğe bağlı alan, yeni endpoint ve path parametresinin adı kırmaz
    b["components"]["schemas"]["B"]["required"] = ["u"]
    b["paths"]["/a/{y}"]["post"]["parameters"] = [{"in": "query", "name": "q", "required": True}]
    assert len(contract_break.breaks(a, b)) == 2
    assert contract_break.breaks(a, {"paths": {}}) == ["POST /a/{}: endpoint kaldırıldı"]


# --- E5: orchestrator --------------------------------------------------------------------------------
def test_flow_with_modified_and_removed_examples(world, tmp_path):  # noqa: F811
    """Hub'daki change mevcut bir senaryoyu değiştirir: agent'lar listeyi görür, onaydan önce tablo yazılır, iş merge olur."""
    o, gh, wi, seen_ = world
    old = "# version\n\n## Purpose\nx\n\n## Requirements\n\n### Requirement: Sürüm\nSistem sürümü göstermelidir (SHALL).\n\n#### Scenario: AC-version-001 Footer\n- **WHEN** ana sayfa açılır\n- **THEN** footer boştur\n"
    src = tmp_path / "src" / "conduit-hub"
    delta = src / f"openspec/changes/{CH}/specs/version/spec.md"
    H.write(src, {"openspec/specs/version/spec.md": old})
    delta.write_text(delta.read_text(encoding="utf-8").split("## ADDED")[1].join(["## MODIFIED", ""]), encoding="utf-8")
    git("add", "-A", cwd=src)
    git("commit", "-q", "-m", "mevcut spec", cwd=src)
    git("push", "-q", str(tmp_path / "remotes" / f"{HUB}.git"), "main", cwd=src)
    e = o.effect(wi) if (o.repo(HUB).sync() or True) else None
    assert e.modified == ["AC-version-001"] and not e.added
    note = o.behavior_note(wi)
    assert "footer boştur" in note and "footer sürümü gösterir" in note
    posted = []
    o.comment = lambda repo, n, body: posted.append((repo, n, body))
    git("branch", f"wi/{wi.id}/spec", "main", cwd=tmp_path / "remotes" / f"{HUB}.git")
    o.repo(HUB).git("fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*", auth=True)
    wi.data["spec_head"] = "x"
    assert "1 acceptance example değişiyor" in o.show_behavior(wi)
    assert posted[0][:2] == (HUB, 99) and "footer boştur" in posted[0][2]
    done = drive(o, wi, {"merged_test"})
    assert done.data["tests_red"]["value"] == "valid_red"


def test_stale_spec_branch_takes_main_when_rewritten(world, tmp_path):  # noqa: F811
    o, gh, wi, _ = world
    repo = o.repo(HUB)
    repo.sync()
    branch = f"wi/{wi.id}/spec"
    f = f"openspec/changes/{CH}/tasks.md"
    repo.commit_and_push(branch, "origin/main", lambda wt: H.write(wt, {f: "bir\n"}), "spec", ("t", "t@example.com"))
    assert not o.stale_spec(wi, repo)
    repo.commit_and_push("main", "origin/main", lambda wt: H.write(wt, {"openspec/specs/x/spec.md": "yeni\n"}), "archive", ("t", "t@example.com"))
    assert o.stale_spec(wi, repo)
    sha = repo.commit_and_push(branch, "origin/main", lambda wt: H.write(wt, {f: "iki\n"}), "spec", ("t", "t@example.com"), refresh=True)
    assert not o.stale_spec(wi, repo) and len(repo.git("rev-list", "--parents", "-n1", sha).split()) == 3
    assert repo.git("show", f"{sha}:{f}") == "iki\n"


# --- E6/E7: kayıt ve rapor ------------------------------------------------------------------------------
def test_observations_reach_audit_and_issue(world):  # noqa: F811
    o, gh, wi, _ = world
    posted = []
    o.comment = lambda repo, n, body: posted.append((n, body))
    o.gate_comment = lambda repo, pr: ("| 👁️ | `existing-test-changed` | intent'e bağlı değil: `AC-x-001` değişmiş | `acceptance/x.py` `AC-x-001` |\n"
                                       "| 👁️ | `identity-verified` | rol trailer'dan okundu |  |\n| ❌ | `scope` | a |  |\n")
    o.observed(wi, HUB, 5)
    ev = o.store.last_event("rules.observed")["detail"]
    assert ev["rules"] == {"existing-test-changed": 1, "identity-verified": 1} and ev["unlinked"] == 1
    assert len(posted) == 1 and posted[0][0] == 1 and "identity-verified" not in posted[0][1]


def test_process_metrics(tmp_path, monkeypatch):
    s = Store(tmp_path)
    clock = iter(f"2026-12-26T10:{m:02d}:00+00:00" for m in range(60))
    monkeypatch.setattr("orchestrator.store.now", lambda: next(clock))
    wi = s.create("p", "o/hub", 1, "sha")
    wi.data.update(spec_pr=2, archive_pr=9)
    wi.cost_usd = 3.0
    for a, b in (("intent", "lint"), ("intent", ""), ("intent", "lint"), ("spec", ""), ("spec", "gate"), ("tests_red", "ci"), ("build", "ci"), ("build", ""),
                 ("build", "ci"), ("deployed_test", "archive"), ("deployed_test", "done")):
        s.transition(wi, a, b)
    for repo, n in (("o/hub", 2), ("o/api", 2), ("o/hub", 5), ("o/hub", 9)):
        s.audit(wi.id, "orchestrator", "pr.merged", {"repo": repo, "pr": n})
    s.audit(wi.id, "gate-policy", "rules.observed", {"rules": {"dependency-added": 2}, "unlinked": 0})
    m = report.collect(s)[0]
    assert m["merges"] == 2 and dict(m["rework"]) == {"spec": 1, "kod": 1}   # spec ve archive PR'ı ürün PR'ı sayılmaz
    assert m["approval_wait_minutes"] > 0 and m["intent_to_test_minutes"] > m["approval_wait_minutes"]
    md = report.markdown([m])
    assert "| Merge başına maliyet (biten iş) | 1.50 USD |" in md and "`dependency-added` 2" in md


def test_archive_step_continues_from_a_pushed_branch(world):  # noqa: F811
    o, gh, wi, _ = world
    repo = o.repo(HUB)
    repo.sync()
    branch = f"wi/{wi.id}/archive"
    sha = repo.commit_and_push(branch, "origin/main", lambda wt: shutil.rmtree(wt / "openspec/changes" / wi.data["change_id"]), "archive", ("t", "t@example.com"))
    o.store.transition(wi, "deployed_test", "archive")
    o.s_deployed_test(wi, {"title": "t"})
    assert (wi.state, wi.step, wi.data["archive_head"]) == ("deployed_test", "archive_ci", sha) and wi.data["archive_pr"]


def test_edited_line_of_an_existing_test_is_not_a_new_tag(tmp_path):
    """conduit-hub#97: gereksinimin cümlesi değişince başka gereksinimin testi de yeni metni bekler; bu gözlemdir, merge'ü durdurmaz."""
    from checks import acceptance_coverage
    from checks.common.result import Result
    f = "acceptance/notes/test_paging.py"
    H.write(tmp_path / "base", {f: 'expect("old")  # AC-paging-007/2\n'})
    base, pr = trees(tmp_path)
    res = Result("t")
    acceptance_coverage.run(pr, base, Change(pr, H.CHANGE), P, res, added_lines={f: 'expect("yeni")  # AC-paging-007/2\nexpect(1)  # AC-paging-099/1\n'})
    assert [i.ref for i in res.failed if "eklenen etiket" in i.message] == ["AC-paging-099"]
