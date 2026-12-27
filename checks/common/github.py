"""Küçük bir GitHub REST istemcisi (yalnızca standart kütüphane)."""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import nullcontext


class GitHubError(RuntimeError):
    def __init__(self, status: int, method: str, path: str, body: str):
        super().__init__(f"GitHub {method} {path} -> {status}: {body[:300]}")
        self.status, self.body = status, body


def default_token() -> str:
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        return tok
    gh = "gh"
    for cand in (r"C:\Program Files\GitHub CLI\gh.exe",):
        if os.path.exists(cand):
            gh = cand
    return subprocess.run([gh, "auth", "token"], capture_output=True, text=True, check=True).stdout.strip()


class GitHub:
    def __init__(self, token: str | None = None, api: str | None = None):
        self._token = token or default_token()   # str ya da çağrılınca güncel token'ı veren işlev (App token'ı bir saatte dolar)
        self._etags: dict[tuple[str, str], tuple[str, bytes]] = {}   # (url, accept) -> (ETag, gövde): 304 kotadan düşmez
        self.calls = {"sent": 0, "unchanged": 0}
        self.around = nullcontext   # ağ beklenirken girilen context; orchestrator sırayı öteki işlere bırakır
        self._lock = threading.Lock()
        self.api = (api or os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")

    @property
    def token(self) -> str:
        return self._token() if callable(self._token) else self._token

    def request(self, method: str, path: str, body=None, **kw):
        with self.around():
            return self._request(method, path, body, **kw)

    def _request(self, method: str, path: str, body=None, *, accept: str = "application/vnd.github+json", raw: bool = False, params: dict | None = None):
        url = path if path.startswith("http") else self.api + "/" + path.lstrip("/")
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        key = (url, accept)
        known = self._etags.get(key) if method == "GET" else None
        for attempt in range(4):
            self.calls["sent"] += 1
            req = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": f"Bearer {self.token}", "Accept": accept,
                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "factory-policy",
                **({"If-None-Match": known[0]} if known else {}),
                **({"Content-Type": "application/json"} if data else {})})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    content = resp.read()
                    self.last_headers = dict(resp.headers)
                    if method == "GET" and resp.headers.get("ETag") and len(content) < 2_000_000:
                        with self._lock:
                            self._etags.pop(key, None)
                            self._etags[key] = (resp.headers["ETag"], content)
                            if len(self._etags) > 1000:
                                self._etags.pop(next(iter(self._etags)))
                    if raw:
                        return content
                    return json.loads(content) if content else None
            except urllib.error.HTTPError as e:
                if e.code == 304 and known:
                    self.calls["unchanged"] += 1
                    self.last_headers = dict(e.headers)
                    return known[1] if raw else (json.loads(known[1]) if known[1] else None)
                text = e.read().decode("utf-8", "replace")
                if e.code in (502, 503, 504) or (e.code == 403 and "rate limit" in text.lower()):
                    time.sleep(2 ** attempt * 2)
                    continue
                raise GitHubError(e.code, method, path, text) from None
            except (urllib.error.URLError, http.client.HTTPException, ConnectionError) as e:
                # yarıda kesilen cevap (IncompleteRead) yalnızca okumada yinelenir: yazma isteği işlenmiş olabilir
                if attempt == 3 or (method != "GET" and not isinstance(e, urllib.error.URLError)):
                    raise
                time.sleep(2 ** attempt)
        raise GitHubError(599, method, path, "yeniden deneme sınırı aşıldı")

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body if body is not None else {}, **kw)

    def patch(self, path, body=None, **kw):
        return self.request("PATCH", path, body if body is not None else {}, **kw)

    def put(self, path, body=None, **kw):
        return self.request("PUT", path, body if body is not None else {}, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)

    def paginate(self, path: str, *, params: dict | None = None, key: str | None = None, limit: int = 2000) -> list:
        out, page = [], 1
        while len(out) < limit:
            p = {"per_page": 100, "page": page, **(params or {})}
            chunk = self.get(path, params=p)
            if key and isinstance(chunk, dict):
                chunk = chunk.get(key, [])
            if not chunk:
                break
            out += chunk
            if len(chunk) < 100:
                break
            page += 1
        return out

    def graphql(self, query: str, variables: dict | None = None):
        res = self.post("graphql", {"query": query, "variables": variables or {}})
        if res.get("errors"):
            raise GitHubError(200, "POST", "graphql", json.dumps(res["errors"]))
        return res["data"]

    def content(self, repo: str, path: str, ref: str) -> str | None:
        try:
            return self.get(f"repos/{repo}/contents/{urllib.parse.quote(path)}", params={"ref": ref},
                            accept="application/vnd.github.raw", raw=True).decode("utf-8")
        except GitHubError as e:
            if e.status == 404:
                return None
            raise
