"""tests-red: test writer'ın commit'indeki test sonuçlarının sınıflandırılması (F1, V2: valid red).

PR başına altı değerden biri: valid_red, invalid_red, green, no_tests, environment_unavailable, not_baseline.
Araca özel her değer kural verisinden (defaults/tools/<araç>.yaml) gelir. Sınıflandırılamayan sonuç
invalid red'dir (G6).
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

VALID, INVALID, GREEN = "valid_red", "invalid_red", "green"


@dataclass
class TestOutcome:
    file: str
    name: str
    tags: list[str]
    cls: str
    reason: str = ""


def _norm(p: str) -> str:
    return p.replace("\\", "/").lstrip("./")


def _missing_symbol(rule: dict, text: str, project_modules: set[str]) -> bool:
    for pat in rule.get("missing_symbol", []):
        m = re.search(pat, text, re.M)
        if not m:
            continue
        if rule.get("missing_symbol_scope") == "relative-specifier":
            return True
        if m.group("module").split(".")[0] in project_modules:
            return True
    return False


def parse_junit(rule: dict, report: Path, project_modules: set[str], base_dir: str = "") -> tuple[str | None, list[TestOutcome]]:
    """-> (koşuyu geçersiz kılan sebep | None, sonuçlar). `base_dir`: raporun yollarının göreli olduğu klasör."""
    try:
        root = ET.parse(report).getroot()
    except Exception as e:
        return f"rapor okunamadı: {type(e).__name__}", []
    out, fe = [], rule.get("file_entry", {})
    prefix = (_norm(base_dir).rstrip("/") + "/") if base_dir else ""
    for c in root.iter("testcase"):
        name, cls = c.get("name", ""), c.get("classname", "")
        err, fail = c.find("error"), c.find("failure")
        bad = err if err is not None else fail
        text = ((bad.get("message") or "") + "\n" + (bad.text or "")) if bad is not None else ""
        is_file = (bool(fe.get("message_equals")) and err is not None and err.get("message") == fe["message_equals"]) or \
                  (bool(fe.get("name_equals_classname")) and bad is not None and name == cls)
        if is_file:
            f = name.replace(".", "/") + ".py" if fe.get("file_from") == "name-dotted" else cls
            k = VALID if _missing_symbol(rule, text, project_modules) else INVALID
            last = (bad.get("message") or "").strip().splitlines()[0][:120] if fe.get("name_equals_classname") and (bad.get("message") or "").strip() \
                else (text.strip().splitlines() or [""])[-1][:120]
            out.append(TestOutcome(prefix + _norm(f), "(dosya yüklenemedi)", [], k, "eksik sembol" if k == VALID else last))
            continue
        f = c.get("file") or (cls if rule.get("test_file_from") == "classname" else cls.replace(".", "/") + ".py")
        ts = rule.get("tag_source", {})
        if ts.get("name_regex"):
            tags = [m.group("tag") for m in re.finditer(ts["name_regex"], name)]
        else:
            tags = [p.get("value") for p in c.findall(f"properties/property[@name='{ts.get('property', 'wi')}']")]
        if c.find("skipped") is not None:
            k, why = INVALID, "skip: test çalışmadı"
        elif bad is None:
            k, why = GREEN, ""
        else:
            k, why = VALID, (bad.get("message") or "")[:120]
        out.append(TestOutcome(prefix + _norm(f), name, [t for t in tags if t], k, why))
    return None, out


def report_base(rule: dict, service_path: str) -> str:
    """Rapordaki yolların göreli olduğu klasör; repo kökü için ''."""
    return "" if rule.get("report_paths") != "service" or service_path in (".", "./", "") else service_path


def project_modules(repo_dir: Path, service_paths: list[str]) -> set[str]:
    """pytest için proje modülleri: servis klasörünün ve varsa src/ alt klasörünün doğrudan altındaki paket ve modüller."""
    mods = set()
    for sp in service_paths:
        for d in (repo_dir / sp, repo_dir / sp / "src"):
            if d.is_dir():
                for p in d.iterdir():
                    if p.is_dir() and not p.name.startswith((".", "_")) and p.name not in ("tests", "src"):
                        mods.add(p.name)
                    elif p.suffix == ".py":
                        mods.add(p.stem)
    return mods


def classify_pr(*, reports: list[tuple[dict, Path, str]], work_item_tags: set[str], work_item_files: set[str],
                project_mods: set[str], diff_classes: set[str], health_ok: bool = True) -> dict:
    """PR'ın değerini seçer; ilk tutan yazılır (F1, R3-N1).

    reports: (araç kuralı, rapor yolu, raporun göreli olduğu klasör)
    work_item_tags: işin etiketleri (senaryo ID'leri ve <change-id>#<görev>)
    work_item_files: etiketi metin olarak taşıyan test dosyaları (yüklenemeyen dosyaların tanınması için)
    diff_classes: commit'in main'e göre diff'inin dokunduğu path class'lar
    """
    if diff_classes - {"test"}:
        return {"value": "not_baseline", "tests": [], "reason": f"diff test class'ının dışına dokunuyor: {sorted(diff_classes - {'test'})}"}
    if not health_ok:
        return {"value": "environment_unavailable", "tests": [], "reason": "preview health geçmedi"}
    tests: list[TestOutcome] = []
    aborted = []
    for rule, path, base in reports:
        if not Path(path).is_file():
            aborted.append(f"rapor yok: {path}")
            continue
        abort, outs = parse_junit(rule, Path(path), project_mods, base)
        if abort:
            aborted.append(abort)
        tests += outs
    mine = [t for t in tests if set(t.tags) & work_item_tags or (t.name == "(dosya yüklenemedi)" and t.file in work_item_files)]
    seen_files = {t.file for t in mine}
    for f in sorted(work_item_files - seen_files):
        mine.append(TestOutcome(f, "(raporda yok)", [], INVALID, "etiketi taşıyan dosyanın hiçbir testi raporda yok"))
    rows = [{"file": t.file, "name": t.name, "tags": t.tags, "class": t.cls, "reason": t.reason} for t in mine]
    if not work_item_files and not mine:
        return {"value": "no_tests", "tests": rows, "reason": "işin etiketini taşıyan test yok"}
    if aborted:
        return {"value": "invalid_red", "tests": rows, "reason": "; ".join(aborted)}
    if any(t.cls == INVALID for t in mine):
        return {"value": "invalid_red", "tests": rows, "reason": "en az bir test invalid red"}
    if any(t.cls == VALID for t in mine):
        return {"value": "valid_red", "tests": rows, "reason": "", "green": [t.name for t in mine if t.cls == GREEN]}
    return {"value": "green", "tests": rows, "reason": "işin bütün testleri main'de zaten geçiyor"}
