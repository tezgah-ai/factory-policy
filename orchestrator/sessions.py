"""Session runner ve session gateway (yerel profil).

Session runner: role göre süzülmüş bir workspace kurar ve agent runtime'ını (headless Claude Code) çalıştırır.
Session gateway: agent'ın bıraktığı değişikliği path ownership'e göre ön kontrolden geçirir ve rol adına push eder.

Agent'ın elinde GitHub token'ı yoktur; GitHub'a yalnızca gateway yazar (F3, K2). Workspace'te `.git` bulunmaz.
`session.runner: docker` iken agent egress'i sınırlı bir container'da çalışır (container.py); `local` iken doğrudan operator
makinesinde çalışır ve izolasyon yoktur. İki durumda da araç izinleri workspace klasörüyle sınırlanır.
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from checks.common.paths import any_match
from checks.common.policy import Policy, schema_errors

from . import container
from .gitops import Repo

IGNORE = re.compile(r"(^|/)(__pycache__|\.pytest_cache|node_modules|\.venv)(/|$)|\.pyc$")
TESTS_NOTE = """
## Testleri koşma

Bu session'da tek bir komut çalıştırabilirsin: `factory-test`. `repo/` klasörünün kopyasında bu reponun unit test'lerini ve kontrollerini koşar.

- `factory-test`: bu işin testleri ve kontroller. `factory-test <argüman>`: yalnızca test komutu, argüman eklenerek (örnek: `factory-test tests/test_x.py`).
- Değiştirdiğin dosyaların eski testlerini de argümanla koş; bütün paketi koşmaya çalışma, onu push'tan sonra CI birkaç dakikada koşar. Düşen dosyalar kendiliğinden tek başına yeniden koşulabilir; çıktının sonunda hangi hatanın gerçek olduğu yazar.
- `factory-test` komutlarını aynı anda verme; birinin sonucunu bekle, sonra ötekini koş.
- `done` göndermeden önce `factory-test`'i koş ve senin düzeltebileceğin hataları gider. Acceptance test'ler burada koşmaz; onları CI koşar.
- Bir koşu süre sınırında bitmezse (`… saniyede bitmedi`) onu parça parça tamamlamaya çalışma: işin testleri ve değiştirdiğin dosyaların testleri geçince `done` gönder; CI'da düşen olursa sana döner. Session'ın süresi sınırlıdır; dolarsa yazdığın kod kaybolur.
- Ağ kapalıdır: bu turda eklediğin yeni bir paket kurulu değildir ve onu import eden testler burada geçmez. Bunu düzeltmeye çalışma; CI kurar.
"""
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
    infra: bool = False   # container hazırlanamadı ya da çıktısı alınamadı; agent'ın hatası değil

    @property
    def limited(self) -> bool:
        return not self.ok and usage_limited(self.error)


USAGE_LIMIT = re.compile(r"hit your [\w -]*limit", re.I)
RESETS = re.compile(r"resets (?:([A-Z][a-z]{2} \d{1,2})(?:,| at)? )?(\d{1,2})(?::(\d\d))? ?(am|pm) \(UTC\)", re.I)


def usage_limited(error: str) -> bool:
    """Hesabın kullanım sınırı doldu mu? Agent'ın ya da işin hatası değildir; bütün session'lar aynı nedenle düşer."""
    return bool(USAGE_LIMIT.search(error or ""))


def limit_ends(error: str, now: float, recheck: float) -> float:
    """Yeni session'ın açılabileceği an. Mesajdaki saat okunur; en çok `recheck` saniye beklenir: saat okunamasa da, sınır erken
    kalksa da iş uzun süre durmaz."""
    if not (m := RESETS.search(error)):
        return now + recheck
    t = datetime.fromtimestamp(now, timezone.utc)
    try:
        day = datetime.strptime(f"{t.year} {m[1]}", "%Y %b %d") if m[1] else t
        end = t.replace(month=day.month, day=day.day, hour=int(m[2]) % 12 + 12 * (m[4].lower() == "pm"), minute=int(m[3] or 0), second=0, microsecond=0)
    except ValueError:
        return now + recheck
    if not m[1] and end < t - timedelta(hours=1):   # saat ertesi güne ait; az önce geçmiş saat ise sınır yeni kalkmıştır
        end += timedelta(days=1)
    return min(max(end.timestamp(), now) + 60, now + recheck)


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
    if docs := sees.get("main_paths"):   # spec'in atıf yaptığı belgeler; main'den alınır, coder'ın branch'inde yazdığı metin girmez
        repo.export(main_ref, ws / "repo", keep=lambda p: any_match(docs, p))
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
        f.write_bytes(text) if isinstance(text, bytes) else f.write_text(text, encoding="utf-8")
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


def leaked(text: str) -> bool:
    """Agent'ın kimliği bir çıktıya yazılmış mı? Container'da agent kendi token'ını okuyabilir; gateway onu dışarı geçirmez."""
    return any(v in text for v in container.auth_env().values())


