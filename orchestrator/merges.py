"""Main alındıktan sonra modele gerek bırakmayan düzeltmeler (orchestrator kuralı 73).

Koşu 5'te yan yana koşan üç iş her merge'den sonra bir coder session'ı açtı (altı session, 43 dakika). Hiçbirinde karar gerekmiyordu:
iki iş aynı listeye birer şey eklemiş ve aynı migration numarasını almıştı. Burada yalnızca bu iki durum çözülür, kalanı agent'a gider;
sonucu CI ve inceleme her zamanki gibi sınar. Projenin hiçbir kodu çalıştırılmaz: bu host'ta token'lar vardır.
"""
from __future__ import annotations

import difflib
import re
import subprocess
import tempfile
from pathlib import Path

import yaml

from checks.common.paths import matches

HUNK = re.compile(r"^<{7} [^\n]*\n(.*?)^\|{7}[^\n]*\n(.*?)^={7}\r?\n(.*?)^>{7} [^\n]*\n", re.M | re.S)
REVISION = re.compile(r"""^(revision(?:\s*:[^=\n]+)?\s*=\s*)(["'])([^"'\n]+)\2""", re.M)
DOWN = re.compile(r"""^(down_revision(?:\s*:[^=\n]+)?\s*=\s*)(["'])([^"'\n]+)\2""", re.M)


def insertions(base: list[str], side: list[str]) -> dict[int, list[str]] | None:
    """side, base'e yalnızca ekleme yapıyorsa {yer: eklenen parçalar}; bir şeyi silmiş ya da değiştirmişse None."""
    out = {}
    for tag, i1, _, j1, j2 in difflib.SequenceMatcher(None, base, side, autojunk=False).get_opcodes():
        if tag == "insert":
            out[i1] = side[j1:j2]
        elif tag != "equal":
            return None
    return out


def combine(base: str, main: str, ours: str) -> str | None:
    """İki taraf da yalnızca ekleme yaptıysa ikisini birden taşıyan metin; aynı yerde önce main'inki gelir. Önce satır satır, olmazsa kelime kelime bakılır.
    Kelime düzeyinde aynı yere yapılan iki ekleme yalnızca import listesinde birleşir: bir çağrının argümanlarında sıra anlam taşır."""
    for split in (lambda t: t.splitlines(keepends=True), lambda t: re.findall(r"\w+|\s|[^\w\s]", t)):
        parts = [split(t) for t in (base, main, ours)]
        a, b = insertions(parts[0], parts[1]), insertions(parts[0], parts[2])
        if a is None or b is None:
            continue
        whole = all(t.endswith("\n") for x in (*a.values(), *b.values()) for t in x[-1:])
        if any(a[i] != b[i] for i in set(a) & set(b)) and not whole and not re.match(r"(from|import)\b", base):
            return None
        out = []
        for i in range(len(parts[0]) + 1):
            x, y = a.get(i, []), b.get(i, [])
            out += x + (y if y != x else []) + parts[0][i:i + 1]
        return "".join(out)
    return None


def blob(repo: Path, rev: str, path: str) -> str | None:
    p = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=repo, capture_output=True)
    try:
        return p.stdout.decode("utf-8") if p.returncode == 0 else None
    except UnicodeDecodeError:
        return None


def additions(repo: Path, base: str, main: str, ours: str, path: str) -> str | None:
    """Conflict'li dosyanın çözülmüş hâli; tek bir hunk bile ekleme dışında bir şey taşıyorsa None."""
    texts = [blob(repo, r, path) for r in (ours, base, main)]
    if None in texts:   # dosyayı iki iş de yaratmış ya da biri silmiş
        return None
    with tempfile.TemporaryDirectory() as d:
        for name, text in zip(("ours", "base", "main"), texts):
            (Path(d) / name).write_bytes(text.encode("utf-8"))
        p = subprocess.run(["git", "merge-file", "-p", "--diff3", "ours", "base", "main"], cwd=d, capture_output=True)
    if p.returncode < 0 or p.returncode > 127:
        return None
    failed = []

    def solve(m: re.Match) -> str:
        got = combine(m[2], m[3], m[1])
        failed.append(got is None)
        return got or ""
    text = HUNK.sub(solve, p.stdout.decode("utf-8"))
    return None if any(failed) or re.search(r"^(<{7}|>{7}) ", text, re.M) else text


def parses(path: str, text: str) -> bool:
    """Birleşen metnin sözdizimi sağlam mı. Yalnızca burada denetlenebilen türler birleştirilir: Conduit'in geçmiş merge'lerinde aynı yöntem bir TSX
    öğesine ikinci `style` yazdı, bir CSS yorumunu da bozdu; ikincisini hiçbir test yakalamazdı."""
    try:
        if path.endswith(".py"):
            compile(text, path, "exec", dont_inherit=True)
        elif path.endswith((".yaml", ".yml")):
            yaml.safe_load(text)
        else:
            return False
    except (SyntaxError, ValueError, yaml.YAMLError):
        return False
    return True


