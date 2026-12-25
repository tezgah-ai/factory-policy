"""Session runner ve session gateway (yerel profil).

Session runner: role göre süzülmüş bir workspace kurar ve agent runtime'ını (headless Claude Code) çalıştırır.
Session gateway: agent'ın bıraktığı değişikliği path ownership'e göre ön kontrolden geçirir ve rol adına push eder.

Agent'ın elinde GitHub token'ı yoktur; GitHub'a yalnızca gateway yazar (F3, K2). Workspace'te `.git` bulunmaz.
Yerel profilde container ve egress izolasyonu YOKTUR (bilinen açık); araç izinleri workspace klasörüyle sınırlanır.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from checks.common.paths import any_match
from checks.common.policy import Policy, schema_errors

from .gitops import Repo

IGNORE = re.compile(r"(^|/)(__pycache__|\.pytest_cache|node_modules|\.venv)(/|$)|\.pyc$")
SECRET_ENV = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_KEY|^GH_|^GITHUB_|^AZURE_|^ARM_|^AWS_|^CLAUDE|^ANTHROPIC_|^FACTORY_", re.I)


class HoldoutTable:
    """Holdout writer'ın workspace'i için path tablosu: `holdout/**` holdout class'ıdır (holdout reposuna push edilir);
    geri kalan yollar projenin tablosuna göre sınıflanır (workspace süzgeci için)."""

    def __init__(self, table):
        self.table = table

    def classify(self, path: str) -> str:
        return "holdout" if path.startswith("holdout/") else self.table.classify(path)


@dataclass
class Context:
    """Multi-repo: session'ın yazmadığı, `context/<repo>/` altında okuduğu repo. `paths` None ise rolün gördüğü
    bütün class'lar, değilse yalnızca bu desenlere uyan dosyalar (interface ve contract) verilir."""
    name: str
    repo: Repo
    paths: list[str] | None = None


@dataclass
class SessionResult:
    role: str
    ok: bool
    request: dict = field(default_factory=dict)
    changed: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    verdict: dict | None = None
    pr_body: str = ""
    cost_usd: float = 0.0
    turns: int = 0
    error: str = ""
    workspace: Path | None = None
    seconds: float = 0.0


def snapshot(root: Path) -> dict[str, str]:
    out = {}
    for p in root.rglob("*"):
        rel = p.relative_to(root).as_posix()
        if p.is_file() and not IGNORE.search(rel):
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def build_workspace(ws: Path, repo: Repo, role: dict, table, *, main_ref: str, branch_ref: str | None, inputs: dict[str, str],
                    context: list[Context] = (), branch: str | None = None) -> dict[str, str]:
    """Role göre süzülmüş workspace. Dönen değer repo/ klasörünün başlangıç snapshot'ıdır."""
    if ws.exists():
        shutil.rmtree(ws)
    (ws / "outbox").mkdir(parents=True)
    (ws / "input").mkdir()
    sees = role["sees"]
    classes = set(sees["classes"])
    ref = branch_ref if sees.get("ref") == "branch" and branch_ref else main_ref
    repo.export(ref, ws / "repo", keep=lambda p: table.classify(p) in classes)
    overlay = set(sees.get("branch_overlay") or [])
    if overlay and branch_ref and ref != branch_ref:
        # main'in üstüne work item branch'inin yalnızca verilen class'ları (test writer coder'ın kodunu görmez)
        changed = set(repo.changed_files(main_ref, branch_ref))
        repo.export(branch_ref, ws / "repo", keep=lambda p: p in changed and table.classify(p) in overlay)
    listing = []
    for c in context:
        c_ref = f"origin/{branch}" if sees.get("ref") == "branch" and branch and c.repo.has_branch(branch) else main_ref
        got = c.repo.export(c_ref, ws / "context" / c.name,
                            keep=lambda p, c=c: table.classify(p) in classes and (c.paths is None or any_match(c.paths, p)))
        listing += [f"context/{c.name}/{p}" for p in got]
    if context:
        (ws / "input" / "context-tree.txt").write_text("\n".join(sorted(listing)) + "\n", encoding="utf-8")
    for name, text in inputs.items():
        f = ws / "input" / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    snap = snapshot(ws / "repo")
    (ws / "input" / "tree.txt").write_text("\n".join(sorted(snap)) + "\n", encoding="utf-8")
    return snap


def clean_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}
    if os.environ.get("ANTHROPIC_API_KEY"):
        env["ANTHROPIC_API_KEY"] = os.environ["ANTHROPIC_API_KEY"]
    empty = home / "empty"
    empty.mkdir(parents=True, exist_ok=True)
    (empty / "gitconfig").touch()
    env.update(GH_CONFIG_DIR=str(empty), GIT_CONFIG_GLOBAL=str(empty / "gitconfig"), GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return env


def run_agent(ws: Path, prompt: str, role: dict, policy: Policy, home: Path) -> dict:
    """Headless Claude Code. Araçlar workspace klasörüyle sınırlıdır; ayar dosyaları yüklenmez."""
    lim = policy.limits["session"]
    exe = shutil.which("claude")
    if not exe:
        return {"is_error": True, "result": "claude CLI bulunamadı"}
    # Dosya araçları klasörle sınırlanır: herkes workspace'i okur ve outbox/'a yazar; yalnızca push
    # işlevi olan roller repo/'ya yazar. (CLI'de Write ve Edit'in izni `Edit(...)` kuralıyla verilir.)
    tools = ["Read(./**)", "Edit(./outbox/**)"]
    if "push" in role.get("gateway", []):
        tools.append("Edit(./repo/**)")
    for t in role.get("tools", []):
        if t.startswith("Bash") and lim.get("allow_bash", False):
            tools.append(t)
    cmd = [exe, "-p", "--model", role["models"][0], *(["--effort", role["effort"]] if role.get("effort") else []), "--output-format", "json", "--max-turns", str(lim["max_turns"]),
           "--setting-sources", "", "--allowedTools", *tools]
    denied = ["WebFetch", "WebSearch", "Agent", "Task", "NotebookEdit"] + ([] if lim.get("allow_bash", False) else ["Bash", "PowerShell"])
    cmd += ["--disallowedTools", *denied]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, input=prompt, cwd=ws, env=clean_env(home), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=lim["timeout_minutes"] * 60)
    except subprocess.TimeoutExpired:
        return {"is_error": True, "result": "session timeout", "seconds": time.time() - t0}
    (ws / "session.stdout.json").write_text(p.stdout or "", encoding="utf-8")
    try:
        out = json.loads(p.stdout)
    except Exception:
        out = {"is_error": True, "result": f"çıktı okunamadı (rc={p.returncode}): {(p.stderr or p.stdout or '')[-400:]}"}
    out["seconds"] = time.time() - t0
    return out