def run_agent(ws: Path, prompt: str, role: dict, policy: Policy, home: Path) -> dict:
    """Headless Claude Code. Araçlar workspace klasörüyle sınırlıdır; ayar dosyaları yüklenmez."""
    lim = policy.limits["session"]
    boxed, tests = lim["runner"] == "docker", (ws / "input" / "tests.json").is_file()
    exe = shutil.which("claude")
    if not exe and not boxed:
        return {"is_error": True, "result": "claude CLI bulunamadı"}
    # Dosya araçları klasörle sınırlanır: herkes workspace'i okur ve outbox/'a yazar; yalnızca push
    # işlevi olan roller repo/'ya yazar. (CLI'de Write ve Edit'in izni `Edit(...)` kuralıyla verilir.)
    # Container'da kural mutlak yoldur: göreli kural session'ın o anki klasörüne göre okunur ve agent `cd` yapınca yazma izni düşer.
    at = "//ws" if boxed else "."
    tools = [f"Read({at}/**)", f"Edit({at}/outbox/**)"]
    if "push" in role.get("gateway", []):
        tools.append(f"Edit({at}/repo/**)")
    if boxed and tests:   # tek komut: projenin testlerini workspace'in kopyasında koşar
        tools += ["Bash(factory-test)", "Bash(factory-test *)"]
    cmd = ["-p", "--model", role["models"][0], *(["--effort", role["effort"]] if role.get("effort") else []), "--output-format", "json", "--max-turns", str(lim["max_turns"]),
           "--setting-sources", "", "--allowedTools", *tools]
    denied = ["WebFetch", "WebSearch", "Agent", "Task", "NotebookEdit"] + (["PowerShell"] if boxed and tests else ["Bash", "PowerShell"])
    cmd += ["--disallowedTools", *denied]
    t0 = time.time()
    if boxed:
        try:
            p, seconds = container.run(ws, prompt, cmd, policy, tests=tests)
        except container.RunnerError as e:
            return {"is_error": True, "infra": isinstance(e, container.InfraError), "result": f"container: {e}", "seconds": time.time() - t0}
        if p is None:
            return {"is_error": True, "result": "session timeout", "seconds": seconds}
        t0 = time.time() - seconds   # imaj ve dependency hazırlığı session süresine girmez
    else:
        try:
            p = subprocess.run([exe, *cmd], input=prompt, cwd=ws, env=clean_env(home), capture_output=True, text=True,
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
                context: list[Context] = (), tests: dict | None = None) -> SessionResult:
    """`tests`: agent'ın `factory-test` ile koşabildiği test ayarı (projects.yaml, agent_tests); yalnızca docker runner'da."""
    role = policy.role(role_name)
    if policy.limits["session"]["runner"] != "docker" or role_name not in policy.limits["session"]["run_tests"]:
        tests = None
    if tests:
        task += TESTS_NOTE
    ws = home / "sessions" / (f"{work_item}-{role_name}-" + (f"{repo.full_name.split('/')[1]}-" if context else "") + str(int(time.time())))
    base, n = ws, 1
    while True:   # aynı saniyede başlayan iki session aynı klasörü paylaşmaz
        try:
            ws.mkdir(parents=True)
            break
        except FileExistsError:
            n += 1
            ws = base.with_name(f"{base.name}-{n}")
    branch_ref = f"origin/{branch}" if branch and repo.has_branch(branch) else None
    protocol = (policy.root / "roles" / "_protocol.md").read_text(encoding="utf-8")
    prompt_md = (policy.root / "roles" / role_name / "prompt.md").read_text(encoding="utf-8")
    full = f"{prompt_md}\n\n{protocol}\n\n# Bu session'ın görevi\n\n{task}\n"
    before = build_workspace(ws, repo, role, table, main_ref=main_ref, branch_ref=branch_ref, inputs={**inputs, "task.md": full}, context=context, branch=branch)
    if tests:
        container.write_tests(ws, tests)
    out = run_agent(ws, full, role, policy, home)
    res = SessionResult(role_name, ok=not out.get("is_error", False), workspace=ws, cost_usd=float(out.get("total_cost_usd") or 0),
                        turns=int(out.get("num_turns") or 0), seconds=round(out.get("seconds", 0), 1))
    if not res.ok:
        res.infra = bool(out.get("infra"))
        res.error = str(out.get("result") or out.get("subtype") or "session başarısız")[:500]
        return res
    if any(leaked(f.read_text(encoding="utf-8", errors="replace")) for f in (ws / "outbox").rglob("*") if f.is_file()):
        res.ok, res.error = False, "session çıktısında agent'ın kimlik bilgisi var; çıktı kullanılmadı"
        return res
    # outbox
    req_file = ws / "outbox" / "request.json"
    try:
        res.request = json.loads(req_file.read_text(encoding="utf-8")) if req_file.is_file() else {}
    except Exception as e:
        res.ok, res.error = False, f"outbox/request.json okunamadı: {e}"
        return res
    rtype = res.request.get("type")
    refused = sum(d.get("tool_name") in ("Write", "Edit") for d in out.get("permission_denials") or [])
    if not req_file.is_file() and refused:   # agent'ın değil, izin düzeninin hatası olabilir; sebep park yorumunda görünsün
        res.ok, res.error = False, f"outbox/request.json yazılmadı; agent'ın {refused} yazma isteği izin kuralınca reddedildi"
        return res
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
        elif p in after and leaked((ws / "repo" / p).read_text(encoding="utf-8", errors="replace")):
            res.violations.append(f"{p} (kimlik bilgisi içeriyor)")
    return res


def push(result: SessionResult, repo: Repo, *, branch: str, base_ref: str, work_item: str, summary: str, policy: Policy,
         token: str | None = None, refresh: bool = False) -> str | None:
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
    return repo.commit_and_push(branch, base_ref, apply, msg, author, token=token, refresh=refresh)
