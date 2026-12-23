"""Bir push'un ya da commit'in kimin adına yapıldığının çözülmesi.

apps modu:      kimlik, GitHub'ın kaydettiği push eden actor'dır (repository activity). Commit'in author
                alanı kimlik kanıtı sayılmaz (M1).
bootstrap modu: push eden actor operator hesabıdır; rol commit'in `Factory-Role` trailer'ından okunur.
                Bu DOĞRULANMIŞ kimlik değildir; `identity-verified` kuralı bunu raporlar.
"""
from __future__ import annotations

from dataclasses import dataclass

from .policy import Policy
from .spec import TRAILER_ROLE


@dataclass(frozen=True)
class Who:
    kind: str            # agent | human | unknown
    name: str            # rol adı ya da login
    verified: bool = True
    human_roles: frozenset = frozenset()

    def __str__(self) -> str:
        return f"{self.kind}:{self.name}" + ("" if self.verified else " (doğrulanmadı)")


class Identity:
    def __init__(self, policy: Policy):
        self.policy = policy
        self.mode = policy.identity.get("mode", "apps")
        self.operators = {o["id"] for o in policy.identity.get("bootstrap_operators", [])}
        self._by_actor = {}
        for name in policy.role_names():
            r = policy.role(name)
            if r.get("actor"):
                self._by_actor[r["actor"].lower()] = name

    def resolve(self, actor: dict | None, commit_message: str = "") -> Who:
        """actor: GitHub kullanıcı nesnesi ({login, id, type})."""
        actor = actor or {}
        login, uid, typ = actor.get("login", ""), actor.get("id"), actor.get("type", "")
        if typ == "Bot":
            role = self._by_actor.get(login.lower())
            return Who("agent", role) if role else Who("unknown", login)
        if typ != "User":
            return Who("unknown", login or "?")
        if self.mode == "bootstrap" and uid in self.operators:
            m = TRAILER_ROLE.search(commit_message or "")
            if m:
                role = m.group(1)
                return Who("agent", role, verified=False) if role in self.policy.role_names() else Who("unknown", f"{login}/{role}")
        roles = self.policy.human_roles(user_id=uid)
        return Who("human", login, human_roles=frozenset(roles)) if roles else Who("unknown", login)

    def is_actions(self, user: dict | None) -> bool:
        slug = self.policy.identity.get("actions_app_slug", "github-actions")
        return bool(user) and user.get("login", "").lower() == f"{slug}[bot]"

    def may_write_verdict(self, role: str, creator: dict | None) -> bool:
        """Verdict status'ünü yazan kimlik rolün kendisi mi?"""
        creator = creator or {}
        if self.mode == "bootstrap":
            return creator.get("id") in self.operators
        return creator.get("login", "").lower() == self.policy.role(role).get("actor", "").lower()
