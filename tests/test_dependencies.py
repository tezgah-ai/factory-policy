"""Coder'ın yeni dependency'si: kesin sürüm, onaylı change'de adı, npm lockfile'ı ve coder'a geri dönüş."""
from __future__ import annotations

import json

import pytest

from checks.gate_policy import manifest_scope_ok
from orchestrator import dependencies, sessions

from .helpers import write
from .test_multi_repo import PKG, WEB, drive, fetch_once, policy, world  # noqa: F401

TOML = '[project]\nname = "api"\ndependencies = [\n  "fastapi==0.168.4",\n]\n'


def add(pkg: str, ver: str) -> str:
    d = json.loads(PKG)
    d["dependencies"][pkg] = ver
    return json.dumps(d, indent=2) + "\n"


def run(tmp_path, files, base, changed, plan=""):
    return dependencies.process(write(tmp_path / "ws", files), changed, base.get, plan, {})


def test_npm_lock_is_built_from_branch_not_from_coder(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(dependencies, "npm_lock", lambda pkg, lock, env: calls.append(lock) or ("yeni\n", ""))
    base = {"package.json": PKG, "package-lock.json": "eski\n"}
    pk, problems, extra = run(tmp_path, {"package.json": add("marked", "16.4.1"), "package-lock.json": "coder yazdı\n"}, base,
                              ["package.json", "package-lock.json"], "- [ ] 1.1 `marked` paketiyle çevir")
    assert calls == ["eski\n"] and problems == [] and extra == ["package-lock.json"]
    assert (tmp_path / "ws" / "package-lock.json").read_text(encoding="utf-8") == "yeni\n"
    assert pk == [{"file": "package.json", "package": "marked", "version": "16.4.1", "new": True, "planned": True}]
    # yalnızca lockfile değişmişse branch'teki hâli geri gelir, npm koşmaz
    run(tmp_path, {"package.json": PKG, "package-lock.json": "kötü\n"}, base, ["package-lock.json"])
    assert len(calls) == 1 and (tmp_path / "ws" / "package-lock.json").read_text(encoding="utf-8") == "eski\n"


@pytest.mark.parametrize("ver", ["^16.4.1", "latest", "https://x.test/a.tgz", "git+https://github.com/a/b.git", "file:../x", "npm:baska@1.0.0"])
def test_inexact_npm_version_never_reaches_npm(tmp_path, monkeypatch, ver):
    monkeypatch.setattr(dependencies, "npm_lock", lambda *a: pytest.fail("npm koşmamalı"))
    _, problems, _ = run(tmp_path, {"package.json": add("marked", ver)}, {"package.json": PKG, "package-lock.json": "eski\n"}, ["package.json"])
    assert len(problems) == 1 and "kesin sürüm" in problems[0]


def test_python_version_must_be_exact_and_exist(tmp_path, monkeypatch):
    monkeypatch.setattr(dependencies, "on_pypi", lambda n, v: v != "99.0.0")

    def one(line, plan=""):
        return run(tmp_path, {"pyproject.toml": TOML.replace("\n]\n", f'\n  "{line}",\n]\n')}, {"pyproject.toml": TOML}, ["pyproject.toml"], plan)
    pk, problems, extra = one("argon2-cffi==25.1.0", "`argon2-cffi` ile")
    assert problems == extra == [] and pk[0]["planned"] and pk[0]["version"] == "25.1.0"
    assert "PyPI'da yok" in one("argon2-cffi==99.0.0")[1][0]
    assert "kesin sürüm" in one("argon2-cffi>=25")[1][0]
    assert one("psycopg[binary]==3.3.11")[1] == []


def test_planned_needs_the_exact_name(tmp_path, monkeypatch):
    monkeypatch.setattr(dependencies, "npm_lock", lambda *a: ("y", ""))
    base = {"package.json": PKG, "package-lock.json": "e"}
    assert run(tmp_path, {"package.json": add("marked", "1.0.0")}, base, ["package.json"], "`marked-react` ile")[0][0]["planned"] is False
    assert run(tmp_path, {"package.json": add("@types/marked", "1.0.0")}, base, ["package.json"], "`@types/marked` ile")[0][0]["planned"] is True


def coder_adds(monkeypatch, versions: list[str]):
    """Web coder'ı her turda sıradaki sürümü yazar."""
    real, prompts = sessions.run_agent, []

    def agent(ws, prompt, role, pol, home):
        out = real(ws, prompt, role, pol, home)
        if prompt.startswith("# Rol: coder") and not (ws / "context" / "conduit-web").exists():
            prompts.append(prompt)
            if versions:
                (ws / "repo" / "package.json").write_text(add("marked", versions.pop(0)), encoding="utf-8", newline="\n")
        return out
    monkeypatch.setattr(sessions, "run_agent", agent)
    return prompts


def test_wrong_version_returns_to_coder_without_waiting_for_ci(world, monkeypatch):  # noqa: F811
    o, gh, wi, seen = world
    monkeypatch.setattr(dependencies, "npm_lock", lambda pkg, lock, env: ("yeni\n", "") if '"16.4.1"' in pkg else (None, "npm error notarget No matching version found for marked@999.0.0"))
    prompts = coder_adds(monkeypatch, ["999.0.0", "16.4.1"])
    wi = drive(o, wi, {"merged_test", "parked"})
    assert wi.state == "merged_test", wi.parked_reason
    assert sorted(n for r, n, _ in seen if r == "coder") == ["conduit-api", "conduit-web", "conduit-web"]   # api yeniden koşmaz
    assert "No matching version" in prompts[1] and wi.data["rounds"]["build"] == 1
    repo = o.repo(WEB)
    ref = f"origin/wi/{wi.id}/work"
    assert repo.git("show", f"{ref}:package-lock.json") == "yeni\n" and '"16.4.1"' in repo.git("show", f"{ref}:package.json")
    assert repo.git("show", f"{ref}:src/new.tsx")   # ilk turun kodu kaybolmaz
    ev = [r["detail"] for r in o.store.audit_rows(wi.id, 1000) if r["event"] == "dependencies.changed"]
    assert [bool(e["problems"]) for e in ev] == [True, False] and ev[1]["packages"][0]["planned"] is False


def test_lockfile_commit_passes_manifest_scope():
    assert manifest_scope_ok("package.json", PKG, add("marked", "16.4.1"), policy())[0]
    assert policy().path_table().classify("package-lock.json") == "code"


VULN = {"severity": "high", "title": "yavaş", "affected": "<14.3.3", "fixed": True}


@pytest.mark.parametrize("mode,adv,back", [("enforce", VULN, True), ("observe", VULN, False), ("off", VULN, False),
                                           ("enforce", VULN | {"severity": "low"}, False), ("enforce", VULN | {"fixed": False}, False)])
def test_vulnerable_version_returns_to_coder(tmp_path, monkeypatch, mode, adv, back):
    monkeypatch.setattr(dependencies, "npm_lock", lambda *a: ("yeni\n", ""))
    monkeypatch.setattr(dependencies, "npm_advisories", lambda pkg, lock, names, env: {n: [adv] for n in names})
    ws = write(tmp_path / "ws", {"package.json": add("markdown-it", "14.2.0")})
    pk, problems, _ = dependencies.process(ws, ["package.json"], {"package.json": PKG, "package-lock.json": "e"}.get, "", {}, {"advisories": mode, "npm_level": "high"})
    assert bool(problems) is back and (not back or "14.3.3" in problems[0])
    assert ("advisories" in pk[0]) is (mode != "off")


def test_vulnerable_python_version_returns_to_coder(tmp_path, monkeypatch):
    monkeypatch.setattr(dependencies, "on_pypi", lambda n, v: True)
    monkeypatch.setattr(dependencies, "pypi_advisories", lambda n, v: [{"severity": None, "title": "t", "affected": "düzeltilen sürüm: 2.15.1", "fixed": True}] if v == "2.12.1" else [])
    for ver, back in (("2.12.1", True), ("2.15.1", False)):
        ws = write(tmp_path / ver, {"pyproject.toml": TOML.replace("\n]\n", f'\n  "pyjwt=={ver}",\n]\n')})
        assert bool(dependencies.process(ws, ["pyproject.toml"], {"pyproject.toml": TOML}.get, "", {}, {"advisories": "enforce"})[1]) is back
