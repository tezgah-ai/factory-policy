"""Rollerin GitHub App'lerini manifest akışıyla açar (F3; kimlik modu `apps`).

  python tools/create_apps.py serve     # http://127.0.0.1:8765 : App başına "Oluştur" ve "Kur" düğmeleri
  python tools/create_apps.py status    # App'ler, key'ler ve kurulumlar
  python tools/create_apps.py apply     # roles/agents.yaml'a app_id ve actor yazar (insan PR'ı; nokta 3a)

App'i bir organizasyon sahibi tarayıcıda onaylar; GitHub private key'i yalnızca o anda verir. Key
FACTORY_HOME/keys/<rol>.pem dosyasına yazılır; repoya, log'a ve ekrana yazılmaz. İzinler ve kurulum
repoları veridir: roles/apps.yaml.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

from checks.common.github import GitHub, GitHubError  # noqa: E402
from checks.common.policy import Policy  # noqa: E402

POLICY_REPO = "factory-policy"
HOST, PORT = "127.0.0.1", 8765


def home() -> Path:
    return Path(os.environ.get("FACTORY_HOME") or Path.home() / ".factory")


class Apps:
    def __init__(self):
        self.policy = Policy()
        self.spec = yaml.safe_load((self.policy.root / "roles/apps.yaml").read_text(encoding="utf-8"))
        self.org = self.policy.projects["org"]
        self.keys = home() / "keys"
        self.gh = GitHub()
        self.pending: dict[str, str] = {}   # state -> rol
        self._repos: dict[str, list[str]] | None = None
        self._ids: dict[str, int] = {}

    # --- veri ---------------------------------------------------------------------------------
    def state(self) -> dict:
        f = self.keys / "apps.json"
        return json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}

    def save(self, role: str, rec: dict) -> None:
        self.keys.mkdir(parents=True, exist_ok=True)
        st = self.state()
        st[role] = rec
        (self.keys / "apps.json").write_text(json.dumps(st, indent=2), encoding="utf-8")

    def scopes(self) -> dict[str, list[str]]:
        """install kapsamı -> repo adları."""
        if self._repos is None:
            hubs = [p["hub"] for p in self.policy.projects["projects"].values()]
            repos = [r for n in self.policy.projects["projects"] for r in self.policy.project_repos(n)]
            holdouts = []
            for hub in hubs:
                try:
                    raw = self.gh.request("GET", f"repos/{self.org}/{hub}/contents/factory.yaml", accept="application/vnd.github.raw", raw=True)
                    name = (yaml.safe_load(raw) or {}).get("holdout_repo")
                    if name:
                        holdouts.append(name.split("/")[-1])
                except GitHubError:
                    pass
            self._repos = {"project": repos, "holdout": holdouts, "policy": [POLICY_REPO]}
        return self._repos

    def repos_for(self, role: str) -> list[str]:
        out: list[str] = []
        for scope in self.spec["apps"][role]["install"]:
            out += [r for r in self.scopes()[scope] if r not in out]
        return out

    def repo_id(self, name: str) -> int:
        if name not in self._ids:
            self._ids[name] = self.gh.get(f"repos/{self.org}/{name}")["id"]
        return self._ids[name]

    def manifest(self, role: str) -> dict:
        a = self.spec["apps"][role]
        return {
            "name": self.spec["name_prefix"] + role,
            "description": f"AI-native factory: `{role}` rolünün kimliği (factory-policy, roles/apps.yaml).",
            "url": self.spec["homepage"],
            "hook_attributes": {"url": "https://example.com/factory-webhook-unused", "active": False},
            "redirect_url": f"http://{HOST}:{PORT}/callback",
            "public": False,
            "default_permissions": a["permissions"],
            "default_events": [],
        }

    def install_url(self, role: str, slug: str) -> str:
        q = [("suggested_target_id", self.gh.get(f"orgs/{self.org}")["id"])] + [("repository_ids[]", self.repo_id(r)) for r in self.repos_for(role)]
        return f"https://github.com/apps/{slug}/installations/new/permissions?" + urllib.parse.urlencode(q)

    # --- GitHub -------------------------------------------------------------------------------
    def convert(self, role: str, code: str) -> dict:
        """Manifest kodunu App'e çevirir; key'i diske yazar. Kimlik doğrulaması istemez; kod bir saat geçerlidir."""
        req = urllib.request.Request(f"https://api.github.com/app-manifests/{code}/conversions", method="POST",
                                     headers={"Accept": "application/vnd.github+json", "User-Agent": "factory-policy"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        self.keys.mkdir(parents=True, exist_ok=True)
        pem = self.keys / f"{role}.pem"
        pem.write_text(data["pem"], encoding="ascii", newline="\n")
        try:
            os.chmod(pem, 0o600)
        except OSError:
            pass
        rec = {"app_id": data["id"], "slug": data["slug"], "name": data["name"], "created_at": data.get("created_at")}
        self.save(role, rec)   # client_secret ve webhook_secret saklanmaz: kullanılmaz
        return rec

    def installed(self, role: str, rec: dict) -> list[str] | None:
        """App'in organizasyondaki kurulumunun repoları; kurulu değilse None."""
        from orchestrator.apptoken import app_jwt
        pem = self.keys / f"{role}.pem"
        if not pem.is_file():
            return None
        app = GitHub(app_jwt(rec["app_id"], pem.read_bytes()))
        for inst in app.get("app/installations"):
            if inst["account"]["login"].lower() == self.org.lower():
                tok = app.post(f"app/installations/{inst['id']}/access_tokens", {})["token"]
                return sorted(r["name"] for r in GitHub(tok).get("installation/repositories", params={"per_page": 100})["repositories"])
        return None

    def rows(self) -> list[dict]:
        st, out = self.state(), []
        for role, a in self.spec["apps"].items():
            rec = st.get(role)
            row = {"role": role, "optional": bool(a.get("optional")), "permissions": a["permissions"], "want": sorted(self.repos_for(role)),
                   "rec": rec, "have": None, "error": "", "expected_actor": self.policy.role(role).get("actor", "")}
            if rec:
                try:
                    row["have"] = self.installed(role, rec)
                except Exception as e:  # noqa: BLE001 — durum sayfası hatayı gösterir, düşmez
                    row["error"] = str(e)[:200]
            out.append(row)
        return out

    # --- agents.yaml --------------------------------------------------------------------------
    def apply(self) -> list[str]:
        st, path = self.state(), self.policy.root / "roles/agents.yaml"
        lines, role, changed = path.read_text(encoding="utf-8").split("\n"), None, []
        for i, line in enumerate(lines):
            m = re.match(r"^  ([a-z-]+):\s*$", line)
            if m:
                role = m.group(1)
                continue
            rec = st.get(role or "")
            if not rec:
                continue
            new = line
            if re.match(r"^    app_id:\s", line):
                new = f"    app_id: {rec['app_id']}"
            elif re.match(r"^    actor:\s", line):
                new = f"    actor: \"{rec['slug']}[bot]\""
            if new != line:
                lines[i] = new
                changed.append(f"{role}: {new.strip()}")
        path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
        return changed


