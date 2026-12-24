"""GitHub App installation token'ları (kimlik modu `apps`; F3).

Her rolün kendi App'i vardır (`roles/agents.yaml`, `app_id`). Private key'ler orchestrator host'unda
`FACTORY_HOME/keys/<rol>.pem` dosyasında durur; repoya ve agent workspace'ine girmez. Token rolün adına,
yalnızca verilen repo için üretilir ve süresi dolana kadar bellekte tutulur.

`bootstrap` modunda bu modül kullanılmaz: bütün yazmalar operator token'ıyla yapılır.
`cryptography` paketi yalnızca burada gerekir (`pip install -e .[apps]`).
"""
from __future__ import annotations

import base64
import calendar
import json
import time
from pathlib import Path

from checks.common.github import GitHub


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id: int | str, pem: bytes, now: float | None = None) -> str:
    """App kimliğiyle imzalı RS256 JWT (GitHub en çok 10 dakika kabul eder)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    now = int(now or time.time())
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}, separators=(",", ":")).encode())
    key = serialization.load_pem_private_key(pem, password=None)
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(sig)}"


class AppTokens:
    def __init__(self, policy, home: Path, client=GitHub):
        self.policy, self.keys, self.client = policy, Path(home) / "keys", client
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}

    def token(self, role: str, repo: str) -> str:
        """`role` adına `repo` (owner/name) için installation token'ı."""
        return self._issue(role, repo, f"repos/{repo}/installation", {"repositories": [repo.split("/")[1]]})

    def org_token(self, role: str, org: str) -> str:
        """`role` App'inin organizasyondaki kurulumunun bütün repoları için token (orchestrator'ın kendi kimliği)."""
        return self._issue(role, org, f"orgs/{org}/installation", {})

    def _issue(self, role: str, scope: str, installation: str, body: dict) -> str:
        hit = self._cache.get((role, scope))
        if hit and hit[0] - time.time() > 300:
            return hit[1]
        app_id = self.policy.role(role).get("app_id")
        key = self.keys / f"{role}.pem"
        if not app_id or not key.is_file():
            raise RuntimeError(f"`{role}` rolünün App'i kurulu değil (app_id: {app_id}, key: {key}); identity.mode `apps` iken her rolün App'i gerekir")
        gh = self.client(app_jwt(app_id, key.read_bytes()))
        inst = gh.get(installation)["id"]
        tok = gh.post(f"app/installations/{inst}/access_tokens", body)
        exp = calendar.timegm(time.strptime(tok["expires_at"], "%Y-%m-%dT%H:%M:%SZ"))
        self._cache[(role, scope)] = (exp, tok["token"])
        return tok["token"]