def run_session(*, policy: Policy, home: Path, repo: Repo, table, role_name: str, work_item: str, task: str,
                inputs: dict[str, str], main_ref: str = "origin/main", branch: str | None = None,
                context: list[Context] = ()) -> SessionResult:
    role = policy.role(role_name)
    ws = home / "sessions" / (f"{work_item}-{role_name}-" + (f"{repo.full_name.split('/')[1]}-" if context else "") + str(int(time.time())))
    branch_ref = f"origin/{branch}" if branch and repo.has_branch(branch) else None
    protocol = (policy.root / "roles" / "_protocol.md").read_text(encoding="utf-8")
    prompt_md = (policy.root / "roles" / role_name / "prompt.md").read_text(encoding="utf-8")
    full = f"{prompt_md}\n\n{protocol}\n\n# Bu session'ın görevi\n\n{task}\n"
    before = build_workspace(ws, repo, role, table, main_ref=main_ref, branch_ref=branch_ref, inputs={**inputs, "task.md": full}, context=context, branch=branch)
    out = run_agent(ws, full, role, policy, home)
    res = SessionResult(role_name, ok=not out.get("is_error", False), workspace=ws, cost_usd=float(out.get("total_cost_usd") or 0),
                        turns=int(out.get("num_turns") or 0), seconds=round(out.get("seconds", 0), 1))
    if not res.ok:
        res.error = str(out.get("result") or out.get("subtype") or "session başarısız")[:500]
        return res
    # outbox
    req_file = ws / "outbox" / "request.json"
    try:
        res.request = json.loads(req_file.read_text(encoding="utf-8")) if req_file.is_file() else {}
    except Exception as e:
        res.ok, res.error = False, f"outbox/request.json okunamadı: {e}"
        return res
    rtype = res.request.get("type")
    if rtype not in role.get("request_types", []):
        res.ok, res.error = False, f"request type `{rtype}` bu rol için tanımlı değil ({role.get('request_types')})"
        return res
    # Agent dosya silemez; silinecek yolları request'te bildirir ve gateway uygular (path ownership'e tabidir)
    root = (ws / "repo").resolve()
    for rel in res.request.get("delete") or []:
        target = (root / str(rel).replace("\\", "/").removeprefix("repo/")).resolve()
        if root in target.parents and target.is_file():
            target.unlink()
    pr = ws / "outbox" / "pr.md"
    res.pr_body = pr.read_text(encoding="utf-8") if pr.is_file() else ""
    vf = ws / "outbox" / "verdict.json"
    if "verdict" in role.get("gateway", []) and rtype == "done":
        try:
            res.verdict = json.loads(vf.read_text(encoding="utf-8"))
            errs = schema_errors("review-findings", res.verdict, policy.root)
        except Exception as e:
            errs = [str(e)]
        if errs:
            res.ok, res.error = False, "outbox/verdict.json geçersiz: " + "; ".join(errs[:3])
            return res
    # değişiklikler ve path ownership ön kontrolü
    after = snapshot(ws / "repo")
    res.changed = sorted(p for p, h in after.items() if before.get(p) != h)
    res.deleted = sorted(p for p in before if p not in after)
    own = role.get("path_class")
    for p in res.changed + res.deleted:
        cls = table.classify(p)
        if "push" not in role.get("gateway", []) or cls != own:
            res.violations.append(f"{p} ({cls})")
    return res


def push(result: SessionResult, repo: Repo, *, branch: str, base_ref: str, work_item: str, summary: str, policy: Policy,
         token: str | None = None) -> str | None:
    """Gateway push'u: değişikliği rol adına commit'ler. İhlal varsa hiçbir şey push edilmez.
    apps modunda `token` rolün App'inin installation token'ıdır; bootstrap modunda None (operator token'ı)."""
    if result.violations:
        raise PermissionError("path ownership ön kontrolü: " + ", ".join(result.violations[:8]))
    src = result.workspace / "repo"

    def apply(wt: Path) -> None:
        for rel in result.changed:
            dst = wt / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src / rel, dst)
        for rel in result.deleted:
            (wt / rel).unlink(missing_ok=True)

    ident = policy.identity
    author = (f"factory {result.role}", ident["bootstrap_commit_email"])
    msg = f"{summary}\n\nFactory-Work-Item: {work_item}\nFactory-Role: {result.role}\n"
    return repo.commit_and_push(branch, base_ref, apply, msg, author, token=token)
