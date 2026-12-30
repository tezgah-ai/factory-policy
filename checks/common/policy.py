"""factory-policy verisinin okunması. Değerler kodda sabitlenmez; hepsi buradan gelir."""
from __future__ import annotations

import json
import os
from functools import cached_property
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from .paths import PathTable

ROOT = Path(os.environ.get("FACTORY_POLICY_DIR") or Path(__file__).resolve().parents[2])


def load_yaml(path: Path | str):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def schema_errors(schema_name: str, data, root: Path = ROOT) -> list[str]:
    schema = json.loads((root / "contracts" / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
    v = Draft202012Validator(schema)
    return [f"{'/'.join(str(p) for p in e.absolute_path) or '(kök)'}: {e.message}" for e in sorted(v.iter_errors(data), key=str)]


class Policy:
    def __init__(self, root: Path | str = ROOT):
        self.root = Path(root)

    def _y(self, rel: str):
        return load_yaml(self.root / rel)

    @cached_property
    def rules(self) -> dict:
        return self._y("defaults/rules.yaml")["rules"]

    def mode(self, rule: str) -> str:
        """Tanımsız kural observe sayılır: yeni kural önce izlenir (MVP ilkesi)."""
        return self.rules.get(rule, "observe")

    @cached_property
    def limits(self) -> dict:
        return self._y("defaults/limits.yaml")

    @cached_property
    def identity(self) -> dict:
        return self._y("defaults/identity.yaml")

    @cached_property
    def ownership(self) -> dict:
        return self._y("defaults/path-ownership.yaml")

    @cached_property
    def agents(self) -> dict:
        return self._y("roles/agents.yaml")

    @cached_property
    def humans(self) -> dict:
        return self._y("roles/humans.yaml")

    @cached_property
    def approvals(self) -> dict:
        return self._y("approvals/policy.yaml")

    @cached_property
    def projects(self) -> dict:
        return self._y("projects.yaml")

    def project_repos(self, name: str) -> list[str]:
        """Projenin repoları; hub ilk sıradadır."""
        p = self.projects["projects"][name]
        return [p["hub"]] + [r for r in p.get("repos") or [] if r != p["hub"]]

    def hub_of(self, repo: str) -> str | None:
        """Service repo'sunun (kısa ad) hub'ı; repo hiçbir projede değilse None."""
        return next((p["hub"] for n, p in self.projects["projects"].items() if repo in self.project_repos(n)), None)

    @cached_property
    def secret_patterns(self) -> list[dict]:
        f = self.root / "defaults" / "secret-patterns.yaml"
        return (load_yaml(f) or {}).get("patterns", []) if f.is_file() else []

    @cached_property
    def versions(self) -> dict:
        return self._y("versions.yaml")

    def tool(self, name: str) -> dict:
        return self._y(f"defaults/tools/{name}.yaml")

    def template(self, rel: str) -> str:
        return (self.root / "templates" / rel).read_text(encoding="utf-8")

    def path_table(self, factory_yaml: dict | None = None) -> PathTable:
        human = ((factory_yaml or {}).get("paths") or {}).get("human") or []
        return PathTable(self.ownership, human)

    # --- roller -----------------------------------------------------------------
    def role(self, name: str) -> dict:
        r = self.agents["roles"].get(name) or self.agents.get("components", {}).get(name)
        if r is None:
            raise KeyError(f"tanımsız rol: {name}")
        return {**self.agents.get("defaults", {}), **r}

    def role_names(self) -> list[str]:
        return list(self.agents["roles"]) + list(self.agents.get("components", {}))

    def human_roles(self, login: str | None = None, user_id: int | None = None, *, decides_only: bool = False) -> set[str]:
        out = set()
        for role, spec in self.humans["roles"].items():
            for m in spec["members"]:
                same = (user_id is not None and m["id"] == user_id) or (user_id is None and login and m["login"].lower() == login.lower())
                if same and (m["decides"] or not decides_only):
                    out.add(role)
        if (d := self.delegate(user_id)) and (d["decides"] or not decides_only):
            out |= set(d["roles"])
        return out

    def delegate(self, user_id: int | None) -> dict | None:
        """Bir insanın adına işlem yapan araç (roles/humans.yaml, `delegates`); insan sayılmaz, kayıtta `delegate:` diye ayrılır."""
        return next((d for d in self.humans.get("delegates") or [] if user_id is not None and d["id"] == user_id), None)

    def validate_agents(self) -> list[str]:
        """Görev ayrımı değişmezleri (F3): schema'nın yazamadığı kurallar."""
        errors = schema_errors("agent-roles", self.agents, self.root)
        seen: dict[str, str] = {}
        for name, r in self.agents["roles"].items():
            gw = set(r.get("gateway", []))
            if "push" in gw and "verdict" in gw:
                errors.append(f"{name}: push ile verdict aynı rolde olamaz")
            if "push" in gw and not r.get("path_class") and r.get("repo_scope") != "holdout":
                errors.append(f"{name}: path_class olmadan push verilemez")
            pc = r.get("path_class")
            if pc:
                if pc in seen:
                    errors.append(f"{name}: `{pc}` class'ı zaten {seen[pc]} rolünde")
                seen[pc] = name
        return errors

    def validate_humans(self, data: dict | None = None) -> list[str]:
        """roles-valid (F2): schema + bir rolde aynı id ya da login iki kez geçmez."""
        data = data if data is not None else self.humans
        errors = schema_errors("roles", data, self.root)
        for role, spec in (data.get("roles") or {}).items():
            ids, logins = set(), set()
            for m in spec.get("members", []):
                if m.get("id") in ids:
                    errors.append(f"{role}: id {m.get('id')} iki kez yazılmış")
                if str(m.get("login", "")).lower() in logins:
                    errors.append(f"{role}: login {m.get('login')} iki kez yazılmış")
                ids.add(m.get("id"))
                logins.add(str(m.get("login", "")).lower())
        members = {role: spec.get("members", []) for role, spec in (data.get("roles") or {}).items()}
        for d in data.get("delegates") or []:   # araç yetkiyi yalnızca karar veren bir insandan alır
            if any(m.get("id") == d.get("id") for ms in members.values() for m in ms):
                errors.append(f"delegates: {d.get('login')} aynı zamanda insan üye")
            errors += [f"delegates: {d.get('login')} adına çalıştığı {d.get('for')} `{role}` rolünde karar vermiyor" for role in d.get("roles") or []
                       if not any(m.get("login") == d.get("for") and m.get("decides") for m in members.get(role, []))]
        return errors
