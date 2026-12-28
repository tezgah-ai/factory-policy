"""Park, `resume`, merge reddi, takip issue'su ve yedek (Faz 2 retrospektifi: R1–R4, R7, R11)."""
from __future__ import annotations

import sqlite3

import pytest

from checks.common.github import GitHubError
from checks.common.policy import Policy
from orchestrator import report
from orchestrator.sessions import SessionResult
from tests.test_multi_repo import API, HUB, WEB, drive, fetch_once, world  # noqa: F401  (fixture'lar)
from tests.test_orchestrator import OPERATOR, REPO, FakeGH, orch

SHA = "a" * 40
LIM = Policy().limits["orchestrator"]


class FlowGH(FakeGH):
    """Tek PR'lı akış: gate-policy her istekte `gate` listesindeki sıradaki sonucu yazar; merge `refuse` kez reddedilir."""

    def __init__(self, gate=(), refuse=0):
        super().__init__()
        self.gate, self.refuse, self.labels, self.merged, self.comments, self.st, self.puts = list(gate), refuse, [], False, [], [], 0

    def get(self, path, **kw):
        if path.endswith("/actions/runs"):
            return {"workflow_runs": [{"name": "ci", "run_number": 1, "run_attempt": 1, "status": "completed", "conclusion": "success"}]}
        if "/pulls/" in path:
            return {"merged": self.merged, "state": "open", "head": {"ref": "x"}, "merge_commit_sha": "m" * 40}
        if "/issues/" in path:
            return {"state": "open", "title": "t", "body": "", "labels": [{"name": n} for n in self.labels]}
        return super().get(path, **kw)

    def paginate(self, path, **kw):
        if path.endswith("/statuses"):
            return self.st
        if path.endswith("/reviews"):
            return [{"submitted_at": "2026-12-25T10:00:00Z", "state": "APPROVED", "commit_id": SHA, "user": OPERATOR, "body": ""}]
        if path.endswith("/issues/1/comments"):
            return self.comments
        return []

    def post(self, path, body=None, **kw):
        super().post(path, body)
        if path.endswith("/labels"):
            self.labels += body["labels"]
        if path.endswith("factory-checks.yml/dispatches") and self.gate:
            self.st.insert(0, {"context": "gate-policy", "state": self.gate.pop(0), "created_at": "2099-01-01T00:00:00Z"})
        return {"number": 77}

    def delete(self, path, **kw):
        name = path.split("/")[-1]
        self.labels = [n for n in self.labels if n != name]

    def patch(self, path, body=None, **kw):
        return {}

    def put(self, path, body=None, **kw):
        self.puts += 1
        if self.refuse:
            self.refuse -= 1
            raise GitHubError(405, "PUT", path, "Merge conflict")
        self.merged = True
        return {"sha": "m" * 40}


def start(tmp_path, gh, state="spec", step="", **data):
    o = orch(tmp_path, gh)
    o.policy = Policy()
    o.policy.__dict__["identity"] = {**o.policy.identity, "mode": "bootstrap"}   # gerçek App key'i kullanılmaz
    wi = o.store.create("factory-drill-fixture", REPO, 1, "sha")
    wi.data.update({"spec_pr": 2, "spec_head": SHA, "change_id": "x"} | data)
    o.store.transition(wi, state, step)
    o.ahead = lambda wi: {}   # sahte GitHub'ın git uzağı yok; sıra test_side_by_side.py'de denenir
    return o


def ticks(o, n):
    for _ in range(n):
        o.advance(o.store.all()[0])
    return o.store.all()[0]


def events(o, name):
    return [r for r in o.store.audit_rows() if r["event"] == name]


def test_one_transient_gate_failure_is_retried_without_a_human(tmp_path):
    o = start(tmp_path, FlowGH(["failure", "success"]))
    wi = ticks(o, 4)
    assert o.gh.merged and wi.state in ("spec", "tests_red")
    assert len(events(o, "gate_policy.retried")) == 1 and not any("parked" in r["detail"]["to"] for r in events(o, "transition"))


def test_approved_spec_continues_after_resume(tmp_path):
    """R1: onay daha önce okunmuştur; `resume` sonrası yeniden onay beklenmez."""
    o = start(tmp_path, FlowGH(["failure", "failure", "success"]))
    assert ticks(o, 3).state == "parked"
    o.gh.labels.append("resume")
    ticks(o, 3)
    assert o.gh.merged
    assert len(events(o, "point1.approved")) == 1


def test_revise_written_while_parked_wins_over_old_approval(tmp_path):
    o = start(tmp_path, FlowGH(["failure", "failure"]))
    assert ticks(o, 3).state == "parked"
    o.gh.comments = [{"id": 9, "body": "/revise daralt", "user": OPERATOR, "created_at": "2026-12-25T11:00:00Z"}]
    o.gh.labels.append("resume")
    wi = ticks(o, 2)
    assert wi.state == "intent" and "regate" not in wi.data and not o.gh.merged


