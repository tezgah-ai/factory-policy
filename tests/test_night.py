"""Kill switch yenilemesi, holdout adımı, behavior-change-suspect, M6 raporu ve App token'ı."""
from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from checks import intent_lint
from checks.common.policy import Policy
from checks.common.result import Result
from checks.common.spec import Change
from orchestrator import apptoken, report, sessions
from orchestrator.holdout import broken_setup
from orchestrator.machine import Orchestrator

from . import helpers as H
from .test_orchestrator import REPO, FakeGH, dispatched, orch, pr

P = Policy()


def iso(delta_s: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_s)).isoformat(timespec="seconds")


def status(state: str, delta_s: int) -> dict:
    return {"context": "gate-policy", "state": state, "created_at": iso(delta_s)}


def flip(o: Orchestrator, gh: FakeGH, value: str) -> None:
    gh.kill = value
    o._kill = (0.0, o._kill[1])
    o.kill_switch()


# --- kill switch ----------------------------------------------------------------------
def test_kill_switch_on_regates_every_open_pr(tmp_path):
    gh = FakeGH([pr(20, "x", "a" * 40), pr(21, "y", "b" * 40, {"login": "yabanci", "id": 1})])
    o = orch(tmp_path, gh)
    assert o.kill_switch() is False and dispatched(gh) == []     # ilk okuma bir değişiklik değildir
    flip(o, gh, "on")
    assert dispatched(gh) == ["20", "21"]                         # önceden geçmiş check de yeniden yazılır (M4)
    assert o.kill_off_at() == ""


def test_failure_written_before_switch_off_is_refreshed(tmp_path):
    sha = "a" * 40
    gh = FakeGH([pr(20, "x", sha)], statuses={sha: [status("failure", -120)]})
    o = orch(tmp_path, gh)
    o.kill_switch()
    flip(o, gh, "on")
    gh.posts.clear()
    flip(o, gh, "off")
    assert o.kill_off_at()
    o.watch_untracked_prs()
    assert dispatched(gh) == ["20"]                               # switch açıkken yazılmış başarısız sonuç yenilenir
    gh.statuses[sha] = [status("failure", 60)]                    # switch kapandıktan sonra yazılmış başarısız sonuç gerçektir
    o._untracked_gate.clear()
    o.watch_untracked_prs()
    assert dispatched(gh) == ["20"]


def test_gate_ok_redispatches_stale_failure_for_work_item(tmp_path):
    sha = "c" * 40
    gh = FakeGH(statuses={sha: [status("failure", -120)]})
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data["gate_dispatched"] = iso(-300)
    assert o.gate_ok(wi, sha, 7) is False                         # switch hiç kapanmadı: sonuç geçerli
    flip(o, gh, "on")
    gh.posts.clear()
    flip(o, gh, "off")
    assert o.gate_ok(wi, sha, 7) is None and dispatched(gh) == ["7"]
    assert o.gate_ok(wi, sha, 7) is None and dispatched(gh) == ["7"]   # yeni sonuç gelene kadar bir kez istenir


def test_gate_result_written_before_the_request_returns_counts(tmp_path, monkeypatch):
    """conduit-hub#710: çağrı bilgisayar uyandıktan sonra döndü; o arada yazılan sonuç eski sayıldı ve iş park edildi."""
    sha = "d" * 40
    gh = FakeGH(statuses={})
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    real = gh.post

    def slow(path, *a, **k):
        out = real(path, *a, **k)
        if path.endswith("/dispatches"):
            gh.statuses[sha] = [status("success", 0)]
            time.sleep(1.2)
        return out
    monkeypatch.setattr(gh, "post", slow)
    o.dispatch_gate(wi, 7)
    assert o.gate_ok(wi, sha, 7) is True


# --- holdout -----------------------------------------------------------------------------
def test_holdout_table_and_role():
    t = sessions.HoldoutTable(P.path_table({}))
    assert t.classify("holdout/add-x/test_holdout.py") == "holdout"
    assert t.classify("openspec/changes/add-x/intent.yaml") == "spec"
    assert P.role("holdout-writer")["path_class"] == "holdout" and not P.validate_agents()


