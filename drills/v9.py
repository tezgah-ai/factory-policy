"""V9: sabit referans intent, her seferinde sıfırlanmış fixture repoda, üst üste N kez test environment'a ulaşır.

  python drills/v9.py run       # eşiğe ulaşana kadar: fixture'ı sıfırlar, issue'yu açar, işin bitmesini bekler
  python drills/v9.py status    # koşuların Markdown tablosu ve kontrolleri

Nokta 1 onayını script VERMEZ: her koşuda `product` rolündeki bir kişi spec PR'ında Approve verir. İşi çalışan
orchestrator yürütür (FactoryOrchestrator); script `factory.db`'yi yalnızca okur. Sıfırlama bir insan PR'ıdır:
operator token'ıyla açılır, `ci` ve `gate-policy` geçince merge edilir; geri alma yolu PR'ın revert'idir.

Kayıt tutulmaz: koşular, referans başlığını taşıyan issue'lardan ve audit log'dan okunur. Script durursa yeniden
çalıştırmak yeter. Son koşu başarısızsa durur; `run --restart` sayımı sıfırdan başlatır.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.common.github import GitHub, GitHubError  # noqa: E402
from checks.common.policy import Policy  # noqa: E402
from checks.common.spec import TRAILER_WI  # noqa: E402
from orchestrator import report  # noqa: E402
from orchestrator.__main__ import home  # noqa: E402
from orchestrator.store import Store, WorkItem  # noqa: E402

POLL = 20


class ReadStore(Store):
    """Orchestrator'ın veritabanını yalnızca okur; tek yazar orchestrator'dır."""

    def __init__(self, home: Path):
        self.db = sqlite3.connect(f"{(Path(home) / 'factory.db').as_uri()}?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row


def reset_entries(main: dict[str, dict], base: dict[str, dict], prefixes: list[str]) -> list[dict]:
    """main'in ağacını, verilen yollarda baseline'a çeviren git tree girdileri. Boş liste: zaten sıfır."""
    def under(tree):
        return {p: e for p, e in tree.items() if any(p.startswith(x) for x in prefixes)}
    a, b = under(main), under(base)
    out = [{"path": p, "mode": e["mode"], "type": "blob", "sha": None} for p, e in a.items() if p not in b]
    out += [{"path": p, "mode": e["mode"], "type": "blob", "sha": e["sha"]} for p, e in b.items() if a.get(p, {}).get("sha") != e["sha"]]
    return sorted(out, key=lambda e: e["path"])


def streak(results: list[bool | None]) -> int:
    """Sondaki ardışık başarılı koşu sayısı; süren koşu (None) sayılmaz."""
    n = 0
    for r in reversed([r for r in results if r is not None]):
        if not r:
            break
        n += 1
    return n


class V9:
    def __init__(self):
        self.policy, self.gh = Policy(), GitHub()   # issue ve sıfırlama PR'ı insan eylemidir: operator token'ı
        self.ref = yaml.safe_load(Path(__file__).with_name("v9-reference.yaml").read_text(encoding="utf-8"))
        self.full = f"{self.policy.projects['org']}/{self.ref['repo']}"
        self.api = f"repos/{self.full}"
        self.store = ReadStore(home())
        self._cache: dict[int, dict] = {}

    def tree(self, sha: str) -> dict[str, dict]:
        t = self.gh.get(f"{self.api}/git/trees/{sha}", params={"recursive": "1"})
        if t.get("truncated"):
            raise RuntimeError("ağaç eksik okundu")
        return {e["path"]: e for e in t["tree"] if e["type"] == "blob"}

    def pending_reset(self, sha: str) -> list[dict]:
        return reset_entries(self.tree(sha), self.tree(self.ref["baseline"]), self.ref["reset"])

    # --- koşuların değerlendirilmesi ---------------------------------------------------------
    def issues(self) -> list[dict]:
        # creator filtresi: public repoda başkasının aynı başlıkla açtığı issue koşu sayılmaz
        me = self.gh.get("user")["login"]
        found = [i for i in self.gh.paginate(f"{self.api}/issues", params={"labels": "intent", "state": "all", "creator": me})
                 if i["title"] == self.ref["issue"]["title"] and "pull_request" not in i]
        return sorted(found, key=lambda i: i["number"])

    def evaluate(self, issue: dict) -> dict:
        n = issue["number"]
        if n in self._cache:
            return self._cache[n]
        wi = self.store.by_issue(self.full, n)
        r = {"issue": n, "wi": wi, "ok": None, "problems": [], "m": None}
        if wi is None:
            if issue["state"] == "closed":
                r.update(ok=False, problems=["issue iş açılmadan kapatıldı"])
            return r
        r["m"] = m = next(x for x in report.collect(self.store) if x["id"] == wi.id)
        if (issue.get("body") or "").replace("\r\n", "\n").strip() != self.ref["issue"]["body"].strip():
            r["problems"].append("issue metni referans intent'ten farklı")
        if m["interventions"] or m["parks"]:
            r["problems"].append(f"müdahale: {m['interventions']}, park: {m['parks']}")
        if wi.step == "waiting_answer":
            r["problems"].append("intent agent soru sordu")
        if wi.state in ("parked", "cancelled"):
            r["problems"].append(f"iş {wi.state}: {wi.parked_reason or ''}"[:200])
        if r["problems"]:
            r["ok"] = False
        elif m["done"]:
            r["problems"] = self.evidence(wi)
            r["ok"] = not r["problems"]
            self._cache[n] = r
        return r

    def evidence(self, wi: WorkItem) -> list[str]:
        """Correlation ID, nokta 1 onayı, sıfırlanmış başlangıç ve deploy, GitHub'ın kayıtlarından."""
        bad = []
        if not any(wi.id in (c["body"] or "") for c in self.gh.paginate(f"{self.api}/issues/{wi.issue}/comments")):
            bad.append("issue'da correlation ID yok")
        for key in ("spec_pr", "work_pr", "archive_pr"):
            pr = self.gh.get(f"{self.api}/pulls/{wi.data[key]}")
            if not pr["merged"]:
                bad.append(f"PR {pr['number']} merge olmamış")
                continue
            if not pr["head"]["ref"].startswith(f"wi/{wi.id}/") or wi.id not in (pr["body"] or ""):
                bad.append(f"PR {pr['number']}: branch'te ya da açıklamada correlation ID yok")
            merge = self.gh.get(f"{self.api}/commits/{pr['merge_commit_sha']}")
            commits = [c for c in self.gh.paginate(f"{self.api}/pulls/{pr['number']}/commits") if len(c["parents"]) < 2] + [merge]
            miss = [c["sha"][:7] for c in commits if wi.id not in TRAILER_WI.findall(c["commit"]["message"])]
            if miss:
                bad.append(f"PR {pr['number']}: trailer'sız commit'ler {miss}")
            if key == "spec_pr":
                ok = [v for v in self.gh.paginate(f"{self.api}/pulls/{pr['number']}/reviews") if v["state"] == "APPROVED" and v["commit_id"] == pr["head"]["sha"]
                      and "product" in self.policy.human_roles(user_id=v["user"]["id"], decides_only=True)]
                if not ok:
                    bad.append("head SHA'da product rolünün Approve'u yok")
                if self.pending_reset(merge["parents"][0]["sha"]):
                    bad.append("koşu sıfırlanmış fixture'da başlamamış")
            if key == "work_pr":
                runs = self.gh.get(f"{self.api}/actions/runs", params={"head_sha": merge["sha"]})["workflow_runs"]
                if not any(x["name"] == "deploy" and x["conclusion"] == "success" for x in runs):
                    bad.append("merge commit'inin başarılı deploy koşusu yok")
        return bad

    def runs(self) -> list[dict]:
        return [self.evaluate(i) for i in self.issues()]

    # --- adımlar -----------------------------------------------------------------------------
    def reset(self) -> None:
        main = self.gh.get(f"{self.api}/branches/main")["commit"]["sha"]
        entries = self.pending_reset(main)
        if not entries:
            return
        branch = f"v9-reset-{main[:7]}"
        prs = self.gh.get(f"{self.api}/pulls", params={"state": "open", "head": f"{self.full.split('/')[0]}:{branch}"})
        if prs:
            pr = prs[0]
        else:
            base_tree = self.gh.get(f"{self.api}/git/commits/{main}")["tree"]["sha"]
            tree = self.gh.post(f"{self.api}/git/trees", {"base_tree": base_tree, "tree": entries})["sha"]
            commit = self.gh.post(f"{self.api}/git/commits", {"message": f"V9: fixture başlangıç hâline sıfırlandı ({self.ref['baseline']})", "tree": tree, "parents": [main]})["sha"]
            try:
                self.gh.post(f"{self.api}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit})
            except GitHubError as e:
                if e.status != 422:   # önceki denemeden kalan branch: aynı main'den üretilmiş aynı içerik
                    raise
            pr = self.gh.post(f"{self.api}/pulls", {"title": "V9: fixture'ı başlangıç hâline sıfırla", "head": branch, "base": "main",
                                                    "body": f"V9 koşusundan önce fixture `{self.ref['baseline']}` commit'indeki ürün içeriğine döner: "
                                                            + ", ".join(f"`{p}`" for p in self.ref["reset"]) + ". Öteki yollar değişmez.\n\n"
                                                            "PR'ı `factory-policy`, `drills/v9.py` açtı. Geri alma yolu: bu PR'ın revert'i.\n"})
        print(f"sıfırlama PR'ı: {pr['html_url']} ({len(entries)} dosya)", flush=True)
        sha, deadline = pr["head"]["sha"], time.time() + 1800
        while True:
            time.sleep(POLL)
            gate = next((s["state"] for s in self.gh.paginate(f"{self.api}/commits/{sha}/statuses") if s["context"] == "gate-policy"), None)
            ci = next((c["conclusion"] for c in self.gh.get(f"{self.api}/commits/{sha}/check-runs", params={"check_name": "ci"})["check_runs"]), None)
            if gate == "failure" or ci not in (None, "success"):
                raise SystemExit(f"BAŞARISIZ: sıfırlama PR'ı kontrolleri geçemedi (gate-policy={gate}, ci={ci})")
            if gate == "success" and ci == "success":
                break
            if time.time() > deadline:
                raise SystemExit(f"BAŞARISIZ: sıfırlama PR'ının kontrolleri 30 dakikada gelmedi (gate-policy={gate}, ci={ci}); orchestrator çalışıyor mu?")
        self.gh.put(f"{self.api}/pulls/{pr['number']}/merge", {"merge_method": "merge", "sha": sha})
        self.gh.delete(f"{self.api}/git/refs/heads/{branch}")
        if self.pending_reset(self.gh.get(f"{self.api}/branches/main")["commit"]["sha"]):
            raise SystemExit("BAŞARISIZ: merge'den sonra main başlangıç hâlinde değil")
        print("fixture sıfırlandı", flush=True)

    def run(self, restart: bool) -> int:
        told: dict[int, str] = {}
        while True:
            try:
                runs = self.runs()
                last = runs[-1] if runs else None
                n = streak([r["ok"] for r in runs])
                if last and last["ok"] is None:
                    wi = last["wi"]
                    now = f"{wi.state}/{wi.step}" if wi else "bekliyor"
                    if told.get(last["issue"]) != now:
                        told[last["issue"]] = now
                        if now == "spec/":
                            print(f"ONAY BEKLİYOR (koşu {n + 1}/{self.ref['runs']}): https://github.com/{self.full}/pull/{wi.data['spec_pr']}", flush=True)
                        else:
                            print(f"koşu {n + 1}/{self.ref['runs']}, issue {last['issue']}: {now}", flush=True)
                    time.sleep(POLL)
                    continue
                if last and not last["ok"] and not restart:
                    print(f"BAŞARISIZ: issue {last['issue']}: {'; '.join(last['problems'])}", flush=True)
                    return 1
                if last and last["ok"]:
                    print(f"koşu {n}/{self.ref['runs']} geçti: issue {last['issue']}, {last['m']['minutes']} dk, {last['m']['cost']:.2f} USD", flush=True)
                if n >= self.ref["runs"]:
                    print("V9 TAMAM\n\n" + self.table(runs), flush=True)
                    return 0
                if active := self.store.all(active_only=True):
                    print(f"BAŞARISIZ: süren başka iş var: {active}", flush=True)
                    return 1
                self.reset()
                issue = self.gh.post(f"{self.api}/issues", {"title": self.ref["issue"]["title"], "body": self.ref["issue"]["body"], "labels": ["intent"]})
                restart = False
                print(f"koşu {n + 1}/{self.ref['runs']} başladı: {issue['html_url']}", flush=True)
                time.sleep(POLL * 2)   # yeni issue listede birkaç saniye geç görünür
            except (OSError, GitHubError, sqlite3.OperationalError) as e:
                print(f"geçici hata, yeniden denenecek: {type(e).__name__}: {e}"[:300], flush=True)
                time.sleep(60)

    def table(self, runs: list[dict]) -> str:
        lines = ["| Koşu | Issue | PR'lar (spec, iş, archive) | Süre (dk) | USD | Holdout | Sonuç |", "| --: | --: | :-- | --: | --: | :-- | :-- |"]
        for i, r in enumerate(runs, 1):
            d, m = (r["wi"].data if r["wi"] else {}), r["m"] or {}
            res = "sürüyor" if r["ok"] is None else "geçti" if r["ok"] else "kaldı: " + "; ".join(r["problems"])
            lines.append(f"| {i} | {r['issue']} | {', '.join(str(d.get(k, '—')) for k in ('spec_pr', 'work_pr', 'archive_pr'))} | {m.get('minutes') or '—'} | {m.get('cost', 0):.2f} | {m.get('holdout') or '—'} | {res} |")
        return "\n".join(lines + ["", f"Üst üste başarılı: {streak([r['ok'] for r in runs])}/{self.ref['runs']}"])


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--restart", action="store_true", help="son koşu başarısızsa sayımı sıfırdan başlat")
    a = ap.parse_args()
    v = V9()
    if a.cmd == "status":
        print(v.table(v.runs()))
        return 0
    return v.run(a.restart)


if __name__ == "__main__":
    sys.exit(main())
