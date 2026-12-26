"""Dependency manifest'lerinin okunması (package.json, pyproject.toml). gate-policy ve orchestrator birlikte kullanır."""
from __future__ import annotations

import json
import re
import tomllib

NPM_KEYS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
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


def named_in(package: str, plan: str) -> bool:
    """Paketin adı onaylı change'in metninde geçiyor mu?"""
    return re.search(rf"(?<![\w@/.-]){re.escape(package)}(?![\w/-])", plan, re.I) is not None
