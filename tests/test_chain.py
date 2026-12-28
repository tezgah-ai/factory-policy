"""Hash zinciri, merge dayanakları, zincir denetimi ve kayıt reposuna yazılan halkalar."""
from __future__ import annotations

import gzip
import json
import sqlite3

import pytest

from orchestrator import __main__ as cli
from orchestrator import chain, records
from orchestrator.store import SCHEMA, Store, broken
from tests.conftest import ANCHOR_DUE
from tests.test_multi_repo import API, HUB, WEB, drive, git, world  # noqa: F401
from tests.test_orchestrator import REPO, FakeGH, orch
from tests.test_records import files, job
from tests.test_records import world as rec_world  # noqa: F401


# --- hash zinciri ------------------------------------------------------------------------------------
def filled(tmp_path) -> Store:
    s = Store(tmp_path)
    s.policy_sha = "p" * 40
    for i in range(4):
        s.audit("WI-1", "orchestrator", "x", {"i": i, "ad": "çğş"})
    return s


def test_chain_is_unbroken_and_carries_policy(tmp_path):
    s = filled(tmp_path)
    assert broken(s.db) == [] and {r["policy"] for r in s.audit_rows()} == {"p" * 40}
    assert broken(Store(tmp_path).db) == []   # yeniden açılış yeni satır yazmaz
    last = json.loads(s.audit_file.read_text(encoding="utf-8").splitlines()[-1])
    assert (last["seq"], last["hash"]) == s.head()


@pytest.mark.parametrize("sql", ["UPDATE audit SET detail = '{}' WHERE seq = 2", "DELETE FROM audit WHERE seq = 2", "UPDATE audit SET actor = 'human:x' WHERE seq = 2",
                                 "UPDATE audit SET policy = NULL WHERE seq = 2"])
def test_changed_or_deleted_row_breaks_chain(tmp_path, sql):
    s = filled(tmp_path)
    s.db.execute(sql)
    assert any("seq 2" in x for x in broken(s.db))


def test_rewritten_chain_is_caught_by_anchor(tmp_path):
    s = filled(tmp_path)
    heads = {2: s.db.execute("SELECT hash FROM audit WHERE seq = 2").fetchone()[0], 4: s.head()[1]}
    assert broken(s.db, heads) == []
    s.db.execute("UPDATE audit SET detail = '{}', hash = NULL WHERE seq = 2")
    s.db.execute("UPDATE audit SET hash = NULL WHERE seq > 2")
    s.db.commit()
    s.link()                                                      # zincir baştan hesaplandı: yerelde sağlam görünür
    assert broken(s.db) == [] and len(broken(s.db, heads)) == 2     # dışarıdaki halka uyuşmaz
    s.db.execute("DELETE FROM audit WHERE seq >= 4")
    assert any("burada yok" in x for x in broken(s.db, heads))      # sondan silinen satırlar da


def test_old_rows_join_the_chain_once(tmp_path):
    db = sqlite3.connect(tmp_path / "factory.db")
    db.executescript(SCHEMA.replace(", policy TEXT, hash TEXT", ""))
    for i in range(3):
        db.execute("INSERT INTO audit (ts, work_item, actor, event, detail) VALUES ('t', 'WI-1', 'a', 'e', ?)", (json.dumps({"i": i}),))
    db.commit()
    db.close()
    s = Store(tmp_path)
    assert broken(s.db) == [] and s.last_event("audit.linked")["detail"] == {"from": 1, "rows": 3}
    assert len(s.audit_rows()) == 4 and len(Store(tmp_path).audit_rows()) == 4


def test_two_processes_share_one_chain(tmp_path):
    a, b = Store(tmp_path), Store(tmp_path)
    for i in range(6):
        (a, b)[i % 2].audit(None, "x", "e", {"i": i})
    assert broken(a.db) == [] and a.head()[0] == 6


