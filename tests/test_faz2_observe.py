"""Faz 2 observe drill'inin GitHub'sız provası: altı PR'ın her biri geçer ve yalnızca beklenen kuralı gösterir."""
from __future__ import annotations

import difflib
import shutil

import pytest

from checks import intent_lint
from checks.common.policy import Policy
from checks.gate_policy import Commit, PRData, evaluate
from drills import faz2_observe as d

from . import helpers as H

P = Policy()
SPEC = """# greeting Specification

## Purpose

Kullanıcı, adını vererek ya da vermeden API'den bir selamlama mesajı alır; çok uzun adlar reddedilir.

## Requirements

### Requirement: Adla selamlama
Sistem adı içeren bir mesaj dönmelidir (SHALL).

#### Scenario: AC-greeting-001 Verilen ad
- **WHEN** kullanıcı `GET /greeting?name=Ada` çağırır
- **THEN** status 200 olur
- **AND** gövde `{"message": "Merhaba, Ada!"}` olur

### Requirement: Adsız selamlama
Sistem genel bir mesaj dönmelidir (SHALL).

#### Scenario: AC-greeting-002 Adsız
- **WHEN** kullanıcı `GET /greeting` çağırır
- **THEN** status 200 olur
- **AND** mesaj `Merhaba, dünya!` olur
"""
TESTS = '''def test_AC_greeting_001_given(api, record_property):
    record_property("wi", "AC-greeting-001")
    status, body = api.get("/greeting?name=Ada")
    assert status == 200  # AC-greeting-001/1
    assert body == {"message": "Merhaba, Ada!"}  # AC-greeting-001/2


def test_AC_greeting_002_missing(api, record_property):
    record_property("wi", "AC-greeting-002")
    status, body = api.get("/greeting")
    assert status == 200  # AC-greeting-002/1
    assert body["message"] == "Merhaba, dünya!"  # AC-greeting-002/2
'''


def line(sid, n, test):
    return f"      - {{line: {n}, kind: positive, test: {test}, file: acceptance/greeting/test_greeting.py}}\n"


TRACE = "schema: factory/trace@1\nscenarios:\n" + "".join(f"  {s}:\n    level: api\n    then:\n" + line(s, 1, t) + line(s, 2, t) for s, t in (
    ("AC-greeting-001", "test_AC_greeting_001_given"), ("AC-greeting-002", "test_AC_greeting_002_missing")))


@pytest.fixture
def base(tmp_path):
    main = H.write(tmp_path / "main", {
        "factory.yaml": H.FACTORY_YAML, d.SPEC: SPEC, d.TEST: TESTS, "acceptance/greeting/trace.yaml": TRACE,
        "services/api/pyproject.toml": "[project]\nname = 'a'\ndependencies = []\n", d.UNIT: "import pytest\n\n\ndef test_get_unknown_returns_none():\n    assert True\n"})
    out = shutil.copytree(main, tmp_path / "base")
    d.base_change(out, "demo")
    return main, out


def test_drill_change_is_a_valid_behavior_change(base):
    main, out = base
    res = intent_lint.run(out, main, d.CHANGE, f"wi/{d.WI}/spec", P, skip_openspec=True)
    assert res.ok, res.markdown()
    assert res.data["behavior"]["modified"] == [d.SID]


@pytest.mark.parametrize("name, role, apply, want, text", d.CASES, ids=[c[0] for c in d.CASES])
def test_each_case_passes_and_shows_only_its_rule(base, tmp_path, name, role, apply, want, text):
    _, root = base
    head = shutil.copytree(root, tmp_path / "head")
    apply(head)
    rows = []
    for f in sorted(p.relative_to(head).as_posix() for p in head.rglob("*") if p.is_file()):
        a, b = (root / f).read_text(encoding="utf-8").splitlines(), (head / f).read_text(encoding="utf-8").splitlines()
        if a != b:
            rows.append({"filename": f, "status": "modified", "patch": "\n".join(list(difflib.unified_diff(a, b, lineterm=""))[2:])})
    c = Commit("a" * 40, f"x\n\nFactory-Work-Item: {d.WI}\nFactory-Role: {role}\n", ["p"], rows, H.OPERATOR)
    pr = {"head": {"sha": "h" * 40, "ref": f"wi/{d.WI}/{name}", "repo": {"full_name": "tezgah-ai/demo"}}, "base": {"ref": "x"}, "user": H.OPERATOR, "state": "open"}
    st = {k: {"state": "success", "creator": H.OPERATOR} for k in ("factory/verifier", "factory/code-reviewer")}
    data = PRData("tezgah-ai/demo", 1, pr, rows, [c], [], st, head, root, "off")
    data.contracts = lambda p: ((root / p).read_text(encoding="utf-8"), (head / p).read_text(encoding="utf-8"))
    res = evaluate(data, P)
    assert res.ok, res.markdown()
    assert d.observed(res.markdown()) - d.IGNORED == want
    assert text in res.markdown()