def renumber(main: dict[str, str], ours: dict[str, str]) -> dict[str, str | None] | None:
    """İşin migration'larını main'in son migration'ının arkasına dizer: {yol: yeni içerik ya da silindiyse None}. main, ours: {yol: içerik}.
    Zincir zaten doğruysa boş döner; tek uçlu düz bir zincir değilse None döner ve iş agent'a kalır."""
    def read(files: dict[str, str]) -> dict[str, tuple[str, str]] | None:   # {revision: (down_revision, yol)}
        out = {}
        for path, text in files.items():
            rev, down = REVISION.findall(text), DOWN.findall(text)
            if len(rev) != 1 or len(down) > 1 or rev[0][2] in out or (not down and not re.search(r"^down_revision\b[^=\n]*=\s*None\b", text, re.M)):
                return None
            out[rev[0][2]] = (down[0][2] if down else "", path)
        return out
    theirs, mine = read(main), read(ours)
    if not theirs or not mine:
        return None if ours else {}
    heads = set(theirs) - {d for d, _ in theirs.values()}
    chain, after = [], {d: r for r, (d, _) in mine.items()}
    first = [r for r, (d, _) in mine.items() if d not in mine or d == r]
    if len(heads) != 1 or len(first) != 1 or len(after) != len(mine):
        return None
    at = first[0]
    while at and at not in chain:
        chain.append(at)
        at = after.get(at)
    head = heads.pop()
    if len(chain) != len(mine):
        return None
    if mine[first[0]][0] == head and not set(mine) & set(theirs):
        return {}
    numbers = [int(r) for r in theirs if r.isdigit()]
    out: dict[str, str | None] = {}
    names, down = set(main), head
    for rev in chain:
        old_down, path = mine[rev]
        new = rev
        if rev.isdigit() and numbers:
            numbers.append(max(numbers) + 1)
            new = str(numbers[-1]).zfill(len(rev))
        elif rev in theirs:
            return None
        text = REVISION.sub(lambda m: f"{m[1]}{m[2]}{new}{m[2]}", ours[path])
        text = DOWN.sub(lambda m: f"{m[1]}{m[2]}{down}{m[2]}", text)
        text = re.sub(rf"^(Revision ID:\s*){re.escape(rev)}\b", rf"\g<1>{new}", text, flags=re.M)
        text = re.sub(rf"^(Revises:\s*){re.escape(old_down)}\b", rf"\g<1>{down}", text, flags=re.M)
        folder, _, name = path.rpartition("/")
        target = f"{folder}/{new}{name[len(rev):]}" if name.startswith(rev) else path
        if target in names:
            return None
        if target != path:
            out.setdefault(path, None)
        out[target] = text
        names.add(target)
        down = new
    return out


def plan(repo: Path, previous: str, merged: str, conflicts: list[str], globs: list[str], additive: list[str]) -> tuple[dict[str, str | None], list[str], list[str]]:
    """`merged`: işin `previous` commit'ine main'in alındığı merge commit'i -> (yazılacak dosyalar, çözülen conflict'ler, yeni migration yolları)."""
    def git(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=repo, capture_output=True, check=True).stdout.decode("utf-8", "replace")
    main = git("rev-parse", f"{merged}^2").strip()
    base = git("merge-base", previous, main).strip()
    edits: dict[str, str | None] = {}
    for f in conflicts:
        if any(matches(g, f) for g in additive) and (text := additions(repo, base, main, previous, f)) is not None and parses(f, text):
            edits[f] = text
    solved = list(edits)
    if not globs:
        return edits, solved, []
    names = lambda *a: [f for f in git(*a).split("\0") if f and any(matches(g, f) for g in globs)]  # noqa: E731
    own = names("diff", "--name-only", "--diff-filter=A", "--no-renames", "-z", base, previous)
    if not own or set(own) & set(conflicts):
        return edits, solved, []
    ours = {f: blob(repo, previous, f) for f in own}
    theirs = {f: blob(repo, main, f) for f in names("ls-tree", "-r", "--name-only", "-z", main)}
    if None in ours.values() or None in theirs.values():
        return edits, solved, []
    moved = renumber(theirs, ours) or {}
    old = {REVISION.search(t)[3] for t in ours.values()} if moved else set()
    others = [f for f in git("diff", "--name-only", "--diff-filter=AM", "-z", base, previous).split("\0") if f and f not in own]
    if any(re.search(rf"""["'](?:{'|'.join(map(re.escape, old))})["']""", blob(repo, previous, f) or "") for f in others if old):
        return edits, solved, []   # işin testi ya da kodu eski numarayı adıyla anıyor: neyin değişeceğine agent bakar
    return edits | moved, solved, [f for f, t in moved.items() if t is not None]
