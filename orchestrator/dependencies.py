"""Coder'ın dependency değişikliği: kesin sürüm kontrolü ve npm lockfile'ının üretilmesi.

Coder komut çalıştıramaz; `package.json` değişince `package-lock.json`'ı orchestrator üretir. npm yalnızca iki dosyanın
bulunduğu geçici bir klasörde, script'ler kapalı, kullanıcı ayarı olmadan ve resmi registry ile koşar. Lockfile her zaman
branch'teki hâlinden türetilir; coder'ın elle yazdığı lockfile kullanılmaz.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

NPM_KEYS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
NPM_EXACT = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$")
PY_EXACT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*==\s*([0-9][0-9A-Za-z.!+-]*)\s*(;.*)?$")
PY_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


def listed(name: str, text: str) -> dict[str, str]:
    """Manifest'teki dependency'ler: ad → sürüm (package.json) ya da tam satır (pyproject.toml)."""
    if name.endswith("package.json"):
        d = json.loads(text)
        return {k: str(v) for key in NPM_KEYS for k, v in (d.get(key) or {}).items()}
    d = tomllib.loads(text)
    project = d.get("project", {})
    lines = list(project.get("dependencies", []))
    for group in [*project.get("optional-dependencies", {}).values(), *d.get("dependency-groups", {}).values()]:
        lines += [x for x in group if isinstance(x, str)]
    return {(m.group(0).lower() if (m := PY_NAME.match(x.strip())) else x): x.strip() for x in lines}


def on_pypi(name: str, version: str) -> bool:
    """Yalnızca kesin 404 'yok' demektir; ağ hatasında karar CI'ya kalır."""
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=20):
            return True
    except urllib.error.HTTPError as e:
        return e.code != 404
    except OSError:
        return True


def npm_lock(package_json: str, lock: str, env: dict[str, str]) -> tuple[str | None, str]:
    """(yeni lockfile, hata). Bir kez yeniden denenir."""
    npm = shutil.which("npm")
    if not npm:
        return None, "npm bulunamadı"
    err = ""
    for _ in range(2):
        with tempfile.TemporaryDirectory(prefix="factory-lock-") as tmp:
            d = Path(tmp)
            (d / "package.json").write_text(package_json, encoding="utf-8", newline="\n")
            (d / "package-lock.json").write_text(lock, encoding="utf-8", newline="\n")
            (d / "npmrc").touch()
            e = {k: v for k, v in env.items() if k != "ANTHROPIC_API_KEY" and not k.lower().startswith("npm_config_")} | {"npm_config_userconfig": str(d / "npmrc")}
            try:
                p = subprocess.run([npm, "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund",
                                    "--registry=https://registry.npmjs.org/"], cwd=d, env=e, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=180)
            except subprocess.TimeoutExpired:
                err = "npm 180 saniyede bitmedi"
                continue
            if p.returncode == 0:
                return (d / "package-lock.json").read_text(encoding="utf-8"), ""
            err = "\n".join(x for x in p.stderr.splitlines() if "npm error" in x and "log" not in x)[:800] or p.stderr[-400:]
    return None, err


def process(ws_repo: Path, changed: list[str], base_text, plan: str, env: dict[str, str]) -> tuple[list[dict], list[str], list[str]]:
    """Workspace'teki manifest değişikliklerini işler ve lockfile'ı yerine yazar.

    base_text(yol): dosyanın branch'teki metni ya da None. plan: onaylı change'in metni.
    Döner: (eklenen ya da sürümü değişen paketler, coder'a sorunlar, `changed` listesine katılacak yollar)."""
    packages, problems, extra = [], [], []
    names = {n for n in changed if n.rsplit("/", 1)[-1] in ("package.json", "pyproject.toml")}
    names |= {n.removesuffix("package-lock.json") + "package.json" for n in changed if n.rsplit("/", 1)[-1] == "package-lock.json"}
    for name in sorted(names):
        old, f = base_text(name), ws_repo / name
        if old is None or not f.is_file():
            continue   # manifest eklemek ya da silmek insan yoludur (manifest-scope)
        text = f.read_text(encoding="utf-8")
        try:
            before, after = listed(name, old), listed(name, text)
        except Exception as e:
            problems.append(f"`{name}` ayrıştırılamadı: {e}")
            continue
        bad = False
        for pkg, ver in after.items():
            if before.get(pkg) == ver:
                continue
            npm = name.endswith("package.json")
            m = None if npm else PY_EXACT.match(ver)
            if not (NPM_EXACT.match(ver) if npm else m):
                problems.append(f"`{name}`: `{pkg}` için kesin sürüm yaz ({'`1.2.3`' if npm else '`paket==1.2.3`'}); aralık, URL ve git adresi kullanılmaz. Yazılan: `{ver}`")
                bad = True
            elif m and not on_pypi(m.group(1), m.group(3)):
                problems.append(f"`{name}`: `{pkg}` paketinin `{m.group(3)}` sürümü PyPI'da yok.")
            planned = re.search(rf"(?<![\w@/.-]){re.escape(pkg)}(?![\w/-])", plan, re.I) is not None
            packages.append({"file": name, "package": pkg, "version": m.group(3) if m else ver, "new": pkg not in before, "planned": planned})
        lock_name = name.removesuffix("package.json") + "package-lock.json"
        old_lock = base_text(lock_name) if name.endswith("package.json") else None
        if old_lock is None:
            continue
        new, err = (old_lock, "") if bad or before == after else npm_lock(text, old_lock, env)
        if new is None:
            problems.append(f"`{lock_name}` üretilemedi; `{name}`'daki paket adlarını ve sürümleri düzelt:\n\n```\n{err}\n```")
            new = old_lock
        (ws_repo / lock_name).write_text(new, encoding="utf-8", newline="\n")
        extra.append(lock_name)
    return packages, problems, extra