def test_refused_merge_parks_and_resume_tries_again(tmp_path):
    """R3: reddedilen merge sonsuza kadar denenmez."""
    o = start(tmp_path, FlowGH(["success", "success"], refuse=LIM["merge_refusals"]))
    wi = ticks(o, 50)
    assert wi.state == "parked" and "Merge conflict" in wi.parked_reason and o.gh.puts == LIM["merge_refusals"]
    assert "needs:technical" in o.gh.labels and len(events(o, "point1.approved")) == 1
    o.gh.labels.append("resume")
    ticks(o, 3)
    assert o.gh.merged


def test_few_refusals_do_not_park(tmp_path):
    o = start(tmp_path, FlowGH(["success"], refuse=LIM["merge_refusals"] - 1))
    ticks(o, LIM["merge_refusals"] + 1)
    assert o.gh.merged and not any("parked" in r["detail"]["to"] for r in events(o, "transition"))


@pytest.mark.parametrize("recorded", [True, False], ids=["adim-kayitli", "eski-kayit"])
def test_archive_continues_after_resume(tmp_path, recorded):
    """R2: `deployed_test`'in boş adımı yoktur; bu düzeltmeden önce park edilmiş iş de ilerler."""
    o = start(tmp_path, FlowGH(["failure", "failure", "success"]), "deployed_test", "archive_ci", archive_pr=6, archive_head=SHA, regate=True)
    wi = ticks(o, 3)
    assert wi.state == "parked"
    if not recorded:
        wi.data.pop("resume_at")
        o.store.save(wi)
    o.gh.labels.append("resume")
    wi = ticks(o, 3)
    assert (wi.state, wi.step) == ("deployed_test", "done")


def test_failed_archive_command_resumes_at_archive(tmp_path):
    o = start(tmp_path, FlowGH(), "deployed_test", "archive")
    o.park(o.store.all()[0], "archive döngüsü")
    o.gh.labels.append("resume")
    wi = ticks(o, 1)
    assert (wi.state, wi.step) == ("deployed_test", "archive")


def test_verify_gate_resume_does_not_rerun_reviewers(world):   # noqa: F811
    """R7: gate-policy yüzünden park edilen iş reviewer'ları yeniden koşmaz; ikinci kez kalırsa verify baştan koşar."""
    o, gh, wi, seen = world
    real, fail = gh.post, {"n": 2 + LIM["gate_retries"]}   # ilk istek + otomatik tekrar; `resume` sonrası bir kez daha

    def post(path, body=None, **kw):
        if f"{API}/statuses/" in path and body["context"] == "gate-policy" and fail["n"]:
            fail["n"] -= 1
            body = {**body, "state": "failure"}
        return real(path, body, **kw)
    gh.post = post
    wi = drive(o, wi, {"parked", "merged_test"})
    assert wi.state == "parked"
    labels = ["resume"]
    get = gh.get
    gh.get = lambda path, **kw: {**get(path, **kw), "labels": [{"name": n} for n in labels]} if "/issues/" in path else get(path, **kw)
    before = len(seen)
    o.advance(wi)
    labels.clear()
    wi = drive(o, wi, {"parked", "merged_test"})
    assert wi.state == "parked" and len(seen) == before
    labels.append("resume")
    o.advance(wi)
    labels.clear()
    wi = drive(o, wi, {"parked", "merged_test"})
    assert wi.state == "merged_test", wi.parked_reason
    assert sorted(r for r, *_ in seen[before:]) == ["code reviewer", "verifier"]
    assert [x[1] for x in gh.log if x[0] == "merge"] == [API, WEB, HUB]


def test_ci_timeout_resumes_waiting_instead_of_rewriting(tmp_path):
    o = start(tmp_path, FlowGH(), "build", "ci", work_head=SHA)
    o.ci_run = lambda *a, **k: None
    wi = o.store.all()[0]
    wi.data["waits"] = {"build": 0}
    o.store.save(wi)
    assert ticks(o, 1).state == "parked"
    o.gh.labels.append("resume")
    wi = ticks(o, 1)
    assert (wi.state, wi.step) == ("build", "ci")


FINDINGS = {"verifier": [], "code-reviewer": [
    {"severity": "low", "category": "out_of_scope_note", "summary": "not"},
    {"severity": "medium", "category": "security", "path": "conduit-api/src/a.py", "line": 8, "summary": "uzun username\n500 döner"}]}


def finished(tmp_path, gh, **data):
    o = start(tmp_path, gh, "deployed_test", "archive_ci", archive_pr=6, **data)
    o.finish(o.store.all()[0])
    return o, o.store.all()[0]