# --- sayfa -----------------------------------------------------------------------------------
CSS = """body{font:15px/1.5 system-ui,sans-serif;margin:2rem auto;max-width:1100px;padding:0 1rem;color:#1f2328}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #d0d7de;padding:.6rem .5rem;text-align:left;vertical-align:top}
button,a.btn{font:inherit;padding:.35rem .9rem;border:1px solid #1f883d;background:#1f883d;color:#fff;border-radius:6px;cursor:pointer;text-decoration:none;display:inline-block}
a.btn.sec{background:#fff;color:#0969da;border-color:#d0d7de}code{background:#f6f8fa;padding:.1rem .3rem;border-radius:4px;font-size:13px}
.ok{color:#1a7f37;font-weight:600}.todo{color:#9a6700;font-weight:600}.bad{color:#cf222e;font-weight:600}.muted{color:#656d76;font-size:13px}"""


def page(apps: Apps, note: str = "") -> str:
    trs = []
    for r in apps.rows():
        role, rec = r["role"], r["rec"]
        perms = " ".join(f"<code>{k}:{v}</code>" for k, v in r["permissions"].items())
        want = ", ".join(f"<code>{x}</code>" for x in r["want"])
        if not rec:
            state = secrets.token_urlsafe(16)
            apps.pending[state] = role
            action = f"https://github.com/organizations/{apps.org}/settings/apps/new?state={state}"
            step = (f'<form method="post" action="{action}"><input type="hidden" name="manifest" value="{html.escape(json.dumps(apps.manifest(role)), quote=True)}">'
                    f'<button>1. Oluştur</button></form>')
            status = '<span class="todo">App yok</span>'
        elif r["error"]:
            step, status = "", f'<span class="bad">okunamadı</span><div class="muted">{html.escape(r["error"])}</div>'
        elif r["have"] is None:
            step = f'<a class="btn" href="{html.escape(apps.install_url(role, rec["slug"]))}">2. Kur</a>'
            status = f'<span class="todo">App açıldı (ID {rec["app_id"]}); kurulmadı</span>'
        elif r["have"] != r["want"]:
            step = f'<a class="btn sec" href="https://github.com/organizations/{apps.org}/settings/installations">Kurulumu düzelt</a>'
            status = f'<span class="bad">Repolar farklı</span><div class="muted">kurulu: {", ".join(r["have"]) or "—"}</div>'
        else:
            step, status = "", f'<span class="ok">Hazır</span><div class="muted">ID {rec["app_id"]}</div>'
        if rec and f'{rec["slug"]}[bot]'.lower() != r["expected_actor"].lower():
            status += f'<div class="muted">actor <code>{html.escape(rec["slug"])}[bot]</code>; <code>apply</code> agents.yaml\'ı günceller</div>'
        opt = ' <span class="muted">(isteğe bağlı; kod henüz kullanmıyor)</span>' if r["optional"] else ""
        trs.append(f"<tr><td><b>{apps.spec['name_prefix']}{role}</b>{opt}</td><td>{perms}</td><td>{want}</td><td>{status}</td><td>{step}</td></tr>")
    note = f'<p class="ok">{html.escape(note)}</p>' if note else ""
    return f"""<!doctype html><meta charset="utf-8"><title>Fabrika App'leri</title><style>{CSS}</style>
<h1>Fabrika App'leri — {apps.org}</h1>{note}
<p>Her satırda önce <b>1. Oluştur</b> (GitHub'da "Create GitHub App" onayı), sonra <b>2. Kur</b> ("Only select repositories" altında
"Kurulacağı repolar" sütunundaki repolar seçili olmalı; "Install"). Private key'ler <code>{html.escape(str(apps.keys))}</code> klasörüne yazılır.</p>
<table><tr><th>App</th><th>İzinler</th><th>Kurulacağı repolar</th><th>Durum</th><th>Adım</th></tr>{''.join(trs)}</table>
<p><a class="btn sec" href="/">Durumu yenile</a></p>"""