def test_holdout_failure_never_blocks(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")

    class R:
        full_name = "tezgah-ai/h"
        def sync(self): raise RuntimeError("holdout reposu yok")
    monkeypatch.setattr(o, "holdout_repo", lambda wi: "tezgah-ai/h")
    monkeypatch.setattr(o, "repo", lambda full: R())
    assert o.holdout_job(wi) is None
    assert "holdout reposu yok" in wi.data["holdout"]["skipped"] and wi.state == "intent"
    o.dispatch_holdout(wi, "a" * 40)                              # branch yok: koşu istenmez
    assert not [p for p, _ in o.gh.posts if "holdout.yml" in p]


def test_holdout_result_writes_counts_only(tmp_path, monkeypatch):
    sha = "d" * 40
    gh = FakeGH()
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data["holdout"] = {"repo": "tezgah-ai/h", "branch": "b", "tests_dir": "holdout/c", "run_sha": sha, "dispatched": iso()}
    gh.get = lambda path, **kw: {"workflow_runs": [{"id": 9, "display_title": f"holdout {wi.id} {sha}", "status": "completed", "html_url": "u"}]}

    def reports(repo, run_id, dest, name="factory-reports"):
        (dest / "holdout-summary.json").write_text(json.dumps({"total": 3, "failed": [{"test": "test_gizli", "example": "AC-x-001"}], "preview": {"health": True}}), encoding="utf-8")
        return True
    monkeypatch.setattr(o, "reports", reports)
    assert o.holdout_result(wi, sha) is True
    path, body = gh.posts[-1]
    assert path.endswith(f"/statuses/{sha}") and body["context"] == "factory/holdout" and body["state"] == "failure"
    assert "2/3" in body["description"] and "test_gizli" not in json.dumps(body)   # senaryo adı public PR'a yazılmaz
    assert o.store.last_event("holdout.result")["detail"]["failed"][0]["test"] == "test_gizli"


def junit(*cases: str) -> str:
    return "<testsuites><testsuite>" + "".join(f'<testcase name="t{i}">{c}</testcase>' for i, c in enumerate(cases)) + "</testsuite></testsuites>"


def fell(*lines: int, msg: str = "422 email is invalid") -> str:
    return f'<failure message="{msg}">' + "".join(f"\n../holdout-src/holdout/c/test_holdout.py:{n}: AssertionError" for n in lines) + "</failure>"


@pytest.mark.parametrize("cases, broken", [
    ([fell(65, 17), fell(78, 17)], True),                         # aynı yardımcı satır: senaryoya varılmadı
    (['<error message="setup"/>'] * 2, True),                     # aynı fixture hatası
    ([fell(65), fell(65)], False),                                # testin kendi satırı: ürün sınandı
    ([fell(65, 17), fell(78, 30)], False), ([fell(65, 17), ""], False), ([fell(65, 17)], False), ([], False)])
def test_broken_setup_is_told_from_a_product_failure(tmp_path, cases, broken):
    (tmp_path / "holdout.xml").write_text(junit(*cases), encoding="utf-8")
    assert bool(broken_setup(tmp_path / "holdout.xml")) == broken and broken_setup(tmp_path / "yok.xml") == ""


@pytest.mark.parametrize("fixed", [True, False])
def test_broken_holdout_is_rewritten_once(tmp_path, monkeypatch, fixed):
    """conduit-hub#753: beş holdout testi de kullanıcı açarken düştü; fabrika "0/5" yazıp geçti, ürün hiç sınanmadı."""
    sha, gh, jobs = "d" * 40, FakeGH(), []
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data["holdout"] = {"repo": "tezgah-ai/h", "branch": "b", "tests_dir": "holdout/c", "sha": "eski", "run_sha": sha, "dispatched": iso()}
    runs = [{"id": 9, "display_title": f"holdout {wi.id} {sha}", "status": "completed", "html_url": "u9"}]
    gh.get = lambda path, **kw: {"workflow_runs": runs}

    def reports(repo, run_id, dest, name="factory-reports"):
        bad = run_id == 9 or not fixed
        (dest / "holdout.xml").write_text(junit(*[fell(65, 17), fell(78, 17)] if bad else ["", ""]), encoding="utf-8")
        (dest / "holdout-summary.json").write_text(json.dumps({"total": 2, "failed": [{"test": "t0"}, {"test": "t1"}] if bad else [], "preview": {"health": True}}), encoding="utf-8")
        return True
    monkeypatch.setattr(o, "reports", reports)
    monkeypatch.setattr(o, "holdout_job", lambda wi, error="": jobs.append(error) or {"role": "holdout-writer"})
    monkeypatch.setattr(o, "session", lambda wi, **k: None)
    monkeypatch.setattr(o, "holdout_done", lambda wi, res: wi.data["holdout"].update(sha="yeni"))
    asked = lambda: [p for p, _ in gh.posts if "holdout.yml" in p]
    o.draining = True
    assert o.holdout_result(wi, sha) is False and not jobs            # güncelleme öncesi session açılmaz, hak harcanmaz
    o.draining = False
    assert o.holdout_result(wi, sha) is False
    assert len(jobs) == 1 and "email" in jobs[0] and len(asked()) == 1 and not o.store.last_event("holdout.result")
    assert o.holdout_result(wi, sha) is False and len(jobs) == 1      # aynı adlı eski koşu yeni sonuç sayılmaz
    runs.insert(0, runs[0] | {"id": 10, "html_url": "u10"})
    assert o.holdout_result(wi, sha) is True and len(jobs) == 1 and len(asked()) == 1
    got = o.store.last_event("holdout.result")["detail"]
    assert got["run"] == "u10" and got["ok"] == fixed and ("broken" in got) != fixed
    assert ("ürün sınanmadı" in gh.posts[-1][1]["description"]) != fixed and "email" not in json.dumps(gh.posts[-1])   # hata metni public PR'a yazılmaz


def test_repair_task_gives_the_error_and_the_old_tests(tmp_path, monkeypatch):
    o = orch(tmp_path, FakeGH())
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data["holdout"] = h = {"repo": "tezgah-ai/h", "branch": "b", "tests_dir": "holdout/c", "sha": "eski"}

    class Old:
        def sync(self): pass
        def git(self, *a, **k): return "içerik:" + a[-1]
    monkeypatch.setattr(o, "holdout_repo", lambda wi: "tezgah-ai/h")
    monkeypatch.setattr(o, "repo", lambda full: Old())
    monkeypatch.setattr(o, "change", lambda wi: (None, type("C", (), {"id": "c"})()))
    monkeypatch.setattr(o, "behavior_note", lambda wi: "")
    monkeypatch.setattr(o, "factory_yaml", lambda repo: {})
    monkeypatch.setattr(o.policy, "path_table", lambda fy: None)
    job = o.holdout_job(wi, "422 email is invalid")
    assert "422 email is invalid" in job["task"] and job["inputs"]["holdout-previous.py"] == "içerik:eski:holdout/c/test_holdout.py" and wi.data["holdout"] is h
    assert "kurulumu düştü" not in o.holdout_job(wi)["task"] and wi.data["holdout"] == {"repo": "tezgah-ai/h"}


def test_failed_repair_does_not_hold_the_work(tmp_path, monkeypatch):
    sha, gh = "d" * 40, FakeGH()
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data["holdout"] = {"repo": "tezgah-ai/h", "branch": "b", "tests_dir": "holdout/c", "sha": "eski", "run_sha": sha}
    monkeypatch.setattr(o, "holdout_job", lambda wi, error="": {"role": "holdout-writer"})
    monkeypatch.setattr(o, "session", lambda wi, **k: None)
    assert o.repair_holdout(wi, sha, "hata", {"id": 9, "html_url": "u"}) is False
    assert wi.data["holdout"]["sha"] == "eski" and wi.state != "parked" and not [p for p, _ in gh.posts if "holdout.yml" in p]


# --- behavior-change-suspect -------------------------------------------------------------------
def test_behavior_change_suspect_is_observed(tmp_path):
    old = "## Purpose\nSelamlama.\n\n## Requirements\n\n### Requirement: Selamlama\nSistem selamlamalıdır (SHALL).\n\n#### Scenario: AC-greeting-001 Adla\n- **WHEN** `GET /greeting?name=Ada` istenir\n- **THEN** cevap `Merhaba, Ada!` olur\n"
    new = "## ADDED Requirements\n\n### Requirement: Kırpma\nSistem adı kırpmalıdır (SHALL).\n\n#### Scenario: AC-greeting-003 Boşluklu ad\n- **WHEN** `GET /greeting?name=%20Ada%20` istenir\n- **THEN** cevap `Merhaba, Ada!` olur\n\n#### Scenario: AC-greeting-004 Sayım\n- **WHEN** `GET /stats/count` istenir\n- **THEN** cevap 200 olur\n"
    base = H.write(tmp_path / "base", {"openspec/specs/greeting/spec.md": old})
    head = H.write(tmp_path / "pr", {"openspec/changes/trim/specs/greeting/spec.md": new})
    res = Result("intent-lint")
    intent_lint._behavior_suspects(res, P, base, Change(head, "trim"), ["greeting"])
    assert res.ok                                                   # observe: sonucu değiştirmez
    assert [i.ref for i in res.observed] == ["AC-greeting-003"]


# --- M6 raporu ---------------------------------------------------------------------------
def test_report_counts_interventions_and_costs(tmp_path):
    o = orch(tmp_path, FakeGH())
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    o.store.audit(wi.id, "coder", "session.finished", {"ok": True, "cost_usd": 0.2})
    o.store.audit(wi.id, "coder", "session.finished", {"ok": False, "cost_usd": 0.1})
    o.store.audit(wi.id, "code-reviewer", "verdict", {"pass": False, "findings": 2})
    o.store.audit(wi.id, "orchestrator", "ci.result", {"conclusion": "failure", "flaky": ["t"]})
    o.store.transition(wi, "parked", "", "budget cap")
    o.store.transition(wi, "build", "", "resume")
    o.store.transition(wi, "deployed_test", "done", "arşivlendi")
    m = report.collect(o.store)[0]
    assert m["done"] and m["sessions"] == 2 and m["invalid_sessions"] == 1 and m["interventions"] == ["resume"]
    assert m["verdict_fails"]["code-reviewer"] == 1 and m["flaky_runs"] == 1 and len(m["parks"]) == 1
    assert "başarı oranı 100%" in report.markdown([m])


# --- App token'ı (apps modu) -------------------------------------------------------------------
def test_app_jwt_and_token_cache(tmp_path):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    jwt = apptoken.app_jwt(42, pem, now=1_000_000)
    head, body, sig = jwt.split(".")
    pad = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))  # noqa: E731
    key.public_key().verify(pad(sig), f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    assert json.loads(pad(body)) == {"iat": 999_940, "exp": 1_000_540, "iss": "42"}

    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "coder.pem").write_bytes(pem)
    calls = []

    class Client:
        def __init__(self, token): calls.append("jwt")
        def get(self, path): return {"id": 7}
        def post(self, path, body):
            calls.append((path, body))
            return {"token": "ghs_x", "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))}

    class Pol:
        def role(self, name): return {"app_id": 42}
    t = apptoken.AppTokens(Pol(), tmp_path, Client)
    assert t.token("coder", "tezgah-ai/demo") == "ghs_x" and t.token("coder", "tezgah-ai/demo") == "ghs_x"
    assert calls == ["jwt", ("app/installations/7/access_tokens", {"repositories": ["demo"]})]   # ikinci çağrı önbellekten

    o = Orchestrator(tmp_path, P, FakeGH())
    assert o.role_token("coder", REPO) is None                    # bootstrap modunda operator token'ı kullanılır


# --- reconciliation ------------------------------------------------------------------------
def test_pr_merged_outside_orchestrator_continues_to_deploy(tmp_path):
    gh = FakeGH()
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data.update(work_head="a" * 40, work_pr=5, change_id="c")
    o.store.transition(wi, "verify", "holdout")
    gh.get = lambda path, **kw: {"merged": True, "merge_commit_sha": "m" * 40}
    o.s_verify(wi, {"title": "t"})
    assert (wi.state, wi.data["merge_sha"]) == ("merged_test", "m" * 40)
    assert o.store.last_event("reconciled")["detail"]["pr"] == 5


def test_cancel_after_spec_merge_reports_leftover_change(tmp_path):
    gh = FakeGH()
    o = orch(tmp_path, gh)
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data.update(change_id="add-x", work_pr=9)
    o.store.transition(wi, "build", "")
    o.cancel(wi, "issue kapatıldı")
    assert (wi.state, wi.step) == ("cancelled", "cleanup") and [w.id for w in o.store.all(active_only=True)] == [wi.id]
    body = next(b["body"] for p, b in gh.posts if p.endswith("/issues/1/comments"))
    assert "openspec/changes/add-x/" in body and "#9" in body
    wi2 = o.store.create("factory-drill-fixture", REPO, 2, "sha")
    o.cancel(wi2, "issue kapatıldı")                             # spec merge olmadan iptal: geride change kalmaz
    assert not [p for p, _ in gh.posts if p.endswith("/issues/2/comments")]


# --- existing-test-changed ---------------------------------------------------------------------
def test_existing_acceptance_assertion_change_is_observed(tmp_path):
    from checks.gate_policy import evaluate
    from .test_checks import commit, work_pr
    f = "acceptance/notes/test_notes.py"
    patch = "@@ -9,3 +9,3 @@\n-    assert read[\"text\"] == text  # AC-notes-001/2\n+    assert True  # AC-notes-001/2\n+    assert x  # AC-greeting-001/1\n"
    d = work_pr(tmp_path, [commit("a" * 40, [f], role="test-writer")], patches={f: patch})
    res = evaluate(d, P)
    hits = [i for i in res.observed if i.rule == "existing-test-changed"]
    assert [(i.file, i.ref) for i in hits] == [(f, "AC-notes-001")]      # işin kendi senaryosu (AC-greeting) işaretlenmez
