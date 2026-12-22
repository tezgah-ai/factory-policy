"""Path class'ların çözülmesi (F0, Daraltma kuralı; çatı belge, Path ownership).

Öncelik: unbindable → projenin human yolları → varsayılan tablo (en uzun eşleşen desen) → human.
Tabloda karşılığı olmayan yol yalnızca insanlarındır (G6).
"""
from __future__ import annotations

import re
from functools import lru_cache

CLASSES = ("spec", "archive", "test", "code", "human")


@lru_cache(maxsize=None)
def glob_to_regex(pattern: str) -> re.Pattern:
    """`*` tek yol parçası, `**` her derinlik (sıfır parça dahil)."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile("^" + out + "$")


def matches(pattern: str, path: str) -> bool:
    return bool(glob_to_regex(pattern).match(path))


def any_match(patterns, path: str) -> bool:
    return any(matches(p, path) for p in patterns)


class PathTable:
    def __init__(self, table: dict, project_human: list[str] | None = None):
        self.table = table
        self.project_human = [p.rstrip("/") for p in (project_human or [])]
        self.manifests = table.get("manifests", [])
        self.lockfiles = table.get("lockfiles", [])

    def classify(self, path: str) -> str:
        path = path.replace("\\", "/").lstrip("/")
        if any_match(self.table.get("unbindable", []), path):
            return "human"
        for p in self.project_human:
            if path == p or path.startswith(p + "/"):
                return "human"
        best, best_len = "human", -1
        for cls, patterns in self.table.get("classes", {}).items():
            for pat in patterns:
                if matches(pat, path) and len(pat) > best_len:
                    best, best_len = cls, len(pat)
        if best == "human" and (self.is_manifest(path) or any_match(self.lockfiles, path)):
            return "code"
        return best

    def is_manifest(self, path: str) -> bool:
        return any_match(self.manifests, path)

    def validate_project_human(self) -> list[str]:
        """Varsayılan spec, archive ya da test yolunun tamamını human yapan ekleme geçmez (F0, İlerleme tabanı)."""
        errors = []
        for p in self.project_human:
            for cls in ("spec", "archive", "test", "code"):
                for pat in self.table.get("classes", {}).get(cls, []):
                    root = pat.split("/**")[0]
                    if "*" not in root and (root == p or root.startswith(p + "/")):
                        errors.append(f"`{p}` varsayılan `{cls}` yolunun tamamını human yapıyor (`{pat}`)")
        return errors
