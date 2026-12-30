"""Docker session runner'ı: agent'ı egress'i sınırlı bir container'da çalıştırır (F4'ün yerel karşılığı).

Agent container'ı yalnızca `factory-agents` iç ağındadır; internete çıkışı yoktur. Aynı ağdaki `factory-egress` proxy'si
yalnızca `limits.session.container.egress_hosts` listesindeki host'lara izin verir. Operator makinesinden hiçbir klasör
bağlanmaz: workspace container'a kopyalanır, session bitince repo/, outbox/ ve session kaydı geri alınır. (Docker Desktop'ın
klasör paylaşımı işler yan yana koşarken koptu, 2026-12-26.) Test dependency'leri session'dan önce ayrı, token'sız bir container'da
volume'e kurulur ve session'a salt okunur verilir.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

from checks.common.policy import Policy

NET, EGRESS, LABEL = "factory-agents", "factory-egress", "factory.session"
MANIFESTS = ("package.json", "package-lock.json", "pyproject.toml")
_lock = threading.Lock()   # imaj, proxy ve dependency hazırlığı aynı anda iki kez yapılmaz


class RunnerError(Exception):
    pass


class InfraError(RunnerError):
    """Docker container'ı hazırlayamadı ya da çıktısını veremedi: agent'ın hatası değildir, iş başarısız sayılmaz."""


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


def start(command: list[str], wait: float) -> bool:
    """Docker'ı başlatır ve motor cevap verene kadar en çok `wait` saniye bekler."""
    until = time.time() + wait
    try:
        subprocess.run([shutil.which(command[0]) or command[0], *command[1:]], timeout=wait, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass
    while not (up := available()) and time.time() < until:
        time.sleep(3)
    return up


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
        name = f"{vol}-hazirlik"
        docker("rm", "-f", name, check=False)
        try:
            docker("create", "--name", name, "--label", "factory.deps=1", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "-v", f"{vol}:/deps", tag, "factory-deps")
            docker("cp", tmp, f"{name}:/manifests")
            docker("start", "-a", name, timeout=900)
        finally:
            docker("rm", "-f", name, check=False)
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


def copy_in(name: str, src: Path, dest: str) -> None:
    """`src` klasörünün içeriğini container'daki `dest`'e, agent kullanıcısının dosyaları olarak kopyalar."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for f in sorted(src.rglob("*")):
            info = tarfile.TarInfo(f.relative_to(src).as_posix())
            info.uid = info.gid = 1000
            if f.is_dir():
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            else:
                data = f.read_bytes()
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
    p = subprocess.run([shutil.which("docker"), "cp", "-", f"{name}:{dest}"], input=buf.getvalue(), capture_output=True, timeout=300)
    if p.returncode:
        raise InfraError(f"docker cp: {p.stderr.decode('utf-8', 'replace').strip()[-300:]}")


def unpack(data: bytes, dest: Path) -> None:
    """Container'dan gelen tar güvenilmez: yalnızca klasörler ve düz dosyalar, `dest`'in içine yazılır; link'ler atlanır."""
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for m in tar:
            parts = PurePosixPath(m.name).parts
            if not (m.isreg() or m.isdir()) or m.name.startswith("/") or any(p in ("..", "") or "\\" in p or ":" in p for p in parts):
                continue
            target = dest.joinpath(*parts)
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(m).read())


def copy_out(name: str, src: str, dest: Path) -> None:
    """Container'daki `src` klasörünü `dest/<adı>` olarak geri alır; agent'ın sildiği dosya hostta da kalmaz."""
    p = subprocess.run([shutil.which("docker"), "cp", f"{name}:{src}", "-"], capture_output=True, timeout=300)
    if p.returncode:
        raise InfraError(f"docker cp: {p.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    shutil.rmtree(dest / PurePosixPath(src).name, ignore_errors=True)
    unpack(p.stdout, dest)


def keep_state(name: str, state: Path) -> None:
    """Session'ın transcript'i: yalnızca inceleme kaydıdır, alınamaması session'ı düşürmez."""
    try:
        copy_out(name, "/state", state)
    except (InfraError, OSError, subprocess.TimeoutExpired, tarfile.TarError):
        pass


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
    cmd = ["create", "-i", "--init", "--name", name, "--label", f"{LABEL}={ws.name}", "--network", NET, "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges", "--memory", str(cfg["memory"]), "--cpus", str(cfg["cpus"]), "--pids-limit", "1024",
           *(["-v", f"{vol}:/deps:ro"] if vol else [])]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    for k in auth:
        cmd += ["-e", k]   # değer komut satırına yazılmaz, docker istemcisinin ortamından gelir
    exe, text = shutil.which("docker"), dict(capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        try:
            p = subprocess.run([exe, *cmd, tag, "claude", *args], env={**os.environ, **auth}, timeout=120, **text)
            if p.returncode:
                raise InfraError(f"docker create: {p.stderr.strip()[-400:]}")
            copy_in(name, ws, "/ws")
        except subprocess.TimeoutExpired as e:
            raise InfraError(f"container hazırlanamadı: {e.timeout} saniyede bitmedi")
        t0 = time.time()
        try:
            p = subprocess.run([exe, "start", "-ai", name], input=prompt, timeout=lim["timeout_minutes"] * 60, **text)
        except subprocess.TimeoutExpired:
            seconds = time.time() - t0
            keep_state(name, state)   # süre neye harcandı: teşhis bu kayda bakar
            return None, seconds
        seconds = time.time() - t0
        if p.returncode and not p.stdout.strip() and "Error response from daemon" in p.stderr:
            raise InfraError(f"docker start: {p.stderr.strip()[-400:]}")
        try:
            copy_out(name, "/ws/repo", ws)
            copy_out(name, "/ws/outbox", ws)
        except subprocess.TimeoutExpired as e:
            raise InfraError(f"container'ın çıktısı {e.timeout} saniyede alınamadı")
        keep_state(name, state)
        return p, seconds
    finally:
        docker("rm", "-f", name, check=False)


def write_tests(ws: Path, cfg: dict) -> None:
    (ws / "input" / "tests.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
