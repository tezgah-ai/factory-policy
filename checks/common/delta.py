"""Bir change'in `openspec/specs/`'e etkisi: eklenen, metni değişen, kaldırılan ve değişmeden taşınan senaryolar (F1, Faz 2).

Hesap metin üzerindedir ve OpenSpec archive'ının sırasını izler: RENAMED, REMOVED, MODIFIED, ADDED. `intent-lint` sonucu pin'li
CLI'ın ürettiğiyle ayrıca karşılaştırır; öteki kontroller ve orchestrator yalnızca bu modülü kullanır.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .spec import Change, Scenario

OPS = ("ADDED", "MODIFIED", "REMOVED", "RENAMED")
RENAME = re.compile(r"^\s*-\s*(FROM|TO):\s*`?(?:###\s*Requirement:\s*)?(.+?)`?\s*$")


@dataclass
class Requirement:
    name: str
    statement: str = ""                                   # başlık ile ilk senaryo arasındaki metin
    scenarios: list[Scenario] = field(default_factory=list)

    @property
    def key(self) -> tuple:
        return (norm(self.statement), tuple(sorted(scenario_key(s) for s in self.scenarios)))


def norm(text: str) -> str:
    return "\n".join(" ".join(ln.split()) for ln in text.splitlines() if ln.strip())


def scenario_key(s: Scenario) -> tuple[str, str, str]:
    return s.id, " ".join(s.title.split()), norm(s.text)


def parse(text: str) -> dict[str, dict[str, Requirement]]:
    """`## ` bölümü -> gereksinim adı -> gereksinim."""
    out: dict[str, dict[str, Requirement]] = {}
    section, req, cur = None, None, None
    for ln in text.splitlines():
        if ln.startswith("## "):
            section, req, cur = out.setdefault(ln[3:].strip(), {}), None, None
        elif ln.startswith("### Requirement:") and section is not None:
            name = ln.split(":", 1)[1].strip()
            req, cur = section.setdefault(name, Requirement(name)), None
        elif ln.startswith("#### Scenario:") and req is not None:
            sid, _, title = ln.split(":", 1)[1].strip().partition(" ")
            cur = Scenario(sid, title.strip(), req.name, [])
            req.scenarios.append(cur)
        elif cur is not None:
            cur.lines.append(ln)
        elif req is not None:
            req.statement += ln + "\n"
    return out


def renames(text: str) -> list[tuple[str, str]]:
    out, inside, old = [], False, None
    for ln in text.splitlines():
        if ln.startswith("## "):
            inside = ln[3:].strip() == "RENAMED Requirements"
        elif inside and (m := RENAME.match(ln)):
            if m.group(1) == "FROM":
                old = m.group(2).strip()
            elif old:
                out.append((old, m.group(2).strip()))
                old = None
    return out


def independent(a: str, b: str) -> bool:
    """İki change'in aynı capability'deki delta'ları birbirini beklemeden yürüyebilir mi? Yalnızca ikisi de mevcut capability'ye yeni
    gereksinim ekliyorsa ve ne ad ne senaryo ID'si kesişiyorsa. Mevcut bir cümleye dokunan ya da capability'yi açan delta sıraya girer."""
    names, ids = [], []
    for text in (a, b):
        d = parse(text)
        reqs = d.get("ADDED Requirements", {})
        if set(d) != {"ADDED Requirements"} or not reqs:
            return False
        names.append({norm(n) for n in reqs})
        ids.append({s.id for r in reqs.values() for s in r.scenarios})
    return not (names[0] & names[1] or ids[0] & ids[1])


@dataclass
class Effect:
    added: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    carried: list[str] = field(default_factory=list)      # delta'da yazıyor ama metni aynı: iş bu davranışı değiştirmez
    duplicates: list[str] = field(default_factory=list)   # change uygulandıktan sonra birden çok gereksinimde geçen ID
    statements: list[tuple[str, str, str]] = field(default_factory=list)   # (ad, eski cümle, yeni cümle); senaryo farkı görmez
    errors: list[tuple[str, str]] = field(default_factory=list)            # (capability, açıklama): archive bunu uygulayamaz
    touched: dict[str, set[str]] = field(default_factory=dict)             # capability -> değişen/kaldırılan mevcut gereksinimler
    old: dict[str, Scenario] = field(default_factory=dict)
    new: dict[str, Scenario] = field(default_factory=dict)

    @property
    def own(self) -> list[str]:
        """İşin testini yazması gereken senaryolar."""
        return sorted(self.added + self.modified)

    @property
    def changes_behavior(self) -> bool:
        return bool(self.modified or self.removed or self.statements)

    def listed(self) -> list[dict]:
        """`intent.yaml`'daki `behavior_changes` listesinin olması gereken hâli."""
        return [{"scenario": i, "kind": "modified"} for i in self.modified] + [{"scenario": i, "kind": "removed"} for i in self.removed]


