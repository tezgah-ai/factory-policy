"""Container runner'ı: komut satırı, kimlik bilgisinin sızmaması, factory-test izni ve Docker kapalıyken bekleme."""
from __future__ import annotations

import subprocess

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

    def fake(cmd, **kw):
        ws = next(a for a in cmd if a.endswith(":/ws")).removesuffix(":/ws")
        seen.append((cmd, kw))
        (container.Path(ws) / "outbox" / "request.json").write_text('{"type": "done"}', encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, '{"is_error": false, "total_cost_usd": 0.1, "num_turns": 2}', "")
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
    mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"]
    assert len(mounts) == 2 and all(str(tmp_path) in m for m in mounts)   # yalnızca workspace ve session kaydı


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


def test_test_command_comes_from_project_manifest(world):  # noqa: F811
    o, gh, wi, seen = world
    fy = {"spec_home": "h", "services": {"web": {"repo": "conduit-web", "test": {"command": "npm test"}}}}
    assert o.agent_tests(wi, fy, WEB) is None   # agent_tests yazılmamış repoda komut verilmez
    real = yaml.safe_load((P.root / "projects.yaml").read_text(encoding="utf-8"))["projects"]["conduit"]["agent_tests"]
    o.policy.projects["projects"][wi.project]["agent_tests"] = real
    assert o.agent_tests(wi, fy, WEB) == {"command": "npm test", "after": ["npm run typecheck"]}