# --- merge dayanakları ----------------------------------------------------------------------------------
def test_every_merge_names_its_grounds(world):  # noqa: F811
    o, gh, wi, _ = world
    rows0 = o.store.audit_rows(wi.id, 500)
    o.store.audit(wi.id, "human:sahinaksoy", "point1.approved", {"pr": 1, "sha": "s" * 40})
    o.store.audit(wi.id, "orchestrator", "pr.merged", {"repo": HUB, "pr": 1, "sha": "m", "kind": "spec", "head": "", "by": "x"})
    wi = drive(o, wi, {"merged_test", "parked"})
    rows = o.store.audit_rows(wi.id, 500)
    merged = [r["detail"] for r in rows if r["event"] == "pr.merged"][1:]
    assert [d["repo"] for d in merged] == [API, WEB, HUB] and rows0 is not None
    by_seq = {r["seq"]: r for r in rows}
    for d in merged:
        assert set(d["basis"]) >= {"approval", "spec", "red", "acceptance", "verifier", "code-reviewer"} and d["head"] == o.pr_field(wi, d["repo"], "work_head")
        assert by_seq[d["basis"]["acceptance"]]["detail"]["heads"][d["repo"]] == d["head"]
        assert by_seq[d["basis"]["verifier"]]["detail"]["heads"][d["repo"]] == d["head"]
        assert d["gate"]["state"] == "success"
    assert broken(o.store.db) == []
    # sahte GitHub'da gate-policy'nin yazarı yoktur: denetim tam olarak bunu söyler
    gaps = chain.check(rows, wi, {"sahinaksoy"})
    assert len(gaps) == 3 and all("GitHub Actions yazmamış" in g for g in gaps)
    assert any("yetkisi olmayan" in g for g in chain.check(rows, wi, {"baskasi"}))
    md = chain.markdown(chain.trace(o.store, wi))
    assert "Nokta 1 onayı" in md and "dayanak:" in md and "## Session'lar" in md
    assert chain.find(o.store, f"#{wi.issue}").id == chain.find(o.store, merged[0]["head"][:9]).id == chain.find(o.store, f"conduit-api#{merged[0]['pr']}").id == wi.id


def rows_of(*events) -> list[dict]:
    return [{"seq": i, "ts": "t", "actor": a, "event": e, "detail": d, "policy": None, "hash": ""} for i, (a, e, d) in enumerate(events, 1)]


GATE = {"state": "success", "by": chain.ACTIONS}
FULL = [("human:sahinaksoy", "point1.approved", {"pr": 1, "sha": "s1"}),
        ("orchestrator", "pr.merged", {"repo": REPO, "pr": 1, "kind": "spec", "head": "s1", "gate": GATE}),
        ("coder", "session.finished", {"session": "kod-1"}),
        ("orchestrator", "tests_red.classified", {"value": "valid_red"}),
        ("orchestrator", "ci.result", {"repo": REPO, "sha": "h1", "conclusion": "success"}),
        ("verifier", "verdict", {"pass": True, "heads": {REPO: "h1"}, "session": "v-1"}),
        ("code-reviewer", "verdict", {"pass": True, "heads": {REPO: "h1"}, "session": "r-1"}),
        ("orchestrator", "pr.merged", {"repo": REPO, "pr": 2, "kind": "work", "head": "h1", "gate": GATE}),
        ("orchestrator", "transition", {"from": "merged_test/", "to": "deployed_test/archive"}),
        ("orchestrator", "pr.merged", {"repo": REPO, "pr": 3, "kind": "archive", "head": "a1", "gate": GATE})]


def changed(i: int, **detail):
    a, e, d = FULL[i]
    return [*FULL[:i], (a, e, d | detail), *FULL[i + 1:]]


@pytest.mark.parametrize("events, gap", [
    (FULL, None),
    (FULL[1:], "nokta 1 onayı"),
    (changed(0, sha="eski"), "nokta 1 onayı"),                       # onay başka commit'e verilmiş
    ([*FULL[:3], *FULL[4:]], "valid red"),
    (changed(4, sha="h0"), "yeşil ci"),                              # ci merge edilen commit'te koşmamış
    (changed(4, conclusion="failure"), "yeşil ci"),
    ([*FULL[:5], *FULL[6:]], "verifier onayı"),
    (changed(6, heads={REPO: "h0"}), "code reviewer onayı"),         # inceleme eski commit'in
    ([*FULL[:7], ("verifier", "verdict", {"pass": False, "heads": {REPO: "h1"}}), *FULL[7:]], "verifier onayı"),   # sonraki ret eskisini düşürür
    (changed(5, session="kod-1"), "yazan rolün session'ından"),
    (changed(7, gate={"state": "success", "by": "tezgah-verifier[bot]"}), "GitHub Actions yazmamış"),
    ([*FULL[:8], FULL[9]], "test deploy'u"),
])
def test_check_finds_each_missing_link(tmp_path, events, gap):
    wi = Store(tmp_path).create("p", REPO, 1, "sha")
    gaps = chain.check(rows_of(*events), wi, {"sahinaksoy"})
    assert gaps == [] if gap is None else gaps and gap in gaps[0]