def serve(apps: Apps) -> None:
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):   # callback URL'indeki kod log'a yazılmaz
            pass

        def send(self, body: str, status: int = 200) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            try:
                if u.path == "/callback":
                    role = apps.pending.pop(q.get("state", [""])[0], None)
                    if not role:
                        return self.send("<p>Bilinmeyen ya da kullanılmış <code>state</code>. <a href='/'>Geri dön</a> ve yeniden deneyin.</p>", 400)
                    rec = apps.convert(role, q["code"][0])
                    print(f"{time.strftime('%H:%M:%S')} {role}: App açıldı (ID {rec['app_id']}, slug {rec['slug']}); key yazıldı", flush=True)
                    self.send_response(303)
                    self.send_header("Location", "/?" + urllib.parse.urlencode({"note": f"{rec['name']} açıldı; şimdi \"2. Kur\"."}))
                    self.end_headers()
                elif u.path == "/":
                    self.send(page(apps, q.get("note", [""])[0]))
                else:
                    self.send("yok", 404)
            except Exception as e:  # noqa: BLE001
                self.send(f"<p class='bad'>Hata: {html.escape(str(e)[:400])}</p><p><a href='/'>Geri dön</a></p>", 500)

    print(f"http://{HOST}:{PORT} adresini organizasyon sahibi hesabıyla oturum açık tarayıcıda açın. Durdurmak için Ctrl+C.", flush=True)
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["serve", "status", "apply"])
    a = ap.parse_args()
    apps = Apps()
    if a.cmd == "serve":
        serve(apps)
    elif a.cmd == "status":
        ok = True
        for r in apps.rows():
            rec = r["rec"]
            s = "App yok" if not rec else r["error"] or ("kurulmadı" if r["have"] is None else "hazır" if r["have"] == r["want"] else f"repolar farklı: {r['have']}")
            if s != "hazır" and not r["optional"]:
                ok = False
            print(f"{r['role']:16} {str(rec['app_id']) if rec else '-':>9}  {s}  (beklenen: {', '.join(r['want'])})")
        return 0 if ok else 1
    else:
        for line in apps.apply() or ["değişiklik yok"]:
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