def main_requirements(root: Path, cap: str) -> dict[str, Requirement]:
    f = Path(root) / "openspec" / "specs" / cap / "spec.md"
    return parse(f.read_text(encoding="utf-8")).get("Requirements", {}) if f.is_file() else {}


def apply(main: dict[str, Requirement], text: str) -> tuple[dict[str, Requirement], list[str], set[str]]:
    """(change'den sonraki gereksinimler, hatalar, dokunulan mevcut gereksinimler)"""
    d, after, errors, touched = parse(text), dict(main), [], set()
    ops = {op: d.get(f"{op} Requirements", {}) for op in OPS}
    moved = {}
    for old, new in renames(text):
        if old not in after:
            errors.append(f"RENAMED: `{old}` gereksinimi yok")
        elif new in after:
            errors.append(f"RENAMED: `{new}` adında gereksinim zaten var")
        else:
            after = {(new if k == old else k): v for k, v in after.items()}
            moved[new] = old
            touched.add(old)
    for name in ops["REMOVED"]:
        if after.pop(name, None) is None:
            errors.append(f"REMOVED: `{name}` gereksinimi yok")
        touched.add(name)
    for name, req in ops["MODIFIED"].items():
        if name not in after:
            errors.append(f"MODIFIED: `{name}` gereksinimi yok (ad mevcut spec'tekiyle aynı olmalı)")
            continue
        lost = sorted({s.id for s in after[name].scenarios} - {s.id for s in req.scenarios})
        if lost:
            errors.append(f"MODIFIED: `{name}` bloğu mevcut senaryoları atlıyor: {', '.join(lost)}. Blok gereksinimin tamamını taşır; senaryo kaldırmak için "
                          "gereksinimi REMOVED yaz, kalan senaryoları aynı ID'lerle yeni adlı bir gereksinimde ADDED yaz")
        after[name] = req
        touched.add(moved.get(name, name))
    for name, req in ops["ADDED"].items():
        if name in after or name in ops["REMOVED"]:
            errors.append(f"ADDED: `{name}` adında gereksinim zaten var" if name in after else f"`{name}` aynı change'de hem REMOVED hem ADDED; yeni gereksinime başka ad ver")
            continue
        after[name] = req
    if main and not after:
        errors.append("capability'nin bütün gereksinimleri kaldırılamaz; bu insan PR'ıyla yapılır")
    return after, errors, touched & set(main)


def spec_effect(root: Path, change: Change) -> Effect:
    """`root`: main'in ağacı (`openspec/specs/` değişmeden önceki hâl). Change başka bir ağaçta durabilir."""
    e = Effect()
    for cap in change.capabilities():
        text = change.read(f"specs/{cap}/spec.md") or ""
        main = main_requirements(root, cap)
        after, errors, touched = apply(main, text)
        e.errors += [(cap, x) for x in errors]
        e.touched[cap] = touched
        old = {s.id: s for r in main.values() for s in r.scenarios}
        ids = [s.id for r in after.values() for s in r.scenarios]
        new = {s.id: s for r in after.values() for s in r.scenarios}
        here = {s.id for op in ("ADDED", "MODIFIED") for r in parse(text).get(f"{op} Requirements", {}).values() for s in r.scenarios}
        e.old.update(old)
        e.new.update(new)
        e.duplicates += sorted({i for i in ids if ids.count(i) > 1})
        e.added += sorted(set(new) - set(old))
        e.removed += sorted(set(old) - set(new))
        both = set(old) & set(new)
        changed = {i for i in both if scenario_key(old[i]) != scenario_key(new[i])}
        e.modified += sorted(changed)
        e.carried += sorted((both - changed) & here)
        e.statements += [(n, norm(main[n].statement), norm(after[n].statement)) for n in main if n in after and norm(main[n].statement) != norm(after[n].statement)]
    return e


def side_by_side(e: Effect) -> str:
    """Eski ve yeni acceptance example yan yana (CUJ F1-4); metin spec'ten alınır, agent yazmaz."""
    def cell(s: Scenario | None) -> str:
        if s is None:
            return "—"
        return "<br>".join([f"*{s.title}*", *(ln.strip().removeprefix("- ") for ln in s.lines if ln.strip())]).replace("|", "\\|")
    out = []
    if e.modified or e.removed:
        out += ["| Acceptance example | Bugün | Bu işten sonra |", "| :-- | :-- | :-- |"]
        out += [f"| `{i}` değişiyor | {cell(e.old[i])} | {cell(e.new[i])} |" for i in e.modified]
        out += [f"| `{i}` **kalkıyor** | {cell(e.old[i])} | — |" for i in e.removed]
    if e.statements:
        out += ["", "| Gereksinim cümlesi | Bugün | Bu işten sonra |", "| :-- | :-- | :-- |"]
        out += [f"| {n} | {a} | {b} |".replace("\n", "<br>") for n, a, b in e.statements]
    return "\n".join(out).strip()
