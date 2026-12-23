"""archive-bytes: archive PR'ının içeriği, pin'li OpenSpec CLI'ın main'de ürettiği sonuçla karşılaştırılır (F1, spec-integrity).

CLI yalnızca main'in `openspec/` klasörünün bir kopyasında çalışır; PR'ın içeriği çalıştırılmaz, yalnızca okunur.
Arşiv klasörünün tarih öneki karşılaştırmaya girmez (archive job ile kontrol farklı günde çalışabilir).
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path


def openspec_tree(root: Path) -> dict[str, bytes]:
    base = root / "openspec"
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in base.rglob("*") if p.is_file()} if base.is_dir() else {}


def cli(version: str) -> list[str]:
    """PATH'teki openspec pin'li sürümdeyse o, değilse npx ile pin'li sürüm."""
    exe = shutil.which("openspec")
    if exe:
        try:
            out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60).stdout
            if version in out:
                return [exe]
        except Exception:
            pass
    npx = shutil.which("npx")
    if not npx:
        raise RuntimeError("openspec CLI ve npx bulunamadı")
    return [npx, "-y", f"@fission-ai/openspec@{version}"]


def replay(base_dir: Path, change_id: str, version: str) -> dict[str, bytes]:
    """main'in kopyasında `openspec archive` çalıştırır; sonuçtaki `openspec/` ağacını döndürür."""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "w"
        shutil.copytree(base_dir / "openspec", work / "openspec")
        p = subprocess.run(cli(version) + ["archive", change_id, "-y"], cwd=work, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300)
        if p.returncode != 0 or (work / "openspec" / "changes" / change_id).exists():
            raise RuntimeError(f"openspec archive başarısız: {(p.stdout + p.stderr)[-300:]}")
        return openspec_tree(work)


def compare(expected: dict[str, bytes], actual: dict[str, bytes], change_id: str) -> list[str]:
    """Farklı olan yollar (tarih öneki normalize edilir)."""
    pat = re.compile(rf"^(openspec/changes/archive/)\d{{4}}-\d{{2}}-\d{{2}}-({re.escape(change_id)}/)")
    norm = lambda t: {pat.sub(r"\1<tarih>-\2", k): v for k, v in t.items()}  # noqa: E731
    e, a = norm(expected), norm(actual)
    return sorted(k for k in set(e) | set(a) if e.get(k) != a.get(k))
