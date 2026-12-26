"""Docker session runner'ı: agent'ı egress'i sınırlı bir container'da çalıştırır (F4'ün yerel karşılığı).

Agent container'ı yalnızca `factory-agents` iç ağındadır; internete çıkışı yoktur. Aynı ağdaki `factory-egress` proxy'si
yalnızca `limits.session.container.egress_hosts` listesindeki host'lara izin verir. Operator makinesinden yalnızca
workspace ve session kaydının klasörü bağlanır. Test dependency'leri session'dan önce ayrı, token'sız bir container'da
volume'e kurulur ve session'a salt okunur verilir.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from checks.common.policy import Policy

NET, EGRESS, LABEL = "factory-agents", "factory-egress", "factory.session"
MANIFESTS = ("package.json", "package-lock.json", "pyproject.toml")
_lock = threading.Lock()   # imaj, proxy ve dependency hazırlığı aynı anda iki kez yapılmaz


class RunnerError(Exception):
    pass


def docker(*args: str, timeout: int = 120, check: bool = True, **kw) -> subprocess.CompletedProcess:
    exe = shutil.which("docker")
    if not exe:
        raise RunnerError("docker bulunamadı")
    try:
        p = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        raise RunnerError(f"docker {args[0]} {timeout} saniyede bitmedi")
    if check and p.returncode:
        raise RunnerError(f"docker {args[0]}: {(p.stderr or p.stdout).strip()[-400:]}")
    return p


def available() -> bool:
    try:
        return docker("info", "--format", "{{.ServerVersion}}", timeout=20, check=False).returncode == 0
    except RunnerError:
        return False


def image(policy: Policy) -> str:
    """İmajın adı; yoksa kurulur. Ad, `agent/` klasörünün içeriğinden ve Claude Code sürümünden türer."""
    src, version = policy.root / "agent", str(policy.versions["claude_code"])
    h = hashlib.sha256(version.encode())
    files = {f.name: f.read_bytes().replace(b"\r\n", b"\n") for f in sorted(src.iterdir()) if f.is_file()}
    for name, data in files.items():
        h.update(name.encode() + data)
    tag = f"factory-agent:{version}-{h.hexdigest()[:10]}"
    if docker("image", "inspect", tag, check=False).returncode:
        with tempfile.TemporaryDirectory(prefix="factory-image-") as tmp:   # Windows checkout'unun satır sonları imaja girmez
            for name, data in files.items():
                (Path(tmp) / name).write_bytes(data)
            docker("build", "-q", "--build-arg", f"CLAUDE_CODE={version}", "-t", tag, tmp, timeout=1500)
    return tag


def ensure_egress(tag: str, hosts: list[str]) -> None:
    want = f"{tag}|{','.join(sorted(hosts))}"
    p = docker("inspect", "-f", '{{.State.Running}} {{index .Config.Labels "factory.egress"}}', EGRESS, check=False)
    if p.returncode == 0 and p.stdout.strip() == f"true {want}":
        return
    if docker("network", "inspect", NET, check=False).returncode:
        docker("network", "create", "--internal", NET)
    docker("rm", "-f", EGRESS, check=False)
    docker("run", "-d", "--name", EGRESS, "--restart", "unless-stopped", "--label", f"factory.egress={want}", "-e", "ALLOWED_HOSTS=" + ",".join(hosts),
           "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "256m", tag, "python", "/usr/local/lib/factory/egress.py")
    docker("network", "connect", NET, EGRESS)


def prepare_deps(tag: str, repo_dir: Path) -> str | None:
    """Reponun test dependency'lerini taşıyan volume; manifest'ler değişmedikçe yeniden kullanılır."""
    found = {n: (repo_dir / n).read_bytes() for n in MANIFESTS if (repo_dir / n).is_file()}
    if not found:
        return None
    h = hashlib.sha256(tag.encode())
    for n, b in found.items():
        h.update(n.encode() + b)
    vol = f"factory-deps-{h.hexdigest()[:16]}"
    if docker("run", "--rm", "--network", "none", "-v", f"{vol}:/deps", tag, "test", "-f", "/deps/ok", check=False).returncode == 0:
        return vol
    docker("volume", "rm", "-f", vol, check=False)   # yarım kalmış kurulum
    with tempfile.TemporaryDirectory(prefix="factory-manifests-") as tmp:
        for n, b in found.items():
            (Path(tmp) / n).write_bytes(b)
        docker("run", "--rm", "--label", "factory.deps=1", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "-v", f"{tmp}:/manifests:ro", "-v", f"{vol}:/deps", tag, "factory-deps", timeout=900)
    return vol


def auth_env() -> dict[str, str]:
    """Agent'ın kimliği: API key varsa o, yoksa abonelik token'ı (`claude setup-token`)."""
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        if os.environ.get(k):
            return {k: os.environ[k]}
    return {}


def cleanup() -> int:
    """Önceki süreçten kalan session container'larını durdurur (orchestrator başlarken)."""
    ids = docker("ps", "-aq", "--filter", f"label={LABEL}", check=False).stdout.split()
    if ids:
        docker("rm", "-f", *ids, check=False)
    return len(ids)


def run(ws: Path, prompt: str, args: list[str], policy: Policy, *, tests: bool) -> tuple[subprocess.CompletedProcess | None, float]:
    """`claude <args>` komutunu container'da çalıştırır. (süreç, saniye) döner; süre aşımında süreç None'dır."""
    lim = policy.limits["session"]
    cfg, auth = lim["container"], auth_env()
    if not auth:
        raise RunnerError("agent kimliği yok: secrets.env'e CLAUDE_CODE_OAUTH_TOKEN (claude setup-token) ya da ANTHROPIC_API_KEY yazın")
    with _lock:
        tag = image(policy)
        ensure_egress(tag, cfg["egress_hosts"])
        vol = prepare_deps(tag, ws / "repo") if tests else None
    state = ws.with_name(ws.name + ".state")   # session transcript'i workspace'in dışında kalır
    state.mkdir(exist_ok=True)
    name = "factory-" + hashlib.sha256(str(ws).encode()).hexdigest()[:12]
    env = {"HTTPS_PROXY": f"http://{EGRESS}:8080", "HTTP_PROXY": f"http://{EGRESS}:8080", "NO_PROXY": "localhost,127.0.0.1", "CLAUDE_CONFIG_DIR": "/state",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "BASH_DEFAULT_TIMEOUT_MS": "600000", "BASH_MAX_TIMEOUT_MS": "600000"}
    cmd = ["run", "--rm", "-i", "--init", "--name", name, "--label", f"{LABEL}={ws.name}", "--network", NET, "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges", "--memory", str(cfg["memory"]), "--cpus", str(cfg["cpus"]), "--pids-limit", "1024",
           "-v", f"{ws}:/ws", "-v", f"{state}:/state", *(["-v", f"{vol}:/deps:ro"] if vol else [])]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    for k in auth:
        cmd += ["-e", k]   # değer komut satırına yazılmaz, docker istemcisinin ortamından gelir
    t0 = time.time()
    try:
        p = subprocess.run([shutil.which("docker"), *cmd, tag, "claude", *args], input=prompt, env={**os.environ, **auth}, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=lim["timeout_minutes"] * 60)
    except subprocess.TimeoutExpired:
        docker("rm", "-f", name, check=False)
        return None, time.time() - t0
    return p, time.time() - t0


def write_tests(ws: Path, cfg: dict) -> None:
    (ws / "input" / "tests.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