def test_open_findings_go_to_one_issue_and_report(tmp_path):
    o, wi = finished(tmp_path, FlowGH(), findings=FINDINGS)
    issues = [b for p, b in o.gh.posts if p.endswith("/issues")]
    assert len(issues) == 1 and issues[0]["body"].index("**medium**") < issues[0]["body"].index("**low**")
    assert "`conduit-api/src/a.py:8`: uzun username 500 döner" in issues[0]["body"]
    assert wi.data["findings_issue"] == 77 and "#77" in [b["body"] for p, b in o.gh.posts if p.endswith("/issues/1/comments")][-1]
    items = report.collect(o.store)
    assert "bulgu: 2 (1 issue; açık: 1)" in report.markdown(items, {(REPO, 77): True})
    assert "durumu okunamayan: 1" in report.markdown(items)


@pytest.mark.parametrize("notes", [[], [{"severity": "low", "category": "green_on_main", "summary": "test önce de geçiyordu"}]])
def test_no_findings_no_issue(tmp_path, notes):
    """"Önce de geçiyordu" notu bir iş istemez: Conduit'te takip satırlarının 182'de 121'i buydu."""
    o, _ = finished(tmp_path, FlowGH(), findings={"verifier": notes})
    assert not [p for p, _ in o.gh.posts if p.endswith("/issues")]


def test_tracking_and_backup_errors_do_not_stop_the_job(tmp_path, monkeypatch):
    gh = FlowGH()
    post = gh.post

    def failing(path, body=None, **kw):
        if path.endswith("/issues"):
            raise GitHubError(502, "POST", path, "bad gateway")
        return post(path, body, **kw)
    gh.post = failing
    (tmp_path / "dosya").write_text("x")
    monkeypatch.setenv("FACTORY_BACKUP_DIR", str(tmp_path / "dosya"))   # klasör açılamaz
    o, wi = finished(tmp_path, gh, findings=FINDINGS)
    assert wi.step == "done" and [r["detail"]["where"] for r in events(o, "error")] == ["track_findings", "backup"]


def test_backup_is_complete_and_old_ones_are_pruned(tmp_path, monkeypatch):
    d = tmp_path / "yedek"
    monkeypatch.setenv("FACTORY_BACKUP_DIR", str(d))
    o, wi = finished(tmp_path / "home", FlowGH())
    f, = d.iterdir()
    db = sqlite3.connect(f)
    assert db.execute("SELECT step FROM work_items").fetchone()[0] == "done"
    assert db.execute("SELECT COUNT(*) FROM audit WHERE event='transition'").fetchone()[0] == len(events(o, "transition"))
    db.close()
    (d / "baska.db").write_text("dokunulmaz")
    last = [o.store.backup(2) for _ in range(3)][-1]
    assert sorted(p.name for p in d.iterdir())[0] == "baska.db" and len(list(d.glob("factory-*.db"))) == 2 and last.is_file()


class RedCi(FlowGH):
    """`ci` ilk `red` koşuda dış servis hatasıyla kırmızı; yeniden koşulunca sıradaki sonuç gelir."""
    red, attempt = 1, 1

    def get(self, path, **kw):
        if path.endswith("/actions/runs"):
            return {"workflow_runs": [{"id": 5, "name": "ci", "run_number": 1, "run_attempt": self.attempt, "status": "completed", "conclusion": "failure" if self.attempt <= self.red else "success"}]}
        return super().get(path, **kw)

    def post(self, path, body=None, **kw):
        if path.endswith("/runs/5/rerun-failed-jobs"):
            self.attempt += 1
        return super().post(path, body, **kw)


@pytest.mark.parametrize("red,ends", [(1, "deployed_test"), (9, "parked")])
def test_archive_ci_is_rerun_once_before_parking(tmp_path, red, ends):
    """conduit-hub#127: Docker Hub 502 verdi, iş park edildi."""
    gh = RedCi(["success"] * 9)
    gh.red = red
    o = start(tmp_path, gh, "deployed_test", "archive_ci", archive_pr=6, archive_head=SHA, regate=True)
    wi = ticks(o, 5)
    assert wi.state == ends and gh.attempt == 2 and len(events(o, "ci.rerun")) == 1


def test_first_session_after_resume_knows_a_human_stepped_in(tmp_path):
    """conduit-hub#97: yol izni açıldı, ama coder eski raporu okuyup denemeden yine `blocked` gönderdi."""
    o = start(tmp_path, FlowGH(), state="build", read_upto=0)
    o.park(o.store.all()[0], "coder `blocked` talebi gönderdi: index.html yazılamıyor")
    o.gh.comments = [{"id": 9, "body": "index.html artık yazılabilir", "user": OPERATOR, "created_at": "2026-12-27T02:18:00Z"}]
    o.gh.labels.append("resume")
    o.advance(o.store.all()[0])
    wi = o.store.all()[0]
    assert wi.state == "build" and wi.data["read_upto"] == 9
    assert all(t in wi.data["resume_note"] for t in ("index.html yazılamıyor", "index.html artık yazılabilir", "yeniden dene"))
    lost = SessionResult("coder", False, error="koptu")
    o.session_end(wi, lost, False)
    assert "resume_note" in wi.data       # görevi gören session bitmedi: not sonrakine de gider
    o.session_end(wi, SessionResult("coder", True), False)
    assert "resume_note" not in wi.data