# --- status yazarı --------------------------------------------------------------------------------------
def test_gate_result_of_a_role_app_is_ignored_and_recorded(tmp_path):
    fake = {"id": 2, "context": "gate-policy", "state": "success", "creator": {"login": "tezgah-verifier[bot]"}}
    real = {"id": 1, "context": "gate-policy", "state": "failure", "creator": {"login": chain.ACTIONS}}
    o = orch(tmp_path, FakeGH(statuses={"a" * 40: [fake, real]}))
    o.as_app = True
    assert o.status(REPO, "a" * 40, "gate-policy") is real and o.status(REPO, "a" * 40, "gate-policy") is real
    assert [r["detail"]["by"] for r in o.store.audit_rows() if r["event"] == "gate.foreign"] == ["tezgah-verifier[bot]"]


def test_merge_is_bound_to_the_checked_commit_and_separate_identity(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    wi, sent = o.store.create("factory-drill-fixture", REPO, 1, "sha"), {}

    class GH:
        def put(self, path, body):
            sent.update(body)
            return {"sha": "m" * 40}

        def delete(self, path):
            pass
    monkeypatch.setattr(o, "role_gh", lambda role, repo: sent.update(role=role) or GH())
    monkeypatch.setattr(o, "observed", lambda *a: None)
    monkeypatch.setattr(o.gh, "get", lambda path, **kw: {"value": "off"} if "variables" in path else {"head": {"ref": "x"}})
    assert o.merge(wi, 5, "başlık", "h" * 40) == "m" * 40
    assert sent["sha"] == "h" * 40 and sent["role"] == "archive" and sent["role"] not in o.policy.agents["roles"]


# --- kayıt reposu -----------------------------------------------------------------------------------------
def test_heads_and_transcripts_are_published(rec_world, monkeypatch):  # noqa: F811
    o, remote = rec_world
    monkeypatch.setattr(records.Records, "anchor_due", ANCHOR_DUE)
    wi = job(o, 7)
    name = f"{wi.id}-coder-1"
    ws = o.home / "sessions" / name
    (ws / "input").mkdir(parents=True)
    (ws / "input" / "task.md").write_text("görev", encoding="utf-8")
    state = o.home / "sessions" / f"{name}.state" / "p"
    state.mkdir(parents=True)
    (state / "a.jsonl").write_bytes(b'{"x": 1}\n')
    ev = chain.evidence(ws)
    assert set(ev) == {"input", "transcript"}
    o.store.audit(wi.id, "coder", "session.finished", {"session": name, "ok": True, "evidence": ev})
    assert o.records.publish() == 1
    d = "jobs/factory-drill-fixture/0007-add-x"
    assert f"{d}/sessions/coder-1.jsonl.gz" in files(remote)
    import subprocess
    raw = subprocess.run(["git", "show", f"main:{d}/sessions/coder-1.jsonl.gz"], cwd=remote, capture_output=True).stdout
    assert gzip.decompress(raw) == b'{"x": 1}\n'
    head = json.loads(git("show", "main:chain/heads.jsonl", cwd=remote).splitlines()[-1])
    assert broken(o.store.db, {head["seq"]: head["hash"]}) == []
    assert o.records.publish() == 0 and not o.records.anchor_due(60) and not o.records.anchor_due(0.0001)   # yeni karar yok: commit yok
    o.store.audit(wi.id, "orchestrator", "x")
    assert not o.records.anchor_due(60)
    o.records.anchor_due = lambda minutes: True
    o.records.publish()
    assert len(git("show", "main:chain/heads.jsonl", cwd=remote).splitlines()) == 2


# --- CLI ----------------------------------------------------------------------------------------------------
def test_cli_trace_verify_and_rate(tmp_path, capsys):
    o = orch(tmp_path, FakeGH())
    wi = o.store.create("factory-drill-fixture", REPO, 9, "sha")
    o.store.audit(wi.id, "diagnostician", "diagnosis.finished", {"ok": True, "cause": "neden", "rule": "parked"})
    seq = o.store.head()[0]

    def args(**k):
        return type("A", (), k)
    assert cli.cmd_trace(o, args(ref="#9", json=False)) == 0 and "neden" in capsys.readouterr().out
    assert cli.cmd_trace(o, args(ref="#99", json=False)) == 1
    assert cli.cmd_rate(o, args(seq=1, verdict="dogru", used=True, note="", by="x", via="")) == 1
    assert cli.cmd_rate(o, args(seq=seq, verdict="dogru", used=True, note="#96", by="sahinaksoy", via="claude")) == 0
    assert o.store.last_event("diagnosis.rated")["detail"] == {"diagnosis": seq, "verdict": "dogru", "used": True, "note": "#96", "via": "claude"}
    o.records.anchors = lambda: ({seq: "x" * 64}, [])
    capsys.readouterr()
    assert cli.cmd_audit(o, args(what="verify")) == 1 and "uyuşmuyor" in capsys.readouterr().out
