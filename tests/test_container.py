"""Container runner'ı: komut satırı, kimlik bilgisinin sızmaması, factory-test izni ve Docker kapalıyken bekleme."""
from __future__ import annotations

import ast
import io
import re
import subprocess
import tarfile

import pytest
import yaml

from orchestrator import container, sessions

from .test_gateway import P, WI, FakeRepo, run
from .test_multi_repo import WEB, world  # noqa: F401

SECRET = "sk-ant-oat01-deneme-degeri"


@pytest.fixture
def token(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", SECRET)


@pytest.fixture
def calls(monkeypatch, token):
    """Docker yerine kayıt tutan sahte; agent hemen `done` yazar."""
    seen = []
    monkeypatch.setattr(container, "image", lambda policy: "img")
    monkeypatch.setattr(container, "ensure_egress", lambda tag, hosts: seen.append(("egress", hosts)))
    monkeypatch.setattr(container, "prepare_deps", lambda tag, repo: "vol")

    now = {}

    def fake(cmd, **kw):
        if cmd[1] == "create":
            now["cmd"], now["env"] = cmd, kw["env"]
        elif cmd[1] == "start":
            seen.append((now["cmd"], {"env": now["env"], "input": kw["input"]}))
            (now["ws"] / "outbox" / "request.json").write_text('{"type": "done"}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, '{"is_error": false, "total_cost_usd": 0.1, "num_turns": 2}', "")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(container, "copy_in", lambda name, src, dest: now.update(ws=src))
    monkeypatch.setattr(container, "copy_out", lambda name, src, dest: None)
    monkeypatch.setattr(container.subprocess, "run", fake)
    monkeypatch.setattr(container.shutil, "which", lambda n: n)
    return seen


def session(tmp_path, role, tests=None):
    return sessions.run_session(policy=P, home=tmp_path, repo=FakeRepo(), table=P.path_table(), role_name=role, work_item=WI, task="görev", inputs={}, tests=tests)


def test_agent_runs_in_isolated_container_without_token_on_command_line(tmp_path, calls):
    assert session(tmp_path, "intent-agent").ok
    assert calls[0] == ("egress", ["api.anthropic.com"])
    cmd, kw = calls[1]
    assert cmd[cmd.index("--network") + 1] == container.NET and "no-new-privileges" in cmd and SECRET not in " ".join(cmd)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in cmd and kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == SECRET
    assert "Bash" in cmd[cmd.index("--disallowedTools"):] and not any("factory-test" in a for a in cmd)
    assert "-v" not in cmd and str(tmp_path) not in " ".join(cmd)   # operator makinesinden hiçbir klasör bağlanmaz


def test_write_permission_does_not_depend_on_the_current_folder(tmp_path, calls):
    """Göreli kural, agent `cd` yapınca geçersiz kalıyordu (2026-12-26, conduit-hub#48)."""
    assert session(tmp_path, "coder", {"command": "npm test"}).ok
    cmd = calls[1][0]
    allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
    assert {"Read(//ws/**)", "Edit(//ws/outbox/**)", "Edit(//ws/repo/**)"} <= set(allowed) and not any("(./" in a for a in allowed)


def test_refused_writes_are_named_in_the_error(tmp_path, monkeypatch, calls):
    out = '{"is_error": false, "permission_denials": [{"tool_name": "Edit"}, {"tool_name": "Write"}, {"tool_name": "Bash"}]}'
    monkeypatch.setattr(container.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, out, ""))
    res = session(tmp_path, "coder")
    assert not res.ok and "2 yazma isteği" in res.error


def test_only_coder_gets_the_test_command(tmp_path, calls):
    cfg = {"command": "npm test"}
    assert session(tmp_path, "coder", cfg).ok
    cmd, kw = calls[1]
    assert "Bash(factory-test)" in cmd and "Bash" not in cmd[cmd.index("--disallowedTools"):] and "vol:/deps:ro" in cmd and "factory-test" in kw["input"]
    res = session(tmp_path, "test-writer", cfg)
    assert not (res.workspace / "input" / "tests.json").exists() and not any("factory-test" in a for a in calls[3][0])


def test_token_written_by_agent_is_not_pushed(tmp_path, monkeypatch, token):
    res, repo = run(tmp_path, monkeypatch, "coder", [("services/api/src/app/notes.py", f'K = "{SECRET}"\n')])
    assert res.violations == ["services/api/src/app/notes.py (kimlik bilgisi içeriyor)"]
    with pytest.raises(PermissionError):
        sessions.push(res, repo, branch="b", base_ref="origin/main", work_item=WI, summary="x", policy=P)
    res, _ = run(tmp_path, monkeypatch, "intent-agent", request={"type": "done", "summary": SECRET})
    assert not res.ok and SECRET not in res.error


def test_sessions_started_in_the_same_second_do_not_share_a_workspace(tmp_path, monkeypatch, calls):
    monkeypatch.setattr(sessions.time, "time", lambda: 1000.0)
    a, b = session(tmp_path, "coder"), session(tmp_path, "coder")
    assert a.workspace != b.workspace and a.workspace.is_dir() and b.workspace.is_dir()


def test_docker_down_waits_without_counting_a_failure(world, monkeypatch):  # noqa: F811
    o, gh, wi, seen = world
    monkeypatch.setattr(container, "available", lambda: False)
    n = len(seen)
    for _ in range(4):
        assert o.session(wi, "coder", "görev", {}) is None
    assert len(seen) == n and wi.state != "parked" and not wi.data.get("session_failures")
    assert [r["event"] for r in o.store.audit_rows(wi.id, 1000)].count("runner.unavailable") == 1


def test_docker_is_started_once_and_the_session_runs(world, monkeypatch):  # noqa: F811
    """Makine yeniden açıldı, motor kapalı kaldı: işler 3,5 saat bekledi, kimseye haber gitmedi."""
    o, gh, wi, seen = world
    up, tried = [False], []

    def start(command, wait):
        tried.append(command)
        up[0] = len(tried) == 2
        return up[0]
    monkeypatch.setattr(container, "available", lambda: up[0])
    monkeypatch.setattr(container, "start", start)
    assert o.session(wi, "coder", "görev", {}) is None and o.session(wi, "coder", "görev", {}) is None
    assert len(tried) == 1 and o._runner_since   # sık sık denenmez
    o._runner_next = 0
    n = len(seen)
    assert o.session(wi, "coder", "görev", {}) is not None and len(seen) == n + 1 and not o._runner_since
    assert [r["detail"]["ok"] for r in o.store.audit_rows(wi.id, 1000) if r["event"] == "runner.started"] == [False, True]


def test_test_command_comes_from_project_manifest(world):  # noqa: F811
    o, gh, wi, seen = world
    fy = {"spec_home": "h", "services": {"web": {"repo": "conduit-web", "test": {"command": "npm test"}}}}
    assert o.agent_tests(wi, fy, WEB) is None   # agent_tests yazılmamış repoda komut verilmez
    real = yaml.safe_load((P.root / "projects.yaml").read_text(encoding="utf-8"))["projects"]["conduit"]["agent_tests"]
    o.policy.projects["projects"][wi.project]["agent_tests"] = real
    got = o.agent_tests(wi, fy, WEB)
    assert got["command"] == "npm test" and got["after"] == ["npm run typecheck"]
    assert "own" not in got or got["own"]["change"] == wi.data["change_id"]
    wi.data["change_id"] = "add-x"
    assert o.agent_tests(wi, fy, WEB)["own"] == {"dir": "tests", "change": "add-x"}
    out = " FAIL  tests/a.test.tsx > x\n FAIL  tests/a.test.tsx > y\n FAIL  tests/b.test.tsx > z\n"
    assert set(re.findall(got["retry"]["failed"], out, re.M)) == {"tests/a.test.tsx", "tests/b.test.tsx"}


def test_own_tests_are_found_when_the_change_name_is_in_a_constant():
    """Ad sabitte durunca dosya bulunamıyor, argümansız komut bütün paketi koşuyordu (conduit-hub#683: 8 dakika)."""
    tree = ast.parse((P.root / "agent" / "factory-test").read_text(encoding="utf-8"))
    ns = {"re": re}
    exec(compile(ast.Module([n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "owns"], []), "factory-test", "exec"), ns)
    owns = ns["owns"]
    assert owns('it("[fix-limit#1.1] sayar")', "fix-limit") and owns('CHANGE = "fix-limit"', "fix-limit")
    assert not owns('CHANGE = "fix-limit-and-self"', "fix-limit") and not owns('"[re-fix-limit#1.1]"', "fix-limit")


def test_docker_trouble_is_not_the_agents_failure(world, monkeypatch, token):  # noqa: F811
    """Paylaşım koptuğunda iş üç denemede park edilmişti (2026-12-26, conduit-hub#79)."""
    o, gh, wi, seen = world
    monkeypatch.setattr(container, "available", lambda: True)
    monkeypatch.setattr(sessions, "run_agent", lambda *a, **k: {"is_error": True, "infra": True, "result": "container: docker create: input/output error"})
    for _ in range(5):
        o._runner_retry = 0
        assert o.session(wi, "coder", "görev", {}) is None
    assert wi.state != "parked" and not wi.data.get("session_failures") and o._runner_down
    rows = len(o.store.audit_rows(wi.id, 1000))
    assert o.session(wi, "coder", "görev", {}) is None and len(o.store.audit_rows(wi.id, 1000)) == rows   # ara verilirken yeni session açılmaz


def test_files_from_the_container_stay_in_the_workspace(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        def add(name, data=b"x", **kw):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            for k, v in kw.items():
                setattr(info, k, v)
            tar.addfile(info, io.BytesIO(data))
        add("repo/src/a.py", "ş".encode())
        add("repo/../../kacak.txt")
        add("/mutlak.txt")
        add("repo/c:/x.txt")
        add("repo/link", b"", type=tarfile.SYMTYPE, linkname="/etc/passwd")
    container.unpack(buf.getvalue(), tmp_path / "ws")
    assert [p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()] == ["ws/repo/src/a.py"]
