"""`/fix`: insanın seçtiği reviewer bulgularından iş açılması ve biten işin satırları işaretlemesi."""
from __future__ import annotations

from orchestrator import findings
from orchestrator.machine import MARK
from tests.helpers import OPERATOR, STRANGER
from tests.test_orchestrator import FakeGH, orch

HUB = "tezgah-ai/factory-drill-fixture"
BODY = f"""{MARK}
- [ ] **medium** / out_of_spec (code-reviewer) `a.py:1`: Yarış durumu.
- [ ] **low** / green_on_main (verifier) `t.py:2`: Test zaten yeşil.
- [x] **low** / out_of_scope_note (code-reviewer) `b.py`: Eski.
- [ ] **low** / out_of_scope_note (code-reviewer) `c.py`: Stil.

PR'lar: #1
"""


class GH(FakeGH):
    def __init__(self, *comments):
        super().__init__()
        self.issue = {"number": 56, "title": "Reviewer bulguları: add-x", "body": BODY, "state": "open", "labels": [{"name": findings.LABEL}]}
        self.comments = [{"id": n, "body": b, "user": u, "issue_url": f"https://api.github.com/repos/{HUB}/issues/56"} for n, (b, u) in enumerate(comments, 1)]
        self.patches = []

    def get(self, path, **kw):
        return self.issue if path.endswith("/issues/56") else super().get(path, **kw)

    def paginate(self, path, **kw):
        if path.endswith("/issues/comments"):
            return self.comments if HUB in path else []
        if path.endswith("/issues") and kw["params"].get("labels") == findings.LABEL:
            return [self.issue]
        return []

    def post(self, path, body=None, **kw):
        super().post(path, body)
        return {"number": 300}

    def patch(self, path, body=None, **kw):
        self.patches.append(body)


def opened(gh):
    return [b for p, b in gh.posts if p.endswith("/issues")]


def test_selected_rows_become_one_job_once(tmp_path):
    gh = GH(("/fix 1, 4 acele değil", OPERATOR), ("/fix 1", STRANGER), ("düzeltelim mi?", OPERATOR))
    o = orch(tmp_path, gh)
    findings.pick(o)
    findings.pick(o)
    assert len(opened(gh)) == 1
    body = opened(gh)[0]["body"]
    assert "#56/1" in body and "#56/4" in body and "yeşil" not in body and "acele değil" in body
    wi = o.store.by_issue(HUB, 300)
    assert wi.data["fixes"] == {"56": [1, 4]}


def test_bare_fix_takes_real_findings_and_empty_choice_opens_nothing(tmp_path):
    gh = GH(("/fix", OPERATOR), ("/fix 3", OPERATOR))
    o = orch(tmp_path, gh)
    findings.pick(o)
    assert len(opened(gh)) == 1 and o.store.by_issue(HUB, 300).data["fixes"] == {"56": [1, 4]}
    assert any("iş açılmadı" in (b or {}).get("body", "") for _, b in gh.posts)


def test_finished_job_ticks_rows_and_closes_when_nothing_is_left(tmp_path):
    gh = GH()
    o = orch(tmp_path, gh)
    wi = o.store.create("p", HUB, 300, "sha")
    wi.data["fixes"] = {"56": [1]}
    findings.close(o, wi)
    assert "- [x] **medium** / out_of_spec (code-reviewer) `a.py:1`: Yarış durumu. (#300)" in gh.patches[0]["body"] and "state" not in gh.patches[0]
    gh.issue["body"] = gh.patches[0]["body"]
    wi.data["fixes"] = {"56": [4]}
    findings.close(o, wi)
    assert gh.patches[1]["state"] == "closed"            # kalan tek satır düzeltilecek bir şey değil


def test_agent_reads_open_findings_and_its_reference_is_parsed(tmp_path):
    o = orch(tmp_path, GH())
    text = findings.listing(o, HUB)
    assert "`#56/1`" in text and "`#56/4`" in text and "yeşil" not in text
    assert findings.refs("- `#56/1`: x\n- #56/4, #7") == {"56": [1, 4]}
