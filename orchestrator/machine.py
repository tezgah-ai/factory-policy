"""Orchestrator: work item state machine'i (çatı belge; tek repolu işler ve PR set'ler).

  intent → spec → tests_red → build → verify → merged_test → deployed_test    (+ parked, cancelled)

Orchestrator GitHub'ı poll eder; her `tick` her iş için en çok bir adım atar. İş akışı mantığı buradadır;
rol, izin, sınır ve mod kararları factory-policy verisinden okunur. Her transition audit log'a yazılır.

PR set (multi-repo): onaylı change'in repoları merge order'la `wi.data["pr_set"]`'te durur; hub en sondadır. Hub'ın PR'ı
`work_pr`, `work_head` ve `merge_sha` alanlarında, service repo'larınınki `prs[<repo>]` altındadır. Bir yazma turunda sırası
gelen repolar `todo` listesindedir ve bir tick'te bir session koşar. Acceptance hub'da birleşik preview'a karşı koşar
(`acceptance` workflow'u); sonucu orchestrator PR set'in her PR'ına yazar.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import yaml

from checks import factory_yaml, tests_red
from checks.ci_runner import failed_tests
from checks.common.delta import Effect, independent, side_by_side, spec_effect
from checks.common.github import GitHub, GitHubError
from checks.common.identity import Identity
from checks.common.paths import matches
from checks.common.policy import Policy
from checks.common.spec import BRANCH, Change, find_change_by_work_item, is_multi_repo, list_changes, pr_set
from checks.gate_policy import kill_switch_on

from . import chain, container, dependencies, evidence, findings, interactions, merges, monitor, revert, sessions, stack
from .board import Board
from .evidence import Evidence
from .gitops import Repo
from .holdout import broken_setup
from .records import Records, job_dir
from .signals import DEPENDS, Signals, waited
from .store import Store, WorkItem, broken

MARK = "<!-- factory:orchestrator -->"
VIA = re.compile(r"<!-- factory:via ([\w.-]{1,40}) -->")   # onayı insanın hesabıyla bir araç verdiyse review'da bu işaret olur
ASKED = "❓ **Intent agent'ın soruları var.**"
SEVERITY = ["low", "medium", "high", "critical"]


FLAKY_HEAD = "Aralıklı düşen test: "


def flaky_text(rows: list[dict]) -> str:
    """Aralıklı düşen testin tekrar sayısı, düşen ve geçen denemenin izi; agent nedeni tahmin etmesin diye (conduit-hub#203)."""
    out = []
    for r in rows:
        out.append(f"\n\n### {FLAKY_HEAD}`{r['test']}`\n\nAynı commit'te {r['runs']} denemenin {r['failed']} tanesinde düştü.")
        for key, title in (("failing", "Düşen deneme"), ("passing", "Geçen deneme")):
            if t := r.get(key):
                lines = [*t.get("trace", []), *(f"API {c.get('method')} {c.get('path')} -> {c.get('status')}" for c in t.get("calls", []))]
                out.append(f"\n\n{title}:\n\n```\n" + ("\n".join(lines) or "(istek kaydı yok)").replace("```", "'''") + "\n```")
    if out:
        out.append("\n\nİki denemeyi karşılaştır. Nedeni izle destekle; izde görünmeyen bir ağ ya da environment hatasını neden sayma. Cevaplar aynıysa neden, üründe ya da testte zamana bağlı bir durumdur.")
    return "".join(out)


def request_text(req: dict) -> str:
    """Agent'ın durma talebi, insanın okuyacağı biçimde: sorular tam yazılır, yoksa insan ne yapacağını bilemez (conduit-hub#245)."""
    out = str(req.get("reason") or req.get("summary") or "(neden yazılmadı)")[:3000]
    if req.get("path"):
        out += f"\n\nDosya: `{req['path']}`"
    asks = [str(q) for q in req.get("questions") or []]
    return out + ("\n\n**Senden beklenen:**\n\n" + "\n\n".join(q[:4000] for q in asks) if asks else "")


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class Orchestrator:
    def __init__(self, home: Path, policy: Policy | None = None, gh: GitHub | None = None):
        self.home = Path(home)
        self.policy = policy or Policy()
        self.store = Store(self.home)
        self.org = self.policy.projects["org"]
        self._apps = None
        # Orchestrator'ın kendi kimliği: kendi App'i (identity.yaml, orchestrator_identity: app) ya da operator token'ı.
        self.as_app = gh is None and self.policy.identity.get("mode") == "apps" and self.policy.identity.get("orchestrator_identity") == "app"
        self.gh = gh or (GitHub(lambda: self.apps.org_token("orchestrator", self.org)) if self.as_app else GitHub())
        self._repos: dict[str, Repo] = {}
        self._kill: tuple[float, bool] = (0.0, True)
        self.records = Records(self)
        self.evidence = Evidence(self)
        self.board = Board(self)
        self.signals = Signals(self)
        self._untracked_gate: dict[str, float] = {}   # head SHA -> gate-policy'nin istendiği an
        self._foreign: set[int] = set()
        self._discover_error = ""
        self._project_error: dict[str, str] = {}
        self._runner_down = False
        self._runner_since, self._runner_starting, self._runner_next = "", False, 0.0   # kapalı kaldığı an; başlatma denemesi
        self._runner_retry = 0.0
        self._limit_until = 0.0         # hesabın kullanım sınırı dolu: bu ana kadar session açılmaz
        self.draining = False   # güncelleme için duruluyor: yeni session başlatılmaz (`drain`)
        # İşler yan yana ilerler: kararlar ve veritabanı yalnızca sırayı tutan thread'indir; agent, GitHub ya da git ağı beklenirken
        # sıra bırakılır. Kontrol ile sonucu bölünmemesi gereken yerler (merge) `exclusive` içindedir.
        self.turn = threading.Lock()
        self._mine = threading.local()
        self._slots = threading.Semaphore(self.policy.limits["session"].get("total", 1))
        self._calls = threading.Semaphore(self.policy.limits["orchestrator"].get("github_parallel", 4))
        self.gh.around = self.network
        self._running: dict[str, threading.Thread] = {}
        self.policy_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.policy.root, capture_output=True, text=True).stdout.strip()
        self.store.policy_sha = self.policy_sha or None

    # --- yardımcılar ---------------------------------------------------------------------
    def repo(self, full: str) -> Repo:
        if full not in self._repos:
            self._repos[full] = Repo(full, self.home, lambda: self.gh.token)
            self._repos[full].around = self.git_wait
        return self._repos[full]

    def kill_switch(self) -> bool:
        lim = self.policy.limits["orchestrator"]
        if time.time() - self._kill[0] > lim["kill_switch_cache_seconds"]:
            try:
                val = self.gh.get(f"orgs/{self.org}/actions/variables/{lim['kill_switch_variable']}")["value"]
            except Exception:
                val = None  # okunamayan değer açık sayılır (G6)
            on = kill_switch_on(val)
            last = self.store.last_event("kill_switch")
            prev = last["detail"].get("on") if last else None
            if prev != on:   # yalnızca değişiklik yazılır: son kaydın zamanı switch'in son değiştiği andır
                self.store.audit(None, "orchestrator", "kill_switch", {"on": on, "value": val})
                if prev is not None and on:
                    self.regate_open_prs("kill switch açıldı")
                if not on:
                    self._untracked_gate.clear()
            self._kill = (time.time(), on)
        return self._kill[1]

    def kill_off_at(self) -> str:
        """Kill switch'in en son kapandığı an (ISO); açıkken ya da kayıt yoksa ''."""
        last = self.store.last_event("kill_switch")
        return last["ts"] if last and last["detail"].get("on") is False else ""

    def stale_after_kill(self, st: dict | None) -> bool:
        """Sonuç başarısız ve kill switch kapanmadan önce yazılmış: switch yüzünden başarısız olmuş olabilir, yenilenir."""
        off = self.kill_off_at()
        return bool(st and off and st.get("state") != "success" and st.get("created_at") and ts(st["created_at"]) < ts(off))

    def regate_open_prs(self, reason: str) -> int:
        """Bütün açık PR'larda gate-policy'yi yeniden ister. Kill switch açılınca çağrılır: check'i önceden geçmiş PR'ın
        sonucu da başarısıza döner ve required check merge'ü tutar (M4)."""
        n = 0
        for _, full in self.project_repos():
            try:
                prs = list(self.gh.paginate(f"repos/{full}/pulls", params={"state": "open"}))
            except GitHubError as e:
                self.store.audit(None, "orchestrator", "error", {"where": "regate_open_prs", "repo": full, "error": str(e)[:200]})
                continue
            for pr in prs:
                try:
                    self.gh.post(f"repos/{full}/actions/workflows/factory-checks.yml/dispatches", {"ref": "main", "inputs": {"pr": str(pr["number"])}})
                    n += 1
                except GitHubError as e:
                    self.store.audit(None, "orchestrator", "error", {"where": "regate_open_prs", "pr": pr["number"], "error": str(e)[:200]})
        self.store.audit(None, "orchestrator", "gate_policy.redispatched", {"reason": reason, "prs": n})
        return n

    def role_token(self, role: str, repo: str) -> str | None:
        """apps modunda rolün App token'ı; bootstrap modunda None (operator token'ı kullanılır)."""
        if self.policy.identity.get("mode") != "apps":
            return None
        return self.apps.token(role, repo)

    @property
    def apps(self):
        if self._apps is None:
            from .apptoken import AppTokens
            self._apps = AppTokens(self.policy, self.home)
        return self._apps

    def role_gh(self, role: str, repo: str) -> GitHub:
        """Rolün kimliğiyle GitHub istemcisi (apps modu); bootstrap modunda operator istemcisi. PR'ı rolün App'i açar (F3):
        operator hesabı kendi açmadığı spec PR'ına Approve verebilir."""
        tok = self.role_token(role, repo)
        return self.client(tok) if tok else self.gh

    def client(self, token: str) -> GitHub:
        gh = GitHub(token)
        gh.around = self.network
        return gh

    def comment(self, repo: str, number: int, body: str) -> None:
        self.gh.post(f"repos/{repo}/issues/{number}/comments", {"body": f"{MARK}\n{body}"})

    def label(self, repo: str, number: int, add: list[str] = (), remove: list[str] = ()) -> None:
        if add:
            self.gh.post(f"repos/{repo}/issues/{number}/labels", {"labels": list(add)})
        for name in remove:
            try:
                self.gh.delete(f"repos/{repo}/issues/{number}/labels/{name}")
            except GitHubError:
                pass

    def intervention(self, wi: WorkItem, kind: str, user: dict | None, at: str = "") -> None:
        """Nokta 1 onayı dışındaki insan adımı: kimin yaptığı audit log'a yazılır."""
        self.store.audit(wi.id, self.actor(user), "intervention", {"kind": kind, "at": at})

    def actor(self, user: dict | None) -> str:
        """Audit log'daki kimlik: `human:`, insanın adına çalışan araç için `delegate:`, başka App için `bot:`."""
        user = user or {}
        kind = "delegate" if self.policy.delegate(user.get("id")) else "bot" if user.get("type") == "Bot" else "human"
        return f"{kind}:{user.get('login') or 'bilinmiyor'}"

    def label_event(self, wi: WorkItem, name: str) -> dict:
        """Label'ı en son ekleyen GitHub event'i. Okunamazsa boş döner: kayıt eksik kalır, iş durmaz."""
        try:
            events = self.gh.paginate(f"repos/{wi.repo}/issues/{wi.issue}/events")
        except GitHubError:
            return {}
        return next((e for e in reversed(events) if e.get("event") == "labeled" and (e.get("label") or {}).get("name") == name), {})

    def status(self, repo: str, sha: str, context: str) -> dict | None:
        """En yeni status. gate-policy'nin sonucunu yalnızca GitHub Actions yazabilir: `statuses: write` taşıyan bir rol App'inin yazdığı sayılmaz."""
        only_actions = self.as_app and context == self.policy.identity["status_contexts"]["gate_policy"]
        for s in self.gh.paginate(f"repos/{repo}/commits/{sha}/statuses"):
            if s["context"] == context:
                if not only_actions or Identity(self.policy).is_actions(s.get("creator")):
                    return s
                if s["id"] not in self._foreign:   # bir kez yazılır
                    self._foreign.add(s["id"])
                    self.store.audit(None, "orchestrator", "gate.foreign", {"repo": repo, "sha": sha, "by": (s.get("creator") or {}).get("login"), "state": s["state"]})
        return None

    def set_status(self, repo: str, sha: str, context: str, ok: bool, description: str, role: str | None = None) -> None:
        tok = self.role_token(role, repo) if role else None   # verdict'i rolün kendi kimliği yazar (apps modu)
        (self.client(tok) if tok else self.gh).post(f"repos/{repo}/statuses/{sha}", {"state": "success" if ok else "failure", "context": context, "description": description[:140]})

    def ci_run(self, repo: str, sha: str, workflow: str = "ci") -> dict | None:
        runs = self.gh.get(f"repos/{repo}/actions/runs", params={"head_sha": sha, "per_page": 50})["workflow_runs"]
        runs = [r for r in runs if r["name"] == workflow]
        return max(runs, key=lambda r: r["run_number"] * 100 + r["run_attempt"]) if runs else None

    def reports(self, repo: str, run_id: int, dest: Path, name: str = "factory-reports") -> bool:
        arts = self.gh.get(f"repos/{repo}/actions/runs/{run_id}/artifacts")["artifacts"]
        art = next((a for a in arts if a["name"] == name), None)
        if not art:
            return False

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        req = urllib.request.Request(art["archive_download_url"], headers={"Authorization": f"Bearer {self.gh.token}", "User-Agent": "factory-policy"})
        with self.network():
            try:
                urllib.request.build_opener(NoRedirect).open(req, timeout=60)
                return False
            except urllib.error.HTTPError as e:
                loc = e.headers.get("Location")
                if e.code not in (301, 302, 303, 307) or not loc:
                    return False
            with urllib.request.urlopen(loc, timeout=120) as r:  # imzalı URL; Authorization gönderilmez
                data = r.read()
        zipfile.ZipFile(io.BytesIO(data)).extractall(dest)
        return True

    def dispatch_gate(self, wi: WorkItem, pr: int, full: str | None = None) -> None:
        asked = datetime.now(timezone.utc).isoformat()   # çağrıdan önce: geç dönen çağrının sonucu eski sayılmaz (conduit-hub#710, bilgisayar uykudaydı)
        self.gh.post(f"repos/{full or wi.repo}/actions/workflows/factory-checks.yml/dispatches", {"ref": "main", "inputs": {"pr": str(pr)}})
        wi.data["gate_dispatched"] = asked
        wi.data.setdefault("gate_at", {})[f"{full or wi.repo}#{pr}"] = wi.data["gate_dispatched"]
        self.store.audit(wi.id, "orchestrator", "gate_policy.dispatched", {"pr": pr} | ({"repo": full} if full and full != wi.repo else {}))

    def gate_ok(self, wi: WorkItem, sha: str, pr: int | None = None, full: str | None = None) -> bool | None:
        """Dispatch'ten sonra yazılmış gate-policy sonucu. None: henüz yok."""
        st = self.status(full or wi.repo, sha, self.policy.identity["status_contexts"]["gate_policy"])
        since = wi.data.get("gate_at", {}).get(f"{full or wi.repo}#{pr}") or wi.data.get("gate_dispatched")   # PR set'te her PR'ın isteği ayrıdır
        if st is None or (since and ts(st["created_at"]) < ts(since).replace(microsecond=0)):
            return None
        if pr and self.stale_after_kill(st):   # kill switch açıkken yazılmış başarısız sonuç kendiliğinden yenilenir
            self.dispatch_gate(wi, pr, full)
            self.store.save(wi)
            return None
        return st["state"] == "success"

    def checks_green(self, repo: str, sha: str) -> bool | None:
        run = self.ci_run(repo, sha)
        if run is None or run["status"] != "completed":
            return None
        return run["conclusion"] == "success"

    def rerun_ci(self, wi: WorkItem, full: str, sha: str) -> bool:
        """Beklenmedik biçimde kırmızı olan `ci`'ı aynı commit'te bir kez yeniden koşar: spec ve arşiv PR'ı ürünü değiştirmez, hata çoğunlukla
        dış servistendir (Docker Hub 502, conduit-hub#127). True: istendi, sonuç beklenir."""
        run = self.ci_run(full, sha)
        attempt, done = f"{run['id']}/{run.get('run_attempt', 1)}" if run else "", wi.data.setdefault("ci_reruns", [])
        if attempt in done:   # istendi, GitHub koşuyu henüz yeniden başlatmadı
            return True
        if not run or run["conclusion"] in (None, "success") or len(done) >= self.policy.limits["orchestrator"]["ci_reruns"]:
            return False
        done.append(attempt)
        self.gh.post(f"repos/{full}/actions/runs/{run['id']}/rerun-failed-jobs")
        self.store.audit(wi.id, "orchestrator", "ci.rerun", {"repo": full, "sha": sha, "run": run["id"], "attempt": run.get("run_attempt", 1)})
        self.store.save(wi)
        return True

    def merge(self, wi: WorkItem, pr: int, title: str, head: str, kind: str = "work", full: str | None = None) -> str | None:
        """Merge'ü hiçbir agent rolünün kullanmadığı bir kimlik yapar (identity.yaml, `merge_identity`): yazan merge etmez. Orchestrator'ın App'i
        `contents:write` taşımaz. Yalnızca kontrol edilen commit (`head`) merge olur; arada branch değiştiyse GitHub reddeder.
        kind: spec | work | archive. Satır, dayandığı kayıtları (`basis`) ve gate-policy sonucunu taşır."""
        if self.kill_switch():
            return None
        full = full or wi.repo
        role = self.policy.identity.get("merge_identity", "archive")
        gh = self.role_gh(role, full)
        try:
            r = gh.put(f"repos/{full}/pulls/{pr}/merge", {"merge_method": "merge", "sha": head, "commit_title": f"{title} (#{pr})",
                                                                  "commit_message": f"Factory-Work-Item: {wi.id}"})
        except GitHubError as e:
            self.store.audit(wi.id, "orchestrator", "merge.refused", {"repo": full, "pr": pr, "error": str(e)[:300]})
            n = wi.data["merge_refused"] = wi.data.get("merge_refused", 0) + 1
            if n >= self.policy.limits["orchestrator"]["merge_refusals"]:
                self.park(wi, f"GitHub {full} reposundaki #{pr} PR'ının merge'ünü {n} kez reddetti: {str(e)[:300]}\n\n"
                              "Conflict varsa PR'da çözüp PR'ı kendiniz merge edin, sonra `resume` verin; iş merge edilmiş PR'dan sürer.", resume_at=wi.step)
            else:
                self.store.save(wi)
            return None
        wi.data.pop("merge_refused", None)
        self.store.audit(wi.id, "orchestrator", "pr.merged", {"repo": full, "pr": pr, "sha": r["sha"]} | self.merge_basis(wi, kind, full, head, role))
        self.observed(wi, full, pr)
        try:
            ref = self.gh.get(f"repos/{full}/pulls/{pr}")["head"]["ref"]
            gh.delete(f"repos/{full}/git/refs/heads/{ref}")
        except GitHubError:
            pass
        return r["sha"]

    def merge_basis(self, wi: WorkItem, kind: str, full: str, head: str, role: str) -> dict:
        """Merge satırının dayanakları. PR merge olmuştur: okunamayan bilgi eksik kalır, zincir denetimi onu gösterir."""
        out = {"kind": kind, "head": head, "by": self.policy.role(role).get("actor") if self.policy.identity.get("mode") == "apps" else "operator"}
        try:
            out["basis"] = chain.basis(self.store.audit_rows(wi.id, 1_000_000), kind, full, head, wi.repo)
            st = self.status(full, head, self.policy.identity["status_contexts"]["gate_policy"]) or {}
            out["gate"] = {"state": st.get("state"), "by": (st.get("creator") or {}).get("login"), "at": st.get("created_at"), "url": st.get("target_url")}
            out["factory_yaml"] = self.repo(wi.repo).sha("origin/main:factory.yaml")
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"[:200]
        return out

    def check_chain(self, wi: WorkItem) -> None:
        """Biten işin karar zinciri tam mı: sonuç audit log'a yazılır, eksik varsa uyarı çıkar (`signals`, chain_gap). İşi tutmaz."""
        try:
            gaps = chain.check(self.store.audit_rows(wi.id, 1_000_000), wi, self.approvers()) + [f"hash zinciri: {x}" for x in broken(self.store.db)[:5]]
            self.store.audit(wi.id, "orchestrator", "chain.checked", {"ok": not gaps, "gaps": gaps[:20]})
        except Exception as e:
            self.store.audit(wi.id, "orchestrator", "error", {"where": "check_chain", "error": f"{type(e).__name__}: {e}"[:300]})

    def approvers(self) -> set[str]:
        humans = self.policy.humans
        return {m["login"] for m in humans["roles"]["product"]["members"] if m.get("decides")} | {
            d["login"] for d in humans.get("delegates") or [] if d["decides"] and "product" in d["roles"]}

    def merged_elsewhere(self, wi: WorkItem, pr: int, full: str | None = None) -> str | None:
        """PR merge olmuşsa merge commit'inin SHA'sı; değilse ya da okunamadıysa None."""
        try:
            data = self.gh.get(f"repos/{full or wi.repo}/pulls/{pr}")
        except Exception:
            return None
        return data.get("merge_commit_sha") if data.get("merged") else None

    # --- PR set ----------------------------------------------------------------------------
    def pr_set(self, wi: WorkItem) -> list[str]:
        """PR set'in repoları (owner/name), merge order'la. Tek repolu işte yalnızca hub."""
        return wi.data.get("pr_set") or [wi.repo]

    def multi(self, wi: WorkItem) -> bool:
        """Projenin birden çok reposu var: acceptance birleşik preview'da koşar (PR set tek repolu olsa da)."""
        return bool(wi.data.get("multi"))

    def pr_field(self, wi: WorkItem, full: str, field: str):
        """field: work_pr | work_head | merge_sha | ci_audited"""
        return (wi.data if full == wi.repo else wi.data.get("prs", {}).get(full, {})).get(field)

    def set_pr_field(self, wi: WorkItem, full: str, field: str, value) -> None:
        (wi.data if full == wi.repo else wi.data.setdefault("prs", {}).setdefault(full, {}))[field] = value

    def pr_ref(self, wi: WorkItem, full: str) -> str:
        return ("" if full == wi.repo else full) + f"#{self.pr_field(wi, full, 'work_pr')}"

    def pr_refs(self, wi: WorkItem) -> str:
        return ", ".join(self.pr_ref(wi, r) for r in self.pr_set(wi))

    def targets(self, wi: WorkItem, paths: list[str]) -> list[str]:
        """Bulguların yolları -> düzeltilecek repolar. Service repo'sunun yolu `context/<repo>/`, `<repo>/` ya da `<repo>:` ile başlar."""
        hit = set()
        for p in paths:
            p = p.removeprefix("context/")
            hit.add(next((r for r in self.pr_set(wi) if r != wi.repo and p.startswith((r.split("/")[1] + "/", r.split("/")[1] + ":"))), wi.repo))
        return [r for r in self.pr_set(wi) if r in hit]

    def start_pr_set(self, wi: WorkItem, ch: Change, fy: dict) -> None:
        """PR set onaylı change'den bir kez okunur."""
        if "pr_set" in wi.data:
            return
        wi.data["multi"] = is_multi_repo(fy)
        order = pr_set(ch, fy) if wi.data["multi"] else [wi.repo.split("/")[1]]
        wi.data["pr_set"] = [wi.repo if r == fy.get("spec_home") or len(order) == 1 else f"{self.org}/{r}" for r in order]
        # kod yazılacak repolar: görevi olanlar; hub'da servis yoksa orada kod da yoktur
        tasks = ch.tasks_by_repo() if wi.data["multi"] else {}
        wi.data["code_repos"] = [f for f, r in zip(wi.data["pr_set"], order) if not wi.data["multi"] or (tasks.get(r) and factory_yaml.services_of(fy, r))]
        if wi.data["multi"]:
            self.store.audit(wi.id, "orchestrator", "pr_set.created", {"repos": wi.data["pr_set"], "code_repos": wi.data["code_repos"]})

    def multi_args(self, wi: WorkItem, role: str, full: str) -> dict:
        """Multi-repo'da session'a verilen ek argümanlar; tek repoda boştur."""
        if not self.multi(wi):
            return {}
        ctx = []
        rules = self.policy.ownership["context"]
        narrow = role in ("test-writer", "coder")   # yazan roller ötekilerin yalnızca interface ve contract dosyalarını okur
        for r in dict.fromkeys(self.pr_set(wi) + [f for n, f in self.project_repos() if n == wi.project]):
            if r != full:
                paths = rules["hub" if r == wi.repo else "service"] if narrow else None
                ctx.append(sessions.Context(r.split("/")[1], self.repo(r), paths))
        return {"target": full, "context": ctx}

    def effect(self, wi: WorkItem, ref: str = "origin/main") -> Effect:
        """Change'in main'deki spec'e etkisi. `ref`: change'in durduğu yer (onaydan önce spec branch'i)."""
        base, ch = self.change(wi)
        head = base
        try:
            if ref != "origin/main":
                head, ch = self.change(wi, ref)
            return spec_effect(base, ch)
        finally:
            for d in {base, head}:
                shutil.rmtree(d, ignore_errors=True)

    def behavior_note(self, wi: WorkItem) -> str:
        """Görev metnine eklenen davranış değişikliği listesi; iş mevcut davranışı değiştirmiyorsa boştur."""
        e = self.effect(wi)
        if not e.changes_behavior and not e.carried:
            return ""
        row = lambda ids: ", ".join(f"`{i}`" for i in ids) or "yok"  # noqa: E731
        return ("\n## Bu iş mevcut davranışı değiştiriyor\n\nDelta'daki `MODIFIED` bloğu gereksinimin tamamını taşır; hepsi bu işin konusu değildir.\n\n"
                f"- Yeni acceptance example: {row(e.added)}\n- Metni değişen: {row(e.modified)}\n- Kaldırılan: {row(e.removed)}\n"
                f"- Değişmeden taşınan (testi ve davranışı aynı kalır): {row(e.carried)}\n\n{side_by_side(e)}\n")

    def show_behavior(self, wi: WorkItem) -> str:
        """Onaydan önce eski ve yeni acceptance example'leri spec PR'ına yan yana yazar (CUJ F1-4). Onay isteğine eklenecek uyarıyı döndürür."""
        try:
            self.repo(wi.repo).sync()
            e = self.effect(wi, f"origin/wi/{wi.id}/spec")
            if not e.changes_behavior:
                return ""
            self.comment(wi.repo, wi.data["spec_pr"], "### 🔁 Bu iş mevcut davranışı değiştiriyor\n\nTablo spec'ten üretildi; onay bu değişiklikleri de kapsar.\n\n" + side_by_side(e))
            self.store.audit(wi.id, "orchestrator", "behavior.shown", {"pr": wi.data["spec_pr"], "sha": wi.data["spec_head"], "modified": e.modified, "removed": e.removed,
                                                                      "statements": [n for n, _, _ in e.statements]})
            return (f"\n- 🔁 **Mevcut davranışı değiştirir:** {len(e.modified)} acceptance example değişiyor, {len(e.removed)} tanesi kalkıyor"
                    + (f", {len(e.statements)} gereksinimin cümlesi değişiyor" if e.statements else "") + ". Eski ve yeni metin PR'da yan yana.")
        except Exception as x:   # iş durmaz; onaylayan uyarıyı görür
            self.store.audit(wi.id, "orchestrator", "error", {"where": "show_behavior", "error": f"{type(x).__name__}: {x}"[:300]})
            return "\n- ⚠️ Davranış değişikliği tablosu üretilemedi; PR'daki \"Davranış değişiklikleri\" bölümüne bakın."

    def since_approval(self, wi: WorkItem) -> str:
        """Daha önce onaylanmış spec yeniden onaya geliyorsa yalnızca son onaydan beri değişen satırlar; ilk onayda boş."""
        old = wi.data.get("approved_sha")
        if not old or old == wi.data["spec_head"]:
            return ""
        try:
            out = self.repo(wi.repo).git("diff", "-U0", old, wi.data["spec_head"], "--", f"openspec/changes/{wi.data['change_id']}/specs", f"openspec/changes/{wi.data['change_id']}/intent.yaml")
        except Exception:   # eski commit artık okunamıyorsa onay tam metinle yapılır
            return ""
        rows = [ln for ln in out.splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---") and ln[1:].strip()]
        if not rows:
            return "\n\n**Daha önce onayladınız.** O zamandan beri senaryolar ve gereksinimler değişmedi; yalnızca açıklama metinleri güncellendi."
        text = "\n".join(rows)
        return (f"\n\n**Daha önce onayladınız.** Son onayınızdan beri değişen {len(rows)} satır:\n\n<details><summary>Farkı göster</summary>\n\n````diff\n"
                + text[:12000] + ("\n... (devamı PR'da)" if len(text) > 12000 else "") + "\n````\n\n</details>")

    def stale_spec(self, wi: WorkItem, repo: Repo) -> bool:
        """Spec branch'i açıldıktan sonra main'deki `openspec/specs/` değişmiş mi?"""
        branch = f"wi/{wi.id}/spec"
        return repo.has_branch(branch) and bool(repo.git("diff", "--name-only", f"origin/{branch}", "origin/main", "--", "openspec/specs").strip())

    def rules_changed(self, wi: WorkItem, repo: Repo) -> bool:
        """Spec yazıldıktan sonra bu change'in dokunduğu capability'lerde mevcut bir cümle değişti ya da kalktı mı? Yalnızca ekleme onayı bozmaz."""
        ref, change = f"origin/wi/{wi.id}/spec", f"openspec/changes/{wi.data.get('change_id')}/specs/"
        caps = sorted({f[len(change):].split("/")[0] for f in repo.files(ref) if f.startswith(change)})
        if not caps:
            return False
        base = repo.git("merge-base", ref, "origin/main").strip()
        out = repo.git("diff", "-U0", base, "origin/main", "--", *[f"openspec/specs/{c}" for c in caps])
        return any(ln.startswith("-") and not ln.startswith("---") and ln[1:].strip() for ln in out.splitlines())

    def observed(self, wi: WorkItem, full: str, pr: int) -> None:
        """Merge olan PR'daki observe gözlemlerini audit log'a yazar; seçili kurallarınkini issue'ya da bildirir. İşi tutmaz."""
        try:
            rows = re.findall(r"^\| 👁️ \| `([^`]+)` \| (.*?) \| ([^|]*)\|$", self.gate_comment(full, pr), re.M)
            if not rows:
                return
            self.store.audit(wi.id, "gate-policy", "rules.observed", {"repo": full, "pr": pr, "rules": dict(Counter(r for r, _, _ in rows)),
                                                                     "unlinked": sum("intent'e bağlı değil" in m for _, m, _ in rows)})
            told = [r for r in rows if r[0] in self.policy.limits["orchestrator"]["observe_to_issue"]]
            if told:
                self.comment(wi.repo, wi.issue, f"👁️ {full.split('/')[1]} reposunda merge edilen PR'da gözlem var (merge'ü tutmadı): {self.pr_ref(wi, full)}\n\n"
                             + "\n".join(f"- `{r}`: {m} {w}".rstrip() for r, m, w in told))
        except Exception as e:
            self.store.audit(wi.id, "orchestrator", "error", {"where": "observed", "error": f"{type(e).__name__}: {e}"[:300]})

    def multi_note(self, wi: WorkItem, ch: Change, full: str) -> str:
        """Görev metnine eklenen multi-repo açıklaması; tek repoda boştur."""
        if not self.multi(wi):
            return ""
        short, hub = full.split("/")[1], wi.repo.split("/")[1]
        nums = ch.tasks_by_repo().get(short, [])
        where = "`repo/openspec/`, `repo/acceptance/` ve `repo/factory.yaml`" if full == wi.repo else \
                f"`context/{hub}/openspec/changes/{ch.id}/`, `context/{hub}/acceptance/` ve `context/{hub}/factory.yaml`"
        return (f"\n## Multi-repo\n\nBu iş birden çok repoya dokunuyor: {', '.join('`' + r.split('/')[1] + '`' for r in self.pr_set(wi))} (merge order). "
                f"Bu session'ın reposu `{short}`: `repo/` odur ve yalnızca ona yazarsın. Öteki repolar `context/<repo>/` altında salt okunurdur; "
                f"dosya listesi `input/context-tree.txt`'tedir.\nOnaylı change ve kabul dosyaları: {where}. "
                f"`{short}` reposunun görevleri: {', '.join(nums) or 'yok'}.\n")

    def acceptance_run(self, wi: WorkItem, key: str) -> tuple[dict, Path] | None:
        """Birleşik preview koşusu: PR set'in güncel head'leriyle hub'ın `acceptance` workflow'unu ister, bitince sonucu
        her PR'ın head'ine `acceptance` status'ü olarak yazar. Head'ler değişirse yeni koşu istenir."""
        heads = {r: self.pr_field(wi, r, "work_head") for r in self.pr_set(wi)}
        extra = more["refs"] if (more := wi.data.get("stack_refs") or {}).get("head") == heads[wi.repo] else {}
        digest = hashlib.sha256(json.dumps(heads | extra, sort_keys=True).encode()).hexdigest()[:12]
        a = wi.data.get("acceptance") or {}
        wait = f"{key}:acceptance"
        if a.get("digest") != digest:
            n = wi.data["acceptance_n"] = wi.data.get("acceptance_n", 0) + 1
            run_key = f"{'red-' if wi.state == 'tests_red' else ''}{digest}-{n}"   # `red-`: hub'ın workflow'u ikinci koşuyu atlar
            refs = extra | {r.split("/")[1]: s for r, s in heads.items() if r != wi.repo}
            self.gh.post(f"repos/{wi.repo}/actions/workflows/acceptance.yml/dispatches",   # işin branch'inde koşar: agent kodu main'in cache'ine yazamaz
                         {"ref": f"wi/{wi.id}/work", "inputs": {"work_item": wi.id, "run_key": run_key, "sha": heads[wi.repo], "refs": json.dumps(refs)}})
            wi.data["acceptance"] = {"digest": digest, "run_key": run_key}
            wi.data.get("waits", {}).pop(wait, None)
            self.store.audit(wi.id, "orchestrator", "acceptance.dispatched", {"run_key": run_key, "heads": heads})
            self.store.save(wi)
            return None
        title = f"acceptance {wi.id} {a['run_key']}"
        runs = self.gh.get(f"repos/{wi.repo}/actions/runs", params={"event": "workflow_dispatch", "per_page": 50})["workflow_runs"]
        run = next((r for r in runs if r.get("display_title") == title), None)
        if run is None or run["status"] != "completed":
            if self.waited_too_long(wi, wait):
                self.park(wi, "birleşik preview'ın acceptance sonucu beklenen sürede gelmedi (hub'ın `acceptance` workflow'una bakın)", resume_at=wi.step)
            else:
                self.store.save(wi)
            return None
        dest = self.scratch("factory-acceptance-")
        self.reports(wi.repo, run["id"], dest)
        if run["conclusion"] != "success" and not self.preview_ran(dest) and wi.data.get("acceptance_env", {}).get("digest") != digest:
            wi.data["acceptance_env"] = {"digest": digest}   # testler hiç koşmadı: aynı head'lerle bir kez daha istenir
            wi.data.pop("acceptance")
            self.store.audit(wi.id, "orchestrator", "acceptance.rerun", {"run": run["id"], "reason": "preview ayağa kalkmadı ya da rapor yok"})
            self.store.save(wi)
            return None
        if not a.get("reported"):
            ok, flaky = run["conclusion"] == "success", []
            try:
                flaky = json.loads((dest / "ci-summary.json").read_text(encoding="utf-8")).get("acceptance", {}).get("flaky", [])
            except Exception:
                pass
            for r, sha in heads.items():
                if not self.pr_field(wi, r, "merge_sha"):
                    self.set_status(r, sha, self.policy.identity["status_contexts"]["acceptance"], ok, f"birleşik preview: {run['conclusion']} ({a['run_key']})")
            a["reported"] = True
            self.store.audit(wi.id, "orchestrator", "acceptance.result", {"heads": heads, "state": f"{wi.state}/{wi.step}", "conclusion": run["conclusion"], "flaky": flaky, "run": run["id"]})
            self.store.save(wi)
        return run, dest

    @staticmethod
    def preview_ran(reports: Path) -> bool:
        """Preview ayağa kalktı ve acceptance test'ler bir rapor yazdı mı."""
        try:
            return bool(json.loads((reports / "ci-summary.json").read_text(encoding="utf-8")).get("preview", {}).get("health")) and any(reports.glob("*.xml"))
        except (OSError, ValueError):
            return False

    def results(self, wi: WorkItem, key: str) -> dict[str, tuple[dict, Path]] | None:
        """PR set'in sonuçları: repo -> (koşu, raporlar). Multi-repo'da hub'ın sonucu birleşik acceptance koşusudur. Eksik varsa None."""
        if not self.multi(wi):
            got = self.ci_result(wi, wi.data["work_head"], key)
            return None if got is None else {wi.repo: got}
        acc = self.acceptance_run(wi, key)   # en uzun süren; bitmeden ötekilerin raporu indirilmez
        if acc is None:
            return None
        out = {}
        for r in self.pr_set(wi):
            if r != wi.repo:
                got = self.ci_result(wi, self.pr_field(wi, r, "work_head"), f"{key}:{r}", r)
                if got is None:
                    return None
                out[r] = got
        out[wi.repo] = acc
        return out

    def digest(self, wi: WorkItem, res: dict[str, tuple[dict, Path]], fy: dict) -> str:
        """Bütün repoların test özeti."""
        if not self.multi(wi):
            return self.junit_digest(res[wi.repo][1], fy)
        return "\n\n".join(f"### {r.split('/')[1]}{' (birleşik preview, acceptance)' if r == wi.repo else ''}: {run['conclusion']}\n\n"
                            + self.junit_digest(d, fy, None if r == wi.repo else r.split("/")[1]) for r, (run, d) in res.items())

    def park(self, wi: WorkItem, reason: str, need: str = "technical", resume_at: str = "") -> None:
        """resume_at: `resume` gelince sürülecek adım. Boşsa state baştan çalışır (yeni session koşar)."""
        wi.parked_from, wi.parked_reason = wi.state, reason
        wi.data["resume_at"] = resume_at
        self.store.transition(wi, "parked", "", reason)
        self.label(wi.repo, wi.issue, add=[f"needs:{need}"])
        self.comment(wi.repo, wi.issue, f"⏸️ **İş park edildi** (`{wi.parked_from}` state'inde).\n\n**Sebep:** {reason}\n\n"
                     f"Devam ettirmek için sorunu giderip issue'ya `resume` label'ını ekleyin. Kapatmak için issue'yu kapatın.")

    def cancel(self, wi: WorkItem, reason: str) -> None:
        """İşi iptal eder. Spec PR'ı merge olduysa onaylı change main'de kalır ve capability'ye yeni iş açılmasını tutar
        (one-change-per-capability); `clean_up` onu bir PR ile kaldırır ve açık work item PR'larını kapatır."""
        spec_merged = wi.state in ("tests_red", "build", "verify") or (wi.state == "parked" and wi.parked_from in ("tests_red", "build", "verify"))
        self.store.transition(wi, "cancelled", "cleanup" if spec_merged and wi.data.get("change_id") else "", reason)
        if spec_merged and wi.data.get("change_id"):
            left = {"change": wi.data["change_id"], "work_pr": wi.data.get("work_pr"), "prs": wi.data.get("prs", {}), "holdout_branch": (wi.data.get("holdout") or {}).get("branch")}
            self.store.audit(wi.id, "orchestrator", "cancelled.leftovers", left)
            try:
                self.comment(wi.repo, wi.issue, f"🛑 **İş iptal edildi** ({reason}). Geride kalanlar:\n\n"
                             f"- Onaylı change main'de duruyor: `openspec/changes/{left['change']}/`. Fabrika onu bir PR ile kendisi kaldırır; o zamana kadar aynı konudaki işler bekler.\n"
                             + (f"- Work item PR'ı: {self.pr_refs(wi)} (açıksa fabrika kapatır; merge olmuş PR main'de kalır).\n" if left["work_pr"] or left["prs"] else "")
                             + (f"- Holdout branch'i: `{left['holdout_branch']}`.\n" if left["holdout_branch"] else ""))
            except GitHubError:
                pass
        self.backup()

    def clean_up(self, wi: WorkItem) -> None:
        """İptal edilen işin kalıntısı: açık PR'lar kapatılır, onaylı change bir PR ile main'den kaldırılır. Kod main'e girdiyse change'e dokunulmaz."""
        change_id = wi.data["change_id"]
        if wi.step == "cleanup":
            prs = [(full, n) for full in self.pr_set(wi) if (n := self.pr_field(wi, full, "work_pr"))]
            got = {full: self.gh.get(f"repos/{full}/pulls/{n}") for full, n in prs}
            for full, n in prs:
                if got[full]["state"] == "open":
                    self.gh.patch(f"repos/{full}/pulls/{n}", {"state": "closed"})
            repo = self.repo(wi.repo)
            repo.sync()
            if change_id not in list_changes(self.change(wi)[0]):
                return self.store.transition(wi, "cancelled", "", "main'de kalıntı yok")
            if any(p["merged"] for p in got.values()):
                self.comment(wi.repo, wi.issue, f"⚠️ Kodun bir bölümü merge olduğu için `openspec/changes/{change_id}/` kendiliğinden kaldırılmadı; bir insan karar vermeli.")
                self.label(wi.repo, wi.issue, add=["needs:technical"])
                return self.store.transition(wi, "cancelled", "", "kod kısmen merge olmuş, change insana kaldı")
            branch = f"wi/{wi.id}/archive"
            sha = repo.commit_and_push(branch, "origin/main", lambda wt: shutil.rmtree(wt / "openspec" / "changes" / change_id, ignore_errors=True),
                                       f"withdraw: {change_id}\n\nFactory-Work-Item: {wi.id}\nFactory-Role: archive\n",
                                       ("factory archive", self.policy.identity["bootstrap_commit_email"]), token=self.role_token("archive", wi.repo)) or repo.sha(f"origin/{branch}")
            pr = self.open_pr("archive", wi.repo, branch, f"withdraw: {change_id}", f"Intent iptal edildi (#{wi.issue}); onaylı ama yapılmamış change kaldırılır.\n\nIntent: #{wi.issue}\nWork item: `{wi.id}`\n")
            wi.data.update(archive_pr=pr, archive_head=sha)
            self.dispatch_gate(wi, pr)
            self.clear_wait(wi)
            return self.store.transition(wi, "cancelled", "cleanup_ci", f"kaldırma PR'ı açıldı (#{pr})")
        sha, pr_no = wi.data["archive_head"], wi.data["archive_pr"]
        if not self.gh.get(f"repos/{wi.repo}/pulls/{pr_no}")["merged"]:
            ok, green = self.gate_ok(wi, sha, pr_no), self.checks_green(wi.repo, sha)
            late = (ok is None or green is None) and self.waited_too_long(wi, "archive")
            if (ok is None or green is None) and not late:
                return self.store.save(wi)
            if not late and not (ok and green) and ((green and self.retry_gate(wi, pr_no, sha)) or (not green and self.rerun_ci(wi, wi.repo, sha))):
                return
            if late or not (ok and green):
                self.comment(wi.repo, wi.issue, f"⚠️ `openspec/changes/{change_id}/` kaldırılamadı: #{pr_no} kontrolleri geçmedi. Bir insan PR'ıyla silinmeden aynı konudaki işler ilerlemez.")
                self.label(wi.repo, wi.issue, add=["needs:technical"])
                return self.store.transition(wi, "cancelled", "", "change kaldırılamadı")
            if not self.merge(wi, pr_no, f"withdraw: {change_id}", sha, "withdraw"):
                return
        self.store.transition(wi, "cancelled", "", "onaylı change main'den kaldırıldı")

    def bump(self, wi: WorkItem, counter: str, feedback: str) -> bool:
        """Tur sayacını artırır. Sınır aşılırsa işi park eder ve False döner (loop detection)."""
        rounds = wi.data.setdefault("rounds", {})
        rounds[counter] = rounds.get(counter, 0) + 1
        wi.data["feedback"] = feedback
        limit = self.policy.limits["rounds"][counter]
        if rounds[counter] >= limit:
            self.park(wi, f"`{counter}` döngüsü {limit} turda sonuçlanmadı (loop detection). Son geri bildirim:\n\n{feedback[:1500]}")
            return False
        self.store.save(wi)
        return True

    def waited_too_long(self, wi: WorkItem, key: str) -> bool:
        started = wi.data.setdefault("waits", {}).setdefault(key, time.time())
        return time.time() - started > self.policy.limits["orchestrator"]["ci_wait_minutes"] * 60

    def clear_wait(self, wi: WorkItem) -> None:
        wi.data.pop("waits", None)

    def factory_yaml(self, repo: Repo) -> dict:
        return yaml.safe_load(repo.git("show", "origin/main:factory.yaml"))

    def scratch(self, prefix: str) -> Path:
        """Geçici klasör. İş adımı (`cleaning`) bitince silinir: raporlar kayıt reposunda, repo kopyaları git'tedir."""
        d = Path(tempfile.mkdtemp(prefix=prefix))
        if (dirs := getattr(self._mine, "scratch", None)) is not None:
            dirs.append(d)
        return d

    @contextmanager
    def cleaning(self):
        """Bu thread'in blokta açtığı geçici klasörler çıkarken silinir (bir haftada 20 bin klasör diski doldurmuştu). İç içe çağrıda en dıştaki siler."""
        if getattr(self._mine, "scratch", None) is not None:
            yield
            return
        self._mine.scratch = []
        try:
            yield
        finally:
            dirs, self._mine.scratch = self._mine.scratch, None
            for d in dirs:
                shutil.rmtree(d, ignore_errors=True)

    @contextmanager
    def waiting(self):
        """Agent beklenirken sırayı öteki işlere bırakır; sıra bu thread'de değilse (tek işli çağrı) bir şey yapmaz."""
        paused = getattr(self._mine, "paused", None)
        if paused is None:
            yield
            return
        self.turn.release()
        paused.set()
        try:
            yield
        finally:
            self.turn.acquire()

    @contextmanager
    def exclusive(self):
        """Bu blokta ağ beklenirken de sıra bırakılmaz: karar ile sonucu arasına başka bir iş giremez."""
        self._mine.hold = getattr(self._mine, "hold", 0) + 1
        try:
            yield
        finally:
            self._mine.hold -= 1

    @contextmanager
    def git_wait(self):
        if getattr(self._mine, "hold", 0):
            yield
        else:
            with self.waiting():
                yield

    @contextmanager
    def network(self):
        """GitHub çağrısı: sıra bırakılır; aynı anda en çok `github_parallel` çağrı yapılır."""
        if getattr(self._mine, "hold", 0) or getattr(self._mine, "paused", None) is None:
            yield
        else:
            with self.waiting(), self._calls:
                yield

    def run_agent_session(self, args: dict) -> sessions.SessionResult:
        with self._slots:
            return sessions.run_session(**args)

    def session(self, wi: WorkItem, role: str, task: str, inputs: dict[str, str], branch: str | None = None, *, optional: bool = False, **kw) -> sessions.SessionResult | None:
        """Bir agent session'ı çalıştırır. Budget cap ve kill switch burada uygulanır.
        optional: session başarısız olursa iş park edilmez ve yeniden denenmez (observe adımları: holdout)."""
        args = self.session_start(wi, role, task, inputs, branch, optional=optional, **kw)
        if args is None:
            return None
        with self.waiting():
            res = self.run_agent_session(args)
        return self.session_end(wi, res, optional)

    def parallel(self, wi: WorkItem, jobs: list[dict]) -> list[sessions.SessionResult | None]:
        """Bir işin birbirinden bağımsız session'larını aynı anda çalıştırır; sonuçlar `jobs` sırasındadır.
        Yalnızca agent'ın kendisi thread'de koşar: git fetch, audit log, maliyet ve GitHub yazımı işin thread'inde kalır."""
        width = self.policy.limits["session"].get("parallel", 1)
        if width <= 1 or len(jobs) == 1:
            return [self.session(wi, **j) for j in jobs]
        out: list[sessions.SessionResult | None] = [None] * len(jobs)
        ready = {i: args for i, j in enumerate(jobs) if (args := self.session_start(wi, **j)) is not None}

        def work(args: dict) -> sessions.SessionResult:
            try:
                return self.run_agent_session(args)
            except Exception as e:   # bir session'ın hatası ötekilerin sonucunu düşürmez
                return sessions.SessionResult(args["role_name"], False, error=f"{type(e).__name__}: {e}"[:500])
        with ThreadPoolExecutor(max_workers=width) as pool:
            running = {pool.submit(work, args): i for i, args in ready.items()}
            done = as_completed(running)
            for _ in running:
                with self.waiting():
                    f = next(done)
                out[running[f]] = self.session_end(wi, f.result(), jobs[running[f]].get("optional", False))
        return out

    def session_start(self, wi: WorkItem, role: str, task: str, inputs: dict[str, str], branch: str | None = None, *,
                      table=None, optional: bool = False, target: str | None = None, context: list | None = None) -> dict | None:
        """Session'ın `run_session` argümanları; bütçe dolmuşsa ya da runner kapalıysa None."""
        if wi.state == "parked":
            return None
        hub = self.repo(wi.repo)
        hub.sync()
        fy = self.factory_yaml(hub)
        repo = self.repo(target or wi.repo)
        for r in ([repo] if repo is not hub else []) + [c.repo for c in context or [] if c.repo is not hub]:
            r.sync()
        budget = factory_yaml.effective_budget(fy, self.policy)
        if wi.cost_usd >= budget:
            if not optional:
                self.park(wi, f"budget cap aşıldı: {wi.cost_usd:.2f} / {budget:.2f} USD")
            return None
        lim = self.policy.limits["session"]
        if self.draining:   # güncelleme öncesi: iş olduğu adımda bekler, yeni süreç onu oradan sürdürür
            return None
        if time.time() < self._limit_until:
            return None
        if time.time() < self._runner_retry:   # az önce container hazırlanamadı; kısa bir ara verilir
            return None
        if lim["runner"] == "docker" and not container.available() and not self.start_runner(wi):
            if not self._runner_down:   # Docker kapalı: iş hata saymadan bekler, bir kez yazılır
                self._runner_down, self._runner_since = True, datetime.now(timezone.utc).isoformat(timespec="seconds")
                self.store.audit(wi.id, "orchestrator", "runner.unavailable", {"runner": "docker"})
            return None
        self._runner_down = False
        self._runner_since = ""
        if not optional:
            task += wi.data.get("resume_note", "")
        ref = f"origin/{branch}" if branch and self.policy.role(role)["sees"].get("ref") == "branch" and repo.has_branch(branch) else "origin/main"
        self.store.audit(wi.id, role, "session.started", ({"repo": target} if target else {}) | {
            "commit": repo.sha(ref), "factory_yaml": hub.sha("origin/main:factory.yaml"), "branch": branch, "model": self.policy.role(role)["models"][0], "effort": self.policy.role(role).get("effort"), "runner": lim["runner"], "auth": self.auth_kind()})
        return dict(policy=self.policy, home=self.home, repo=repo, table=table or self.policy.path_table(fy), role_name=role, work_item=wi.id, task=task,
                    inputs=inputs, branch=branch, context=context or [], tests=self.agent_tests(wi, fy, repo.full_name))

    def start_runner(self, wi: WorkItem) -> bool:
        """Docker kapalıysa başlatır (`session.runner_start`): makine yeniden açılınca motor kapalı kalabiliyor (30 Aralık: 3,5 saat). True: hazır."""
        cfg = self.policy.limits["session"].get("runner_start") or {}
        if self._runner_starting:   # başka bir iş başlatıyor: sonucu beklenir
            with self.waiting():
                while self._runner_starting:
                    time.sleep(1)
            return container.available()
        if not cfg.get("command") or time.time() < self._runner_next:
            return False
        self._runner_starting, self._runner_next = True, time.time() + 60 * cfg.get("retry_minutes", 10)
        t0 = time.time()
        try:
            with self.waiting():
                ok = container.start(cfg["command"], cfg.get("wait_seconds", 120))
        finally:
            self._runner_starting = False
        self.store.audit(wi.id, "orchestrator", "runner.started", {"runner": "docker", "ok": ok, "seconds": round(time.time() - t0)})
        return ok

    def session_end(self, wi: WorkItem, res: sessions.SessionResult, optional: bool) -> sessions.SessionResult | None:
        role = res.role
        wi.cost_usd += res.cost_usd
        self.store.save(wi)
        self.store.audit(wi.id, role, "session.finished", {"ok": res.ok, "request": res.request.get("type"), "changed": res.changed, "deleted": res.deleted,
                                                           "violations": res.violations, "cost_usd": round(res.cost_usd, 4), "turns": res.turns,
                                                           "seconds": res.seconds, "error": res.error, "session": res.workspace.name if res.workspace else "", "total_cost_usd": round(wi.cost_usd, 4),
                                                           "model": self.policy.role(role)["models"][0], "evidence": chain.evidence(res.workspace)}
                         | ({"waited": w} if res.workspace and (w := waited(res.workspace.with_name(res.workspace.name + ".state"))) else {}))
        if res.infra:   # agent hiç çalışamadı ya da çıktısı alınamadı: iş hata saymadan bekler ve yeniden dener
            self._runner_down, self._runner_retry = True, time.time() + self.policy.limits["session"].get("runner_retry_seconds", 60)
            self.store.audit(wi.id, "orchestrator", "runner.unavailable", {"runner": "docker", "role": role, "error": res.error})
            return None
        if res.limited:   # hesap sınırı: hiçbir session çalışamaz; iş hata saymadan bekler (conduit-hub#414)
            until = self.usage_limit(res.error, wi.id)
            if not optional and not wi.data.get("limit_told"):
                wi.data["limit_told"] = True
                self.store.save(wi)
                self.comment(wi.repo, wi.issue, f"⏳ Claude kullanım sınırı doldu ({res.error[:200]}). İş {until} UTC'de kendiliğinden yeniden denenecek; bir şey yapmanız gerekmiyor.")
            return None
        if not res.ok and optional:
            return None
        if res.ok:
            wi.data.pop("limit_told", None)
        if res.ok and not optional:
            wi.data.pop("resume_note", None)   # ilk başarılı session'a kadar taşınır
        if not res.ok:
            fails = wi.data["session_failures"] = wi.data.get("session_failures", 0) + 1
            if wi.state != "parked" and fails >= self.policy.limits["session"]["lost_session_restarts"]:
                self.park(wi, f"`{role}` session'ı {fails} kez başarısız oldu: {res.error}")
            else:
                self.store.save(wi)  # geri bildirim korunur; aynı görev yeniden denenir
            return None
        wi.data["session_failures"] = 0
        return res

    def usage_limit(self, error: str, wid: str | None) -> str:
        """Yeni session'ları sınırın yenileneceği ana kadar durdurur; o anı `SS:dd` olarak döndürür. Aynı bekleme audit log'a bir kez yazılır."""
        now = time.time()
        if now >= self._limit_until:
            self._limit_until = sessions.limit_ends(error, now, self.policy.limits["session"].get("usage_limit_recheck_minutes", 60) * 60)
            self.store.audit(wid, "orchestrator", "usage.limited", {"until": datetime.fromtimestamp(self._limit_until, timezone.utc).isoformat(timespec="seconds"), "error": error[:200]})
        return f"{datetime.fromtimestamp(self._limit_until, timezone.utc):%H:%M}"

    def auth_kind(self) -> str:
        """Agent hangi kimlikle çalışır: API key (ödenen) ya da abonelik (plan sınırından düşer)."""
        return "api_key" if os.environ.get("ANTHROPIC_API_KEY") else "subscription"

    def agent_tests(self, wi: WorkItem, fy: dict, full: str) -> dict | None:
        """Agent'ın bu repoda koşabileceği testler: komut factory.yaml'dan, ortam projects.yaml'dan (agent_tests)."""
        short = full.split("/")[1]
        cfg = (self.policy.projects["projects"].get(wi.project, {}).get("agent_tests") or {}).get(short)
        svcs = list(factory_yaml.services_of(fy, short).values()) if cfg is not None and fy else []
        if not svcs:
            return None
        own = {"own": {"dir": cfg["own_dir"], "change": wi.data["change_id"]}} if cfg.get("own_dir") and wi.data.get("change_id") else {}
        return {**cfg, **own, "command": svcs[0]["test"]["command"]}

    # --- keşif -------------------------------------------------------------------------
    def project_repos(self) -> list[tuple[str, str]]:
        """(proje, repo) çiftleri; her projede hub ilk sıradadır."""
        return [(name, f"{self.org}/{r}") for name in self.policy.projects["projects"] for r in self.policy.project_repos(name)]

    def hubs(self) -> list[tuple[str, str]]:
        """(proje, hub) çiftleri. Intent issue'ları yalnızca hub'da açılır."""
        return [(name, f"{self.org}/{p['hub']}") for name, p in self.policy.projects["projects"].items()]

    def discover(self) -> None:
        for project_name, full in self.hubs():
            try:
                issues = list(self.gh.paginate(f"repos/{full}/issues", params={"labels": "intent", "state": "open"}))
            except GitHubError as e:   # bir projeye erişilemezse (App kurulmamış, repo yok) ötekiler sürer; hata bir kez yazılır
                if self._project_error.get(full) != str(e)[:200]:
                    self._project_error[full] = str(e)[:200]
                    self.store.audit(None, "orchestrator", "error", {"where": "discover", "repo": full, "error": str(e)[:200]})
                continue
            self._project_error.pop(full, None)
            for issue in issues:
                if "pull_request" in issue or (last := self.store.by_issue(full, issue["number"])) and not self.reopened(last):
                    continue
                if not self.policy.human_roles(user_id=issue["user"]["id"]):
                    continue  # yalnızca rol dosyasındaki insanlar intent açar
                wi = self.store.create(project_name, full, issue["number"], self.policy_sha)
                self.store.audit(wi.id, self.actor(issue["user"]), "intent.received", {   # issue sonradan düzenlenebilir: işin neyle başladığı kalır
                    "title": issue.get("title"), "url": issue.get("html_url"), "at": issue.get("created_at"), "body_sha256": hashlib.sha256((issue.get("body") or "").encode()).hexdigest(), "body": (issue.get("body") or "")[:20_000]})
                self.comment(full, issue["number"], f"🏭 Work item açıldı: `{wi.id}`. " + ("Issue yeniden açıldığı için iş baştan başlıyor; iptalden sonra yazdıklarınız da okunur. " if last else "")
                             + "Intent agent spec'i hazırlıyor.")

    def reopened(self, wi: WorkItem) -> bool:
        """İnsan issue'yu kapatıp vazgeçmişti, şimdi issue yine açık (conduit-hub#312). Temizliği bitmemiş iptal beklenir; başka sebeple iptal edilen iş kendiliğinden başlamaz."""
        if (wi.state, wi.step) != ("cancelled", ""):
            return False
        return any(r["event"] == "transition" and r["detail"].get("reason") == "issue kapatıldı" for r in self.store.audit_rows(wi.id))

    def watch_untracked_prs(self) -> None:
        """Bir work item'a ait olmayan açık PR'larda (insan PR'ı, drill) gate-policy'yi ister.

        Public repoda pull_request_target engelli olduğu için kontrol kendiliğinden koşmaz; required check olduğundan
        PR onsuz merge olamaz. Head SHA'da sonuç varsa yeniden istenmez. Kimin PR'ı için isteneceği veridir.
        """
        lim = self.policy.limits["orchestrator"]
        mode = lim.get("human_pr_gate", "members")
        if mode == "off" or self.kill_switch():
            return
        ctx = self.policy.identity["status_contexts"]["gate_policy"]
        tracked = {w.id for w in self.store.all(active_only=True)}
        for _, full in self.project_repos():
            for pr in self.gh.paginate(f"repos/{full}/pulls", params={"state": "open"}):
                m = BRANCH.match(pr["head"]["ref"])
                if m and m.group(1) in tracked:
                    continue
                if mode == "members" and not self.policy.human_roles(user_id=pr["user"]["id"]):
                    continue
                sha = pr["head"]["sha"]
                if time.time() - self._untracked_gate.get(sha, 0) < lim["ci_wait_minutes"] * 60:
                    continue
                st = self.status(full, sha, ctx)
                if st is not None and not self.stale_after_kill(st):
                    continue
                self.gh.post(f"repos/{full}/actions/workflows/factory-checks.yml/dispatches", {"ref": "main", "inputs": {"pr": str(pr["number"])}})
                self._untracked_gate[sha] = time.time()
                self.store.audit(None, "orchestrator", "gate_policy.dispatched", {"repo": full, "pr": pr["number"], "sha": sha, "untracked": True})

    # --- tick --------------------------------------------------------------------------
    def tick(self) -> None:
        started = time.time()
        try:
            self._tick()
        finally:
            monitor.beat(self.home, sorted(self._running), started, self.policy_sha, self._runner_since)

    def _tick(self) -> None:
        with self.turn:
            if not self.look_around():
                return
            active = self.store.all(active_only=True)
        for wi in active:
            if wi.id in self._running:   # önceki tick'te başlayan session'ı sürüyor
                continue
            paused = threading.Event()   # iş bu tur için bitti ya da agent'ını bekliyor
            t = threading.Thread(target=self.step_job, args=(wi.id, paused), name=wi.id, daemon=True)
            self._running[wi.id] = t
            t.start()
            paused.wait()
        with self.turn:
            self.board.sync()
            self.records.publish()   # kendi hatasını yakalar
            self.records.watch_disk()
            self.evidence.publish()
            self.signals.tick()   # kendi hatasını yakalar

    def look_around(self) -> bool:
        """Yeni intent'ler ve işe ait olmayan PR'lar. False: GitHub'a erişilemedi, bu tick atlanır."""
        self._mine.paused = threading.Event()   # issue ve PR listeleri okunurken süren işler ilerler
        try:
            with self.cleaning():
                return self._look_around()
        finally:
            self._mine.paused = None

    def _look_around(self) -> bool:
        try:
            self.discover()
        except Exception as e:   # ağ ya da GitHub'a erişim yok: süreç düşmez, bu tick atlanır; aynı hata ardı ardına bir kez yazılır
            err = f"{type(e).__name__}: {e}"[:500]
            if err != self._discover_error:
                self.store.audit(None, "orchestrator", "error", {"where": "discover", "error": err})
            self._discover_error = err
            return False
        self._discover_error = ""
        try:
            findings.pick(self)
        except Exception as e:
            self.store.audit(None, "orchestrator", "error", {"where": "findings.pick", "error": f"{type(e).__name__}: {e}"[:300]})
        with self.exclusive():
            self.board.sync()   # yeni işin kartı, ilk session bitmeden görünür; kendi hatasını yakalar
        try:
            self.watch_untracked_prs()
        except Exception as e:
            self.store.audit(None, "orchestrator", "error", {"where": "watch_untracked_prs", "error": f"{type(e).__name__}: {e}"[:500]})
        try:
            revert.watch(self)
        except Exception as e:
            self.store.audit(None, "orchestrator", "error", {"where": "revert.watch", "error": f"{type(e).__name__}: {e}"[:300]})
        return True

    def step_job(self, wid: str, paused: threading.Event) -> None:
        """Bir işi kendi thread'inde bir adım ilerletir. Session dışında sıra hep bu thread'dedir, yani işler birbirini yarıda görmez."""
        with self.turn:
            self._mine.paused = paused
            wi = self.store.get(wid)
            try:
                self.advance(wi)
            except Exception as e:  # tek işin hatası ötekileri durdurmaz; görünür olur
                self.store.audit(wid, "orchestrator", "error", {"state": f"{wi.state}/{wi.step}", "error": f"{type(e).__name__}: {e}"[:500]})
            finally:
                self._mine.paused = None
                self._running.pop(wid, None)
        paused.set()

    def join(self) -> None:
        """Süren session'ların bitmesini bekler (`run --once` ve testler)."""
        while running := list(self._running.values()):
            running[0].join()

    def advance(self, wi: WorkItem) -> None:
        with self.cleaning():
            self._advance(wi)

    def _advance(self, wi: WorkItem) -> None:
        issue = self.gh.get(f"repos/{wi.repo}/issues/{wi.issue}")
        labels = {lb["name"] for lb in issue["labels"]}
        if wi.state == "deployed_test" and wi.step == "done":
            return
        if wi.state == "cancelled":
            return None if self.kill_switch() else self.clean_up(wi)
        if issue["state"] == "closed" and wi.state not in ("merged_test", "deployed_test"):   # merge olmuş iş iptal edilmez: deploy ve arşiv sürer
            return self.cancel(wi, "issue kapatıldı")
        if wi.state == "parked":
            if "resume" in labels:
                ev = self.label_event(wi, "resume")
                self.label(wi.repo, wi.issue, remove=["resume", "needs:product", "needs:technical"])
                wi.data["rounds"], wi.data["session_failures"] = {}, 0
                wi.data.pop("acceptance", None)   # birleşik koşu yeniden istenir
                for k in ("merge_refused", "ci_reruns", "acceptance_env"):
                    wi.data.pop(k, None)
                self.clear_wait(wi)
                self.intervention(wi, "resume", ev.get("actor"), ev.get("created_at", ""))
                state = wi.parked_from or "intent"
                self.resume_note(wi)
                step = self.resume_step(wi, state)
                if not step:   # adım baştan koşuyor: önceki inceleme taşınmaz
                    wi.data.pop("reviewed", None)
                self.store.transition(wi, state, step, "resume")
            return
        if self.kill_switch():
            return  # hiçbir session başlamaz, hiçbir PR merge olmaz
        if self.late_comments(wi):
            return
        getattr(self, f"s_{wi.state}")(wi, issue)

    def resume_note(self, wi: WorkItem) -> None:
        """Sürdürülen işin ilk session'ı neden durulduğunu, bir insanın araya girdiğini ve park sırasında yazdığı yorumu bilir;
        yoksa agent eski engeli gerçek sanıp denemeden yine `blocked` gönderir (conduit-hub#97)."""
        new = self.human_comments(wi, wi.data["read_upto"]) if "read_upto" in wi.data else []
        if any((c["body"] or "").strip().startswith("/revise") for c in new):   # spec değişecek; `late_comments` ya da s_spec okur
            new = []
        if new:
            wi.data["read_upto"] = max(c["id"] for c in new)
        wi.data["resume_note"] = ("\n## Bir insan işi sürdürdü\n\nİş aşağıdaki nedenle durmuştu ve bir insan sorunu giderip `resume` verdi. Engel büyük olasılıkla kalktı: önceki turda yazamadığın bir yol artık yazılabilir, "
                                  "eksik bir şey artık yerinde olabilir. Eski rapora güvenme, bugünkü duruma bak ve gereken değişikliği yeniden dene; ancak yine olmazsa `blocked` gönder.\n\n"
                                  f"**Durma nedeni:** {(wi.parked_reason or '')[:1500]}\n" + "".join(f"\n**{c['user']['login']}:** {(c['body'] or '').strip()[:1500]}\n" for c in new))

    def resume_step(self, wi: WorkItem, state: str) -> str:
        """Park edilen işin sürüleceği adım. gate-policy bekleyen adımlarda kontrol yeniden istenir (`regate`)."""
        step = wi.data.pop("resume_at", "")
        if state == "deployed_test" and not step:   # bu state'in boş adımı yoktur
            step = "archive_ci" if wi.data.get("archive_pr") else "archive"
        if state == "build" and not step and "only_acceptance" in wi.data and "<<<<<<<" not in wi.data.get("feedback", ""):   # kod yazılmıştı: önce güncel main ile yeniden koşulur, eski geri bildirimle coder çalışmaz
            step = "ci"
        if state == "build" and wi.data.get("todo") and "only_acceptance" not in wi.data:   # kod hiç yazılmadı: listede yalnızca kod repoları kalır
            wi.data["todo"] = [r for r in wi.data["todo"] if r in self.code_repos(wi)]
        if state == "tests_red" and not step and wi.data.get("pr_set") and all(self.pr_field(wi, r, "work_head") for r in wi.data["pr_set"]):
            step = "ci"   # bütün repoların testleri yazılmıştı: önce yeniden ölçülür, eski geri bildirimle test writer çalışmaz (conduit-hub#444)
        if step in ("lint", "gate", "archive_ci"):
            wi.data["regate"] = True
        # spec'te önce park sırasında yazılmış `/revise` okunur; yoksa s_spec kontrolü yeniden ister
        return "" if state == "spec" else step

    def open_pr(self, role: str, full: str, branch: str, title: str, body: str) -> int:
        """Branch'in açık PR'ı; yoksa rolün kimliğiyle açılır. GitHub PR'ı açıp cevabı zamanında vermeyebilir (conduit-hub#48),
        bu yüzden her denemeden önce var olan PR aranır."""
        head = f"{full.split('/')[0]}:{branch}"
        for attempt in range(3):
            found = [p for p in self.gh.paginate(f"repos/{full}/pulls", params={"state": "open", "head": head}) if p["head"]["ref"] == branch]
            if found:
                return found[0]["number"]
            try:
                return self.role_gh(role, full).post(f"repos/{full}/pulls", {"title": title, "head": branch, "base": "main", "body": body})["number"]
            except OSError:   # TimeoutError ve URLError; istek ulaşmış olabilir
                if attempt == 2:
                    raise
                time.sleep(3)
        raise AssertionError("ulaşılmaz")

    def regate(self, wi: WorkItem, pr: int, full: str | None = None) -> bool:
        """`resume` sonrası gate-policy'yi bir kez yeniden ister. True: istendi, sonuç sonraki tick'lerde okunur."""
        if not wi.data.pop("regate", None):
            return False
        self.dispatch_gate(wi, pr, full)
        self.store.save(wi)
        return True

    def gate_to_tests(self, wi: WorkItem, full: str, report: str) -> bool:
        """gate-policy yalnızca testlerin etiketlerinde kusur bulduysa test writer düzeltir, iş park edilmez (conduit-hub#416). Tur sınırı
        `verify_test_fix`'tir; hiçbir PR merge olmamışken çağrılır. `merge-order` satırları set merge olurken kendiliğinden kapanır."""
        rows = [ln for ln in report.splitlines() if ln.startswith("| ❌ |") and "`merge-order`" not in ln]
        rounds = wi.data.setdefault("rounds", {})
        if not rows or any("| `acceptance-coverage` |" not in ln for ln in rows) or rounds.get("verify_test_fix", 0) >= self.policy.limits["rounds"].get("verify_test_fix", 0):
            return False
        rounds["verify_test_fix"] = rounds.get("verify_test_fix", 0) + 1
        wi.data.update(todo=[full], feedback="gate-policy testleri aşağıdaki nedenle reddetti. Yalnızca bu satırları düzelt; doğruladıkları davranış aynı kalsın:\n\n" + "\n".join(rows))
        self.store.transition(wi, "verify", "test_fix", "gate-policy yalnızca test etiketlerinde kusur buldu, test writer düzeltiyor")
        return True

    def retry_gate(self, wi: WorkItem, pr: int, sha: str, full: str | None = None) -> bool:
        """Başarısız gate-policy'yi aynı commit'te kendiliğinden yeniden ister: GitHub yeni yazılmış bir status'ü geç
        gösterebilir (Conduit intent 1). Sınır dolunca False döner ve iş park edilir."""
        done = wi.data.setdefault("gate_retries", {})
        if done.get(sha, 0) >= self.policy.limits["orchestrator"]["gate_retries"]:
            return False
        done[sha] = done.get(sha, 0) + 1
        self.store.audit(wi.id, "orchestrator", "gate_policy.retried", {"repo": full or wi.repo, "pr": pr, "sha": sha, "n": done[sha]})
        self.dispatch_gate(wi, pr, full)
        self.store.save(wi)
        return True

    # --- intent ------------------------------------------------------------------------
    def human_comments(self, wi: WorkItem, since_id: int = 0) -> list[dict]:
        out = []
        for c in self.gh.paginate(f"repos/{wi.repo}/issues/{wi.issue}/comments"):
            if c["id"] > since_id and MARK not in (c["body"] or "") and self.policy.human_roles(user_id=c["user"]["id"]):
                out.append(c)
        return out

    def late_comments(self, wi: WorkItem) -> bool:
        """Spec yazıldıktan sonra issue'ya gelen insan yorumu sessizce düşmez. `/revise` onaylı spec'i yeniden açar; düz yoruma ne yapılacağı bir kez yazılır.
        True: iş başka bir state'e geçti."""
        if "read_upto" not in wi.data or wi.state == "intent" and wi.step in ("", "waiting_answer"):   # agent issue'yu birazdan okuyacak
            return False
        new = self.human_comments(wi, wi.data["read_upto"])
        if not new:
            return False
        ask = next((c for c in new if (c["body"] or "").strip().startswith("/revise")), None)
        if ask and wi.state in ("intent", "spec"):   # s_spec okur; intent'te spec hazır olunca sıra ona gelir
            return False
        wi.data["read_upto"] = max(c["id"] for c in new)
        coding = wi.state in ("tests_red", "build", "verify")
        merged = coding and any(self.gh.get(f"repos/{full}/pulls/{n}")["merged"] for full in self.pr_set(wi) if (n := self.pr_field(wi, full, "work_pr")))
        if ask and coding and not merged:
            said = "\n\n".join(f"{c['user']['login']}: " + ((c["body"] or "").strip().removeprefix("/revise").strip() or "(yukarıdaki yorumlarımı uygula)") for c in new)
            self.intervention(wi, "/revise", ask["user"], ask.get("created_at", ""))
            wi.data["spec_seen"] = max(wi.data.get("spec_seen", ""), *(c.get("created_at", "") for c in new))   # s_spec aynı isteği yeniden işlemesin
            self.reopen_spec(wi, said, {}, human=True)
            return True
        if coding and not merged or wi.state in ("intent", "spec"):
            how = ("Bu iş onaylanan spec'le sürüyor; son yorumunuz işe alınmadı. Bu işte uygulanmasını istiyorsanız yalnızca `/revise` yazın: spec yorumunuza göre düzeltilir ve onayınıza yeniden gelir."
                   if coding else "Spec bu yorumdan önce yazıldı. Uygulanmasını istiyorsanız yalnızca `/revise` yazın: spec yorumunuza göre düzeltilir.") + " Bilgi notuysa bir şey yapmanız gerekmez."
        else:
            how = "Bu işin kodu merge oldu; yorumunuz bu işe alınmadı. Yeni bir istekse ayrı bir issue açın."
        self.comment(wi.repo, wi.issue, "💬 " + how)
        self.store.audit(wi.id, "orchestrator", "comment.late", {"state": f"{wi.state}/{wi.step}", "ids": [c["id"] for c in new]})
        self.store.save(wi)
        return False

    def issue_text(self, wi: WorkItem, issue: dict) -> str:
        """Issue ve insan yorumları. Agent'ın kendi soruları da yazılır: "önerdiğin gibi olsun" cevabı onlarsız anlaşılmaz."""
        human = {c["id"] for c in self.human_comments(wi)}
        wi.data["read_upto"] = max(human, default=0)
        out = f"# {issue['title']}\n\n{issue['body'] or ''}\n"
        for c in self.gh.paginate(f"repos/{wi.repo}/issues/{wi.issue}/comments"):
            body = c["body"] or ""
            if c["id"] in human:
                out += f"\n---\n**{c['user']['login']} yorumu:**\n\n{body}\n"
            elif body.startswith(MARK) and ASKED in body:
                out += f"\n---\n**Senin (intent agent) önceki soruların:**\n\n{body.split(ASKED, 1)[1].partition(chr(10) + chr(10))[2]}\n"
        return out

    def ahead(self, wi: WorkItem) -> dict[str, str]:
        """Bu işin beklemesi gereken change'ler: {change: capability}. Aynı capability'ye dokunan, main'deki arşivlenmemiş change'ler ve sırada önde
        olan işler; ikisi de yalnızca ayrı gereksinimler ekliyorsa beklenmez (conduit-hub#414)."""
        repo = self.repo(wi.repo)
        repo.sync()
        touched = re.compile(r"openspec/changes/([^/]+)/specs/([^/]+)/")
        mine = {m[2] for f in repo.files(f"origin/wi/{wi.id}/spec") if (m := touched.match(f)) and m[1] == wi.data["change_id"]}
        additions = self.policy.limits["orchestrator"].get("parallel_additions", False)

        def clash(ref: str, change: str, caps: set[str]) -> str:
            """Bu işin beklemesini gerektiren ilk ortak capability; yoksa boş."""
            def delta(r: str, c: str, cap: str) -> str:
                return repo.git("show", f"{r}:openspec/changes/{c}/specs/{cap}/spec.md", check=False)
            return next((cap for cap in sorted(caps & mine) if not (additions and independent(
                delta(f"origin/wi/{wi.id}/spec", wi.data["change_id"], cap), delta(ref, change, cap)))), "")
        there: dict[str, set[str]] = {}
        for f in repo.files("origin/main"):
            if (m := touched.match(f)) and m[1] != wi.data["change_id"]:
                there.setdefault(m[1], set()).add(m[2])
        out = {c: cap for c, caps in there.items() if (cap := clash("origin/main", c, caps))}
        # sıraya girmiş ya da onaylanmış iş, spec'i eskise ya da düzeltme istense de sırasını kaybetmez (conduit-hub#246); onayı uzun süre gelmezse sıra geçer
        hold = self.policy.limits["orchestrator"]["queue_hold_minutes"] * 60
        for w in self.siblings(wi):
            branch = f"wi/{w.id}/spec"
            if w.state not in ("intent", "spec") or self.place(w) >= self.place(wi) or not repo.has_branch(branch):
                continue
            if self.unmet(w):   # başka bir işin bitmesini bekleyen iş aynı konudakileri tutmaz
                continue
            if "amend" in wi.data and "amend" not in w.data:   # change'i main'de olan iş, başlamamış işi beklemez: o zaten bunu bekler
                continue
            if w.step == "waiting_answer" or ((w.state, w.step) == ("spec", "") and time.time() - w.data.get("spec_ready", 0) > hold):
                continue
            if cap := clash(f"origin/{branch}", w.data.get("change_id"), {m[2] for f in repo.files(f"origin/{branch}") if (m := touched.match(f)) and m[1] == w.data.get("change_id")}):
                out.setdefault(w.data["change_id"], cap)
        return out

    # --- depends_on: agent önerir, insan spec onayıyla karar verir, burası yalnızca uygular ---
    def read_depends(self, wi: WorkItem, workspace: Path, change_id: str) -> str:
        """`intent.yaml`'daki `depends_on`'u işe yazar. Uygulanamayacak bir bağımlılıkta agent'a dönecek mesajı döndürür."""
        try:
            rows = yaml.safe_load((workspace / "repo/openspec/changes" / change_id / "intent.yaml").read_text(encoding="utf-8")).get("depends_on") or []
            deps = {str(int(r["issue"])): {"reason": str(r["reason"]), "by": str(r["by"])} for r in rows}
        except Exception:   # biçim hatasını intent-lint bildirir
            return ""
        for n in deps:
            w = self.store.by_issue(wi.repo, int(n))
            if w is None or w.id == wi.id:
                return f"`depends_on`: #{n} fabrikada süren bir iş değil. Yalnızca görevde listelenen süren işler yazılabilir."
            if w.state == "cancelled" and n not in (wi.data.get("depends_on") or {}):
                return f"`depends_on`: #{n} iptal edilmiş; ona bağımlılık yazılamaz."
            seen, todo = set(), [w]
            while todo:
                j = todo.pop()
                if j.id == wi.id:
                    return f"`depends_on`: #{n} (doğrudan ya da başka işler üzerinden) bu işi bekliyor; ikisi de başlayamazdı. Bu bağımlılığı kaldır. İnsan istediyse çelişkiyi `blocked` ile sor."
                if j.id not in seen and j.state != "cancelled":
                    seen.add(j.id)
                    todo += [w for _, _, w in self.unmet(j)]
        wi.data["depends_on"] = deps
        return ""

    def unmet(self, wi: WorkItem) -> list[tuple[str, dict, WorkItem]]:
        """Bu işin beklediği, bitmemiş işler. Başlamış iş de düzeltilen spec'inin bağımlılığını bekler (conduit-hub#375); yalnızca beklenen iş
        zaten bu işin change'ini bekliyorsa beklemez: change'i main'de olan geçer, yoksa ikisi de kilitlenirdi."""
        rows = [(n, d, self.store.by_issue(wi.repo, int(n))) for n, d in (wi.data.get("depends_on") or {}).items()]
        rows = [(n, d, w) for n, d, w in rows if w and (w.state, w.step) != ("deployed_test", "done")]
        return rows if "amend" not in wi.data else [(n, d, w) for n, d, w in rows if not self.waits_on(w, wi)]

    def waits_on(self, w: WorkItem, wi: WorkItem) -> bool:
        """`w` sırada ve doğrudan ya da başka işler üzerinden `wi`'yi mi bekliyor?"""
        waits = {j.data.get("change_id"): j.data.get("waits_for", []) for j in self.siblings(wi) if j.step == "queued"}
        seen, todo = set(), [w.data.get("change_id")]
        while todo:
            if (c := todo.pop()) in seen:
                continue
            seen.add(c)
            todo += waits.get(c, [])
        return wi.data.get("change_id") in seen

    def skipped(self, wi: WorkItem) -> str:
        """Kilit olmasın diye uygulanmayan bağımlılık insana yazılır; sessizce yok sayılmaz."""
        ids = [f"#{n}" for n in wi.data.get("depends_on") or {} if (w := self.store.by_issue(wi.repo, int(n))) and (w.state, w.step) != ("deployed_test", "done") and self.waits_on(w, wi)]
        return f"**⚠️ {', '.join(ids)} beklenmeyecek:** o iş zaten bu işin bitmesini bekliyor. Onaylarsanız önce bu iş yapılır; istediğiniz bu değilse `/revise` yazın." if ids else ""

    def depends_text(self, wi: WorkItem) -> str:
        """Onaylayanın göreceği satır; agent'ın yazdığı açıklamaya bırakılmaz."""
        rows = self.unmet(wi)
        if not rows and "amend" in wi.data and (skipped := self.skipped(wi)):
            return skipped
        return "" if not rows else "\n".join(
            f"**⏸️ Önce #{n} bitmeli** ({'insan istedi' if d['by'] == 'human' else 'agent önerdi'}): {d['reason']}" for n, d, _ in rows) + (
            "\n\nOnaylarsanız bu iş o zamana kadar başlamaz. İstemiyorsanız `/revise bağımlılığı kaldır` yazın.")

    def waits_for_jobs(self, wi: WorkItem, rows: list[tuple[str, dict, WorkItem]]) -> None:
        """Onaylı iş, beklediği iş bitene kadar başlamaz; süre sınırı yoktur. Beklenen iş park ya da iptal olursa insana bir kez yazılır, karar onundur."""
        ids = sorted(w.data["change_id"] for _, _, w in rows if w.data.get("change_id"))
        told = {n: w.state if w.state in ("parked", "cancelled") else "running" for n, _, w in rows}
        if wi.data.get("depends_told") != told:
            old, wi.data["depends_told"] = wi.data.get("depends_told") or {}, told
            new = {s: ", ".join(f"#{n}" for n in told if told[n] == s and old.get(n) != s) for s in ("running", "parked", "cancelled")}
            lines = [f"⏸️ Bu iş {new['running']} bitince başlayacak: " + " ".join(d["reason"] for n, d, _ in rows if f"#{n}" in new["running"].split(", "))] if new["running"] else []
            if new["parked"]:
                lines.append(f"⚠️ Beklenen iş park edilmiş: {new['parked']}. O iş sürdürülene kadar bu iş de bekler.")
            if new["cancelled"]:
                lines.append(f"⚠️ Beklenen iş iptal edildi: {new['cancelled']}. Karar sizin: bu iş onsuz yapılacaksa `/revise bağımlılığı kaldır` yazın, yapılmayacaksa bu issue'yu kapatın.")
            if lines:
                self.comment(wi.repo, wi.issue, "\n\n".join(lines) + ("" if new["cancelled"] else "\n\nBeklemesin istiyorsanız `/revise bağımlılığı kaldır` yazın."))
            self.label(wi.repo, wi.issue, remove=["needs:product"])
            if add := [label for s, label in (("cancelled", "needs:product"), ("parked", "needs:technical")) if s in told.values()]:
                self.label(wi.repo, wi.issue, add=add)
            self.store.audit(wi.id, "orchestrator", "queue.depends", {"on": told, "by": {n: d["by"] for n, d, _ in rows}})
        wi.data["waits_for"] = ids
        if (wi.state, wi.step) != ("spec", "queued"):
            return self.store.transition(wi, "spec", "queued", f"{DEPENDS}: " + ", ".join(f"#{n}" for n in told))
        self.store.save(wi)

    @staticmethod
    def place(wi: WorkItem) -> tuple[str, str]:
        """Sıradaki yeri: sıraya ilk girdiği ya da ilk onaylandığı an, hangisi önceyse. İkisi de yoksa en sondadır."""
        return min(wi.data.get("first_approved") or "9", wi.data.get("queued_at") or "9"), "" if not (wi.data.get("first_approved") or wi.data.get("queued_at")) else wi.id

    def loop(self, wi: WorkItem, ahead: dict[str, str]) -> list[str]:
        """Bu işi (dolaylı da olsa) bekleyen ve bu işin de beklediği change'ler. Yalnızca bu iş hepsinden öndeyse dolu döner: o geçer, ötekiler bekler."""
        jobs = {w.data["change_id"]: w for w in self.siblings(wi) if w.step == "queued" and w.data.get("change_id")}
        mine, edges = wi.data["change_id"], {}

        def reach(start) -> set[str]:
            seen, todo = set(), list(start)
            while todo:
                if (c := todo.pop()) in seen:
                    continue
                seen.add(c)
                if c in jobs and c not in edges:
                    edges[c] = set(self.ahead(jobs[c]))
                todo += edges.get(c, ())
            return seen
        if not any(c in jobs for c in ahead):
            return []
        ring = sorted(c for c in reach(ahead) if c in jobs and mine in reach(edges[c]))
        return ring if all(self.place(wi) < self.place(jobs[c]) for c in ring) else []

    def unqueued(self, wi: WorkItem) -> str:
        """İşin sıradan neden çıktığı: beklenen iş her zaman bitmiş olmaz (conduit-hub#415), kayıt gerçeği söyler."""
        left = [w for w in self.siblings(wi) if w.data.get("change_id") in wi.data.get("waits_for", [])]
        if not left:
            return "beklenen iş bitti"
        return "beklemeye gerek kalmadı; hâlâ süren: " + ", ".join(f"#{w.issue}" for w in left) + (" (karşılıklı bekleme çözüldü, bu iş önce geçti)" if wi.data.get("loop_told") else " (yalnızca ayrı gereksinimler ekliyor ya da insan bağımlılığı kaldırdı)")

    def holding(self, wi: WorkItem) -> int:
        """Bu iş bitmeden başlayamayan işlerin sayısı; onları bekleyenler de sayılır."""
        waits = {w.data.get("change_id"): set(w.data.get("waits_for", [])) for w in self.siblings(wi) if w.step == "queued"}
        held: set[str] = set()
        while new := {c for c, on in waits.items() if c not in held and on & (held | {wi.data.get("change_id")})}:
            held |= new
        return len(held)

    NEAR = (("build", "ci"), ("verify", ""), ("verify", "holdout"), ("verify", "stack"), ("verify", "gate"))   # bitmeye yakın adımlar, sırasıyla

    RESOLVING = (("build", ""), ("verify", "test_fix"))   # main'i aldı, conflict'i agent çözüyor (`merging_main`)

    def near(self, wi: WorkItem) -> int:
        """İşin bitmeye yakınlığı: `NEAR` içindeki yeri; değilse -1. Main alırken çıkan conflict'i çözülen iş, ci'daki iş gibi sırasını korur:
        yoksa sıradan düşer ve arkasındaki de main alır (conduit-hub#530, #529 ve #533: 71 saniyede üçü de aldı)."""
        at = (wi.state, wi.step)
        if at == ("intent", "") and (a := wi.data.get("amend") or {}).get("from") == "verify" and "head" in a:
            # biten işe göre spec'i gözden geçiriliyor (`notes_due`), birkaç dakikada verify'a döner: arkasındaki öne geçmez (conduit-hub#570 bu arada boşa main aldı)
            return self.NEAR.index(("verify", ""))
        return self.NEAR.index(at) if at in self.NEAR else 0 if at in self.RESOLVING and wi.data.get("merging_main") else -1

    def turn_of(self, wi: WorkItem) -> tuple:
        """Bitmeye yakın işin merge sırasındaki yeri; büyük olan önce geçer: sırada bekleme süresi dolan, çok iş bekleten, çok kez main almış, ileri adımda olan, önce onaylanan."""
        when, wid = self.place(wi)
        limit = self.policy.limits["orchestrator"].get("merge_yield_minutes", 0) * 60
        return wi.data.get("yield_spent", 0) > limit, self.holding(wi), wi.data.get("rounds", {}).get("refresh", 0), self.near(wi), tuple(-ord(c) for c in f"{when} {wid or wi.id}")

    def yields(self, wi: WorkItem) -> bool:
        """Bu iş, bitmeye yakın başka bir işi bekler mi: her merge ötekileri yeniden test ettirir (conduit-hub#250, #494: altı kez main aldı).
        Main'in gerisindeyse yalnızca sırası gelince main alır; o ana kadar önündekiler merge olur ve main bir kez alınır.
        Günceldiyse hemen merge olur; ci'ı geçmiş ve daha çok iş bekleten ya da `merge_turns_after` kez main almış güncel bir iş varsa ona yol verir.
        Sırada toplam en çok `merge_yield_minutes` bekler (conduit-hub#571, her işi ayrı ayrı bekleyip 45 dakika durdu), sonra öne geçer; 0 kapatır. Yalnızca PR set'ten hiçbir PR merge olmamışken çağrılır."""
        lim = self.policy.limits["orchestrator"]
        limit, tired = lim.get("merge_yield_minutes", 0) * 60, lim.get("merge_turns_after", 0)
        last, now = wi.data.pop("yield_at", None), time.time()
        if not limit:
            return False
        if last:   # yalnızca beklenen süre sayılır: arada koşan inceleme ya da kapalı kalan orchestrator değil
            wi.data["yield_spent"] = wi.data.get("yield_spent", 0) + min(now - last, 120)
        mine = self.turn_of(wi)
        if mine[0]:
            return self.waits_for_running(wi, now)
        ahead = sorted(((t, w) for w in self.siblings(wi) if self.near(w) >= 0 and (w.data.get("stack") or {}).get("on") != wi.id and (t := self.turn_of(w)) > mine), key=lambda x: x[0], reverse=True)
        late = bool(ahead and self.behind(wi))
        for (_, n, rounds, at, _), w in ahead:
            # güncel ve hazır iş, ci'ı daha süren bir işi yalnızca iş beklettiği için beklemez (conduit-hub#533 ve #534, 10 dakika boşa bekledi)
            if not late and (not (n > mine[1] and at > 0 and w.state == "verify" or tired and rounds >= tired and rounds > mine[2]) or self.behind(w)):
                continue   # bu iş güncel, öteki nasıl olsa main alıp yeniden koşacak: yol vermek kazandırmaz (conduit-hub#373, 16 dakika boşa bekledi)
            seen = wi.data.setdefault("yielded", {})
            if w.id not in seen:
                seen[w.id] = now
                self.store.audit(wi.id, "orchestrator", "merge.yielded", {"to": w.issue, "holding": n, "mine": mine[1], "behind": late, "refreshes": [rounds, mine[2]], "waited": round(wi.data.get("yield_spent", 0))})
                why = f"{n} işi bekletiyor" if n > mine[1] else f"main'i {rounds} kez aldı" if rounds > mine[2] else "merge sırasında önde"
                self.comment(wi.repo, wi.issue, f"⏳ #{w.issue} bitmeye yakın ve {why}; önce o merge olacak. Bu iş sırada toplam en çok {limit // 60} dakika bekler, sonra kendiliğinden sürer.")
            wi.data["yield_at"] = now
            self.store.save(wi)
            return True
        return False

    def waits_for_running(self, wi: WorkItem, now: float) -> bool:
        """Bekleme süresi dolmuş iş sırada ilk olur, ama güncel main'i almış ve daha önce incelemeden geçmiş bir iş yeniden sınanırken main almaz: o merge olunca
        nasıl olsa bir daha alacaktı (conduit-hub#646, #648'den iki dakika sonra). Yalnızca o tur beklenir: süresi dolana öteki işler yol verir."""
        if not (run := [w for w in self.siblings(wi) if self.near(w) >= 0 and w.data.get("reviewed") and w.data.get("rounds", {}).get("refresh")]) or not self.behind(wi):
            return False
        if not (run := [w for w in run if not self.behind(w)]):
            return False
        seen = wi.data.setdefault("yielded", {})
        if (key := f"{run[0].id}:running") not in seen:
            seen[key] = now
            self.store.audit(wi.id, "orchestrator", "merge.yielded", {"to": run[0].issue, "running": True, "waited": round(wi.data.get("yield_spent", 0))})
        wi.data["yield_at"] = now
        self.store.save(wi)
        return True

    def siblings(self, wi: WorkItem) -> list[WorkItem]:
        """Aynı hub'da süren öteki işler; park edilenler de sayılır."""
        return [w for w in self.store.all() if w.repo == wi.repo and w.id != wi.id and w.state != "cancelled" and w.step != "done"]

    def taken_ids(self, wi: WorkItem, repo: Repo) -> set[str]:
        """Başka işlerin kullandığı change adları: süren işler, main'deki change'ler ve arşiv."""
        ids = {w.data["change_id"] for w in self.siblings(wi) if w.data.get("change_id")}
        return ids | {re.sub(r"^\d{4}-\d\d-\d\d-", "", m[1]) for f in repo.files("origin/main") if (m := re.match(r"openspec/changes/(?:archive/)?([^/]+)/", f))}

    def queued(self, wi: WorkItem, state: str) -> bool:
        """Aynı capability'de tek change sürer: önce başlayan iş arşivlenene kadar bu iş agent harcamadan bekler. True: bekliyor."""
        if state == "spec" and (rows := self.unmet(wi)):   # spec yazılır ve onaylanır; yalnızca test ve kod bekler
            self.waits_for_jobs(wi, rows)
            return True
        ahead = self.ahead(wi)
        if ring := self.loop(wi, ahead):
            ahead = {c: cap for c, cap in ahead.items() if c not in ring}
            if wi.data.get("loop_told") != ring:
                wi.data["loop_told"] = ring
                issues = [f"#{w.issue}" for w in self.siblings(wi) if w.data.get("change_id") in ring]
                self.store.audit(wi.id, "orchestrator", "queue.loop_broken", {"changes": ring, "issues": issues})
                self.comment(wi.repo, wi.issue, f"🔁 Bu iş ile {', '.join(issues)} birbirini bekliyordu. Sırada önce olan bu iş geçti; ötekiler bunun bitmesini bekler.")
        if not ahead:
            return False
        wi.data.setdefault("queued_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        if wi.data.get("waits_for") != sorted(ahead):
            wi.data["waits_for"] = sorted(ahead)
            self.store.save(wi)
        if (wi.state, wi.step) != (state, "queued"):
            jobs = {w.data.get("change_id"): w for w in self.store.all() if w.repo == wi.repo}
            names = ", ".join(f"`{cap}` ({f'#{jobs[c].issue}' if c in jobs else c})" for c, cap in ahead.items())
            dead = [c for c in ahead if c in jobs and jobs[c].state == "cancelled" and not jobs[c].step]
            held = [f"#{jobs[c].issue}" for c in ahead if c in jobs and jobs[c].state == "parked"]
            self.comment(wi.repo, wi.issue, f"⏳ Aynı konuda süren bir iş var: {names}. Bu iş o bitince kendiliğinden sürer."
                         + (f"\n\n⚠️ Şu change'lerin işi iptal edilmiş, ama change main'de duruyor: {', '.join(f'`openspec/changes/{c}/`' for c in dead)}. Bir insan PR'ıyla silinmeden bu iş ilerlemez." if dead else "")
                         + (f"\n\n⚠️ Beklenen iş park edilmiş: {', '.join(held)}. O iş sürdürülmeden ya da kapatılmadan bu iş ilerlemez." if held else ""))
            if dead or held:
                self.label(wi.repo, wi.issue, add=["needs:technical"])
            self.label(wi.repo, wi.issue, remove=["needs:product"])
            self.store.transition(wi, state, "queued", "aynı capability'de süren iş: " + ", ".join(ahead))
        return True

    def s_intent(self, wi: WorkItem, issue: dict) -> None:
        branch = f"wi/{wi.id}/spec"
        if wi.step == "queued":
            for when, ev in self.product_events(wi):   # sıra beklerken gelen düzeltme isteği sıranın gelmesini beklemez (conduit-hub#299)
                if (ev.get("body") or "").strip().startswith("/revise"):
                    return self.revise(wi, when, ev)
            if self.queued(wi, "intent"):
                return
            if self.stale_spec(wi, self.repo(wi.repo)):   # beklenen iş aynı capability'nin spec'ini değiştirdi
                return self.store.transition(wi, "intent", "", "beklenen iş bitti, spec güncel hâle göre yazılıyor")
            self.dispatch_gate(wi, wi.data["spec_pr"])
            self.clear_wait(wi)
            return self.store.transition(wi, "intent", "lint", self.unqueued(wi))
        if wi.step == "waiting_answer":
            new = self.human_comments(wi, wi.data.get("asked_after", 0))
            if new:
                self.label(wi.repo, wi.issue, remove=["needs:product"])
                self.intervention(wi, "soruya cevap", new[0]["user"], new[0].get("created_at", ""))
                self.store.transition(wi, "intent", "", "cevap geldi")
            return
        if wi.step == "lint":
            sha = wi.data["spec_head"]
            if self.regate(wi, wi.data["spec_pr"]):
                return
            st = self.status(wi.repo, sha, self.policy.identity["status_contexts"]["intent_lint"])
            since = wi.data.get("gate_dispatched")
            if st is None or (since and st.get("created_at") and ts(st["created_at"]) < ts(since).replace(microsecond=0)):   # sıradan çıkan iş eski sonucu okumaz
                if self.waited_too_long(wi, "lint"):
                    self.park(wi, "intent-lint sonucu beklenen sürede gelmedi (factory-checks workflow'una bakın)", resume_at="lint")
                else:
                    self.store.save(wi)
                return
            self.clear_wait(wi)
            if st["state"] == "success":
                warn = self.show_behavior(wi)
                wi.data["spec_ready"] = time.time()
                self.store.transition(wi, "spec", "", "intent-lint geçti")
                self.label(wi.repo, wi.issue, add=["needs:product"])
                cmd = self.policy.identity["approve_command"]
                how = "*Review changes → Approve* seçin" if self.policy.identity.get("mode") == "apps" else f"*Review changes → Comment* ile `{cmd}` yazın"
                self.comment(wi.repo, wi.issue, f"📝 Spec hazır: #{wi.data['spec_pr']}. **Nokta 1 onayı bekleniyor.**\n\n"
                             f"- Onaylamak için PR'da {how}.\n"
                             f"- Düzeltme istemek için PR'a ya da bu issue'ya `/revise <istenen değişiklik>` yazın." + warn + (f"\n\n{top}" if (top := self.depends_text(wi)) else "") + self.since_approval(wi))
                return
            if self.queued(wi, "intent"):   # öteki iş, kontrol istendikten sonra main'e girmiş
                return
            fb = self.gate_comment(wi.repo, wi.data["spec_pr"], sha) or st.get("description", "")
            self.lint_failed(wi, fb)
            if self.bump(wi, "intent", "intent-lint başarısız. Rapor:\n\n" + fb):
                self.store.transition(wi, "intent", "", "intent-lint başarısız")
            return
        # step '': intent agent session'ı
        wi.data["title"] = issue["title"]
        issue_md = self.issue_text(wi, issue)
        wi.data["ask"] = (issue["body"] or "")[:2000]
        self.store.save(wi)   # aynı anda başlayan işin agent'ı bu isteği okuyabilsin
        repo = self.repo(wi.repo)
        repo.sync()
        fy = self.factory_yaml(repo)
        cap = factory_yaml.project_budget(fy)
        if cap is not None and not wi.cost_usd and (spent := self.store.project_cost(wi.project)) >= cap:
            return self.park(wi, f"proje bütçesi doldu: {spent:.2f} / {cap:.2f} USD (`budgets.project_usd`). Yeni iş başlamaz; başlamış işler sürer.")
        wi.data["multi"] = is_multi_repo(fy)
        existing = wi.data.get("change_id")
        stale = bool(existing) and self.stale_spec(wi, repo)
        active, due = {str(w.issue) for w in self.siblings(wi)}, interactions.due(self, wi)
        others = [f"- #{w.issue} `{w.data.get('change_id') or 'spec yazılıyor'}`: {w.data.get('title', '')}" for w in self.siblings(wi)]
        jobs = interactions.specs(self, wi, repo)
        read = [n[5:-3] for n, text in jobs.items() if "Spec'i henüz yazılmadı." not in text[:400]]
        task = (f"Work item: `{wi.id}`. Issue numarası: {wi.issue}. Proje reposu: `{wi.repo.split('/')[1]}`.\n"
                f"Issue metni `input/issue.md` dosyasında. Proposal şablonu `input/proposal-template.md` dosyasında.\n"
                + (f"Proje birden çok repodan oluşuyor: {', '.join('`' + r + '`' for r in fy['repos'])}; hub `{fy['spec_home']}`. Hub `repo/`'dadır, ötekiler "
                   "`context/<repo>/` altında salt okunurdur (dosya listesi `input/context-tree.txt`). `repos` listesine ve `tasks.md`'ye yalnızca kodu değişecek "
                   "service repo'larını, bağımlı olunan önce gelecek sırayla yaz; görev numaraları repolar arasında tekrar etmez (ilk repo 1.x, ikinci 2.x). "
                   "Acceptance test'ler hub'dadır; hub'ı yalnızca kendi kodu değişecekse yaz.\n" if wi.data["multi"] else "")
                + (f"Bu iş için change klasörü zaten var: `repo/openspec/changes/{existing}/`. Onu düzelt; yeni klasör açma. "
                   "`outbox/pr.md`'yi spec'in son hâline göre baştan yaz: PR açıklaması onunla değişir.\n" if existing else "")
                + ("Bu change yazıldıktan sonra `repo/openspec/specs/` değişti. `MODIFIED` ve `REMOVED` bloklarını bugünkü spec metnine göre yeniden kur.\n" if stale else "")
                + ("\nProjede süren öteki işler (spec'leri main'de olmayabilir; change adlarını kullanma). Yazılmış spec'leri `input/jobs/<issue>.md` dosyalarındadır; bu işle etkileşenleri oku:\n" + "\n".join(others) + "\n" if others else "")
                + ("\nReviewer'ların açık bıraktığı bulgular `input/findings.md` dosyasındadır.\n" if (known := findings.listing(self, wi.repo)) else "")
                + interactions.task(due, (wi.data.get("stack") or {}).get("on"))
                + (f"\n## Product rolünün düzeltme isteği (onaya kadar geçerli)\n\n{wi.data['revise']}\n" if wi.data.get("revise") else "")
                + (f"\n## Önceki turdan geri bildirim\n\n{wi.data['feedback']}\n" if wi.data.get("feedback") else ""))
        res = self.session(wi, "intent-agent", task, {"issue.md": issue_md, "proposal-template.md": self.policy.template("openspec/proposal.md"), **({"findings.md": known + "\n"} if known else {}), **jobs},
                           branch=branch, **self.multi_args(wi, "intent-agent", wi.repo))
        if res is None:
            return
        if res.request["type"] == "blocked":
            qs = res.request.get("questions") or [res.request.get("reason", "(soru yazılmadı)")]
            last = max([c["id"] for c in self.gh.paginate(f"repos/{wi.repo}/issues/{wi.issue}/comments")] or [0])
            self.comment(wi.repo, wi.issue, ASKED + " Cevapları bu issue'ya yorum olarak yazın:\n\n" + "\n".join(f"{i}. {q}" for i, q in enumerate(qs, 1)))
            wi.data["asked_after"] = last + 1
            self.label(wi.repo, wi.issue, add=["needs:product"])
            return self.store.transition(wi, "intent", "waiting_answer", "açık soru")
        if due and res.request["type"] == "done" and not (res.changed or res.violations) and (not stale or not wi.data.get("spec_head") or not self.rules_changed(wi, repo)) and wi.data.get("amend", {"head": ""}).get("head") is not None:
            return self.notes_fit(wi, due, str(res.request.get("summary") or ""))   # yalnızca main ilerlemişse push yok: commit ve onay aynı kalır
        if res.violations or not (res.changed or stale):   # stale: branch'e yalnızca main'in alınması da bir değişikliktir
            msg = ("Yazma iznin olmayan yollara dokundun: " + ", ".join(res.violations)) if res.violations else "Hiçbir dosya değişmedi."
            if self.bump(wi, "intent", msg):
                self.store.save(wi)
            return
        ids = {m.group(1) for p in res.changed if (m := re.match(r"^openspec/changes/([^/]+)/", p))} or {existing}
        if len(ids) != 1 or (existing and ids != {existing}):
            if self.bump(wi, "intent", f"Tek bir change klasörüne yazmalısın; dokunulan klasörler: {sorted(ids)}"):
                self.store.save(wi)
            return
        if not existing and ids & self.taken_ids(wi, repo):
            if self.bump(wi, "intent", f"`{next(iter(ids))}` adını başka bir iş kullanıyor ya da kullanmış; change klasörüne başka bir ad ver."):
                self.store.save(wi)
            return
        if why := self.read_depends(wi, res.workspace, next(iter(ids))):
            if self.bump(wi, "intent", why):
                self.store.save(wi)
            return
        wi.data["change_id"] = ids.pop()
        if wi.data.get("stack"):   # değişen spec test ve kod ister; stack'teki branch'te agent yazmaz
            with self.exclusive():
                stack.drop(self, wi, "gözden geçirme spec'i değiştirdi", move=False)
        with self.exclusive():
            self.free_numbers(wi, repo, res)
        self.tidy_proposal(wi, res)
        sha = sessions.push(res, repo, branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"spec: {wi.data['change_id']}", policy=self.policy, token=self.role_token(res.role, wi.repo), refresh=stale)
        if sha is None:
            sha = repo.sha(f"origin/{branch}")
        body = (f"{top}\n\n" if (top := self.depends_text(wi)) else "") + (res.pr_body or f"`{wi.data['change_id']}` change'i.") + f"\n\nIntent: #{wi.issue}\nWork item: `{wi.id}`\n"
        if not wi.data.get("spec_pr"):
            wi.data["spec_pr"] = self.open_pr(res.role, wi.repo, branch, f"spec: {issue['title']}", body)
        elif res.pr_body:   # onaycı spec'in son hâlinin özetini okur
            self.role_gh(res.role, wi.repo).patch(f"repos/{wi.repo}/pulls/{wi.data['spec_pr']}", {"body": body})
        wi.data["spec_head"], wi.data["feedback"] = sha, ""
        self.notes_read(wi, due, changed=True)
        wi.data["active"] = sorted(active | set(wi.data.get("active", [])))
        wi.data["specs_read"] = sorted(set(read) | set(wi.data.get("specs_read", [])))
        if res.pr_body:
            wi.data["interactions"] = interactions.parse(res.pr_body, active)
            fixes = findings.refs(interactions.section(res.pr_body, interactions.COVERED))
            wi.data["fixes"] = {n: sorted({*fixes.get(n, []), *(wi.data.get("fixes") or {}).get(n, [])}) for n in {*fixes, *(wi.data.get("fixes") or {})}}
        if self.queued(wi, "intent"):
            return
        self.dispatch_gate(wi, wi.data["spec_pr"])  # public repoda pull_request_target engellidir; kontrolleri orchestrator ister
        self.clear_wait(wi)
        self.store.transition(wi, "intent", "lint", f"spec push edildi ({sha[:7]})")

    def notes_read(self, wi: WorkItem, due: list, changed: bool = False) -> None:
        if due:
            wi.data["notes_seen"] = sorted({*wi.data.get("notes_seen", []), *(str(w.issue) for w, _ in due)})
            self.store.audit(wi.id, "orchestrator", "interactions.reviewed", {"issues": [w.issue for w, _ in due], "changed": changed})

    def notes_fit(self, wi: WorkItem, due: list, why: str = "") -> None:
        """Biten iş bu spec'i değiştirmiyor: iş, onay istemeden kaldığı yerden sürer."""
        self.notes_read(wi, due)
        wi.data["feedback"] = ""
        self.comment(wi.repo, wi.issue, "🔗 " + interactions.told(wi, due) + "; bu işin spec'i ona zaten uyuyor. İş kaldığı yerden sürüyor."
                     + ("\n\n> " + why[:800].replace("\n", "\n> ") if why else ""))
        if not wi.data.get("spec_head"):   # onaylı spec merge'den önce gözden geçirilmişti (`notes_due`)
            amend = wi.data.pop("amend")
            wi.data.update(spec_pr=amend["pr"], spec_head=amend["head"])
            if amend["from"] == "build":   # kırmızı CI'dan gelindi: biten işin kodu alınır ve yeniden koşulur, sonra coder bakar
                wi.data["hub_ahead"] = self.multi(wi)
                return self.store.transition(wi, "build", "ci", "biten iş spec'i değiştirmiyor")
            return self.store.transition(wi, amend["from"], "", "biten iş spec'i değiştirmiyor")
        if wi.data.get("approved_sha") == wi.data["spec_head"]:   # onay aynı commit için duruyor
            return self.store.transition(wi, "spec", "queued", "biten iş spec'i değiştirmiyor, onay geçerli")
        self.label(wi.repo, wi.issue, add=["needs:product"])
        self.store.transition(wi, "spec", "", "biten iş spec'i değiştirmiyor")

    def main_before_notes(self, wi: WorkItem) -> bool:
        """Merge sırası gelen iş, biten işin arşivini ve spec gözden geçirmesini beklemeden main'i alır: ci o sırada koşar, spec'e ci'dan sonra ve yine merge'den
        önce bakılır (conduit-hub#643 merge olduktan sonra sırada bekleyen beş iş 3 dakika boş durdu). Gözden geçirme spec'i değiştirirse bu ci yinelenir:
        kod yazıldıktan sonraki 71 gözden geçirmenin 10'unda değişti (27–30 Aralık). Sırası gelmeyen iş beklerken gözden geçirilir. True: iş başka adıma geçti."""
        if not (self.policy.limits["rounds"].get("interactions") and (interactions.closing(self, wi) or interactions.due(self, wi))):
            return False
        with self.exclusive():
            if self.others_merging(wi) or not self.behind(wi) or self.yields(wi):
                return False
            return self.refresh(wi)

    def notes_due(self, wi: WorkItem) -> bool:
        """Merge'den önce: etkileşimi yazılmış bir iş bu arada bittiyse onaylı spec bir kez gözden geçirilir. True: iş bekliyor ya da başka adımda."""
        if not (cap := self.policy.limits["rounds"].get("interactions", 0)):
            return False
        if interactions.closing(self, wi):
            self.store.save(wi)
            return True
        if not (due := interactions.due(self, wi)):
            return False
        if (n := wi.data.get("note_rounds", 0)) >= cap:
            self.notes_read(wi, due)
            self.comment(wi.repo, wi.issue, "🔗 " + ", ".join(f"#{w.issue}" for w, _ in due) + " bitti, ama gözden geçirme sınırı doldu (`rounds.interactions`). Bu iş ona göre güncellenmeden sürüyor:\n\n"
                         + "\n".join(f"- #{w.issue}: {t}" for w, t in due))
            return False
        wi.data["note_rounds"] = n + 1
        why = "\n".join(f"{interactions.told(wi, [(w, t)])}: {t}" for w, t in due)
        wi.data["amend"] = {"from": wi.state, "why": why, "pr": wi.data["spec_pr"], "head": wi.data["spec_head"], "after": None, "new": True}
        wi.data.update(spec_pr=None, spec_head="", revise="", todo=[], feedback="Bu change onaylanmıştı, main'dedir ve kodu yazıldı. Yalnızca aşağıdaki etkileşim için değiştir; repo listesine ve ilgisiz senaryolara "
                       "dokunma. Değiştirirsen `outbox/pr.md`'nin ilk bölümünde farkı kısaca yaz: insan yalnızca onu onaylayacak.")
        for k in ("regate", "gate_dispatched", "no_change"):
            wi.data.pop(k, None)
        self.clear_wait(wi)
        self.comment(wi.repo, wi.issue, "🔗 " + interactions.told(wi, due) + ". Bu işin spec'i ona göre gözden geçiriliyor; değişiklik gerekmezse iş kendiliğinden sürer, gerekirse yalnızca farkı onaylarsınız.\n\n> "
                     + why.replace("\n", "\n> "))
        self.store.transition(wi, "intent", "", "etkileşimi olan iş bitti, spec gözden geçiriliyor")
        return True

    PR_ONLY = ("Kapsanan bulgular", "Agent'ın kararları", "Süren işlerle etkileşim", "İnsandan beklenen")

    def tidy_proposal(self, wi: WorkItem, res: sessions.SessionResult) -> None:
        """PR açıklamasının bölümü proposal.md'ye de yazıldıysa oradan çıkarılır; yoksa intent-lint spec'i yalnızca bu yüzden geri döndürür (conduit-hub#459).
        Bölüm PR açıklamasında yoksa dokunulmaz: bilgi kaybolmaz, lint söyler."""
        f = res.workspace / "repo" / "openspec" / "changes" / wi.data["change_id"] / "proposal.md"
        if not f.is_file():
            return
        text, gone = f.read_text(encoding="utf-8"), []
        for head in self.PR_ONLY:
            mark = rf"^## {re.escape(head)}[ \t]*$"
            if head in (res.pr_body or "") and (new := re.sub(mark + r"\n(?:(?!## ).*(?:\n|\Z))*", "", text, flags=re.M)) != text:
                text, gone = new, [*gone, head]
        if gone:
            f.write_text(text.rstrip() + "\n", encoding="utf-8", newline="\n")
            self.store.audit(wi.id, "orchestrator", "proposal.tidied", {"sections": gone})

    def free_numbers(self, wi: WorkItem, repo: Repo, res: sessions.SessionResult) -> None:
        """Aynı anda yazılan iki spec aynı senaryo numarasını seçebilir; ilki merge olunca ötekinin onayı yalnızca numara yüzünden düşerdi.
        Çakışan capability'de bu change'in yeni senaryoları, süren işlerin ve main'in son numarasından sonrasına kaydırılır."""
        def at(ref: str, *paths: str) -> set[str]:
            return set(re.findall(r"AC-[a-z0-9-]+-\d{3}(?!\d)", repo.git("grep", "-hE", "AC-[a-z0-9-]+-[0-9]{3}", ref, "--", *paths, check=False)))
        root = res.workspace / "repo" / "openspec" / "changes" / wi.data["change_id"]
        files = [p for p in root.rglob("*") if p.is_file()]
        own = f"openspec/changes/{wi.data['change_id']}"
        main = at("origin/main", "openspec/specs", "openspec/changes/archive", own)   # kendi onaylı numaraları değişmez
        held = at("origin/main", "openspec/changes", ":(exclude)openspec/changes/archive", f":(exclude){own}")
        for w in self.siblings(wi):
            held |= set(w.data.get("new_ids", []))   # seçilmiş ama henüz push edilmemiş numaralar
            if w.data.get("change_id") and repo.has_branch(f"wi/{w.id}/spec"):
                held |= at(f"origin/wi/{w.id}/spec", f"openspec/changes/{w.data['change_id']}/specs/")
        held -= main
        mine = {i for p in files if p.parent.parent.name == "specs" for i in re.findall(r"#### Scenario: (AC-[a-z0-9-]+-\d{3})(?!\d)", p.read_text(encoding="utf-8"))} - main
        new: dict[str, str] = {}
        for cap in {i[:-4] for i in mine & held}:
            start = max(int(i[-3:]) for i in main | held if i[:-4] == cap)
            new |= {i: f"{cap}-{start + n:03d}" for n, i in enumerate(sorted(i for i in mine if i[:-4] == cap), 1)}
        wi.data["new_ids"] = sorted(new.get(i, i) for i in mine)
        self.store.save(wi)
        if not new:
            return

        def rename(text: str) -> str:   # "`AC-x-020`–`028`" ve "`AC-x-001`, `002`" kısaltmaları da izlenir
            def one(m: re.Match) -> str:
                cap = m[1][:-4]
                return new.get(m[1], m[1]) + re.sub(r"\d{3}", lambda n: new.get(f"{cap}-{n[0]}", f"-{n[0]}")[-3:], m[2])
            return re.sub(r"(AC-[a-z0-9-]+-\d{3})(?!\d)((?:[`,–—\- ]{1,6}\d{3}(?![\d.]))*)", one, text)
        for p in files:
            old = p.read_bytes().decode("utf-8")
            if (now := rename(old)) != old:
                p.write_bytes(now.encode("utf-8"))
                if (rel := p.relative_to(res.workspace / "repo").as_posix()) not in res.changed:
                    res.changed.append(rel)
        res.pr_body = rename(res.pr_body) if res.pr_body else res.pr_body
        self.store.audit(wi.id, "orchestrator", "scenarios.renumbered", {"ids": new})

    def lint_failed(self, wi: WorkItem, report: str) -> None:
        """Spec'in hangi kurallardan döndüğü audit log'a yazılır; PR yorumu sonraki koşuda üzerine yazıldığı için orada kalmaz."""
        rows = re.findall(r"^\| ❌ \| `([\w-]+)` \| (.*?) \|", report.partition("intent-lint: ")[2], re.M)
        self.store.audit(wi.id, "orchestrator", "intent_lint.failed", {"sha": wi.data.get("spec_head", ""), "rules": [{"rule": r, "message": m[:300]} for r, m in rows]})

    def gate_set(self, wi: WorkItem, left: list[str]) -> None:
        """Merge edilecek PR'ların hepsinde gate-policy ister: kalan PR'lardaki sorun, ilk merge'den önce görülür (conduit-hub#97'de set yarım kaldı)."""
        for full in left:
            self.dispatch_gate(wi, self.pr_field(wi, full, "work_pr"), full)
        wi.data["set_gates"] = True

    def set_blocker(self, wi: WorkItem, later: list[str]) -> str | None:
        """Sırası gelmemiş PR'larda merge order dışında kalan bir kural varsa o repo; yoksa "". None: sonuç bekleniyor."""
        for full in later:
            n, head = self.pr_field(wi, full, "work_pr"), self.pr_field(wi, full, "work_head")
            ok = self.gate_ok(wi, head, n, full)
            if ok is None:
                return None
            if not ok and set(re.findall(r"^\| ❌ \| `([\w-]+)`", self.gate_comment(full, n, head), re.M)) - {"merge-order"}:
                return full
        return ""

    def gate_comment(self, repo: str, pr: int, sha: str = "") -> str:
        """gate-policy'nin PR yorumu. Yorum status'ten sonra yazılır; `sha` verilirse o commit'in raporu kısa süre beklenir."""
        for attempt in range(6 if sha else 1):
            if attempt:
                time.sleep(3)
            for c in self.gh.paginate(f"repos/{repo}/issues/{pr}/comments"):
                if "<!-- factory:gate-policy -->" in (c["body"] or "") and (not sha or f"head `{sha[:7]}`" in c["body"]):
                    return c["body"]
        return ""

    # --- spec: nokta 1 onayı ------------------------------------------------------------------
    def s_spec(self, wi: WorkItem, issue: dict) -> None:
        pr_no, sha = wi.data["spec_pr"], wi.data["spec_head"]
        pr = self.gh.get(f"repos/{wi.repo}/pulls/{pr_no}")
        if pr["merged"]:
            wi.data.update(feedback="", revise="", gate_dispatched=None)
            self.label(wi.repo, wi.issue, remove=["needs:product"])
            if "amend" in wi.data:
                return self.amended(wi)
            return self.store.transition(wi, "tests_red", "", "spec PR'ı merge oldu")
        if pr["state"] == "closed":
            return self.store.transition(wi, "cancelled", "", "spec PR'ı merge edilmeden kapatıldı")
        cmd = self.policy.identity["approve_command"]
        def review() -> bool:
            if not (self.policy.limits["rounds"].get("interactions") and interactions.due(self, wi)):
                return False
            self.label(wi.repo, wi.issue, remove=["needs:product"])
            self.clear_wait(wi)
            self.store.transition(wi, "intent", "", "etkileşimi olan iş bitti, spec gözden geçiriliyor")
            return True
        if wi.step == "" and not self.unmet(wi) and review():
            return
        if wi.step == "queued":
            for when, ev in self.product_events(wi):   # bekleyen onaylı işin düzeltmesi (ör. bağımlılığın kaldırılması) sırayı beklemez
                if (ev.get("body") or "").strip().startswith("/revise"):
                    return self.revise(wi, when, ev)
            if self.queued(wi, "spec") or review():   # sırada bekleyen iş her biten işten sonra değil, sırası gelince bir kez incelenir (conduit-hub#373)
                return
            if "amend" not in wi.data and self.rules_changed(wi, self.repo(wi.repo)):   # yalnızca yeni senaryo ekleyen spec'i intent-lint bayat saymaz (conduit-hub#164)
                self.comment(wi.repo, wi.issue, "🔄 Beklenen iş aynı konunun spec'ini değiştirdi; bu işin spec'i güncel hâle göre gözden geçiriliyor. İçerik değişirse yalnızca farkı onaylarsınız.")
                self.clear_wait(wi)
                return self.store.transition(wi, "intent", "", "beklenen iş bitti, spec güncel hâle göre yazılıyor")
            self.dispatch_gate(wi, pr_no)
            self.clear_wait(wi)
            return self.store.transition(wi, "spec", "gate", self.unqueued(wi))
        if wi.step == "gate":
            ok = self.gate_ok(wi, sha, pr_no)
            green = self.checks_green(wi.repo, sha)
            if ok is None or green is None:
                if self.waited_too_long(wi, "gate"):
                    self.park(wi, "gate-policy ya da ci sonucu beklenen sürede gelmedi", resume_at="gate")
                else:
                    self.store.save(wi)
                return
            self.clear_wait(wi)
            if ok and green:
                if wi.data.get("approval_audited") != sha:   # merge yeniden denenirse onay bir kez yazılır
                    self.store.audit(wi.id, wi.data.get("approved_actor") or f"human:{wi.data.get('approved_by')}", "point1.approved", {"pr": pr_no, "sha": sha} | wi.data.get("approval", {}))
                    wi.data["approval_audited"] = sha
                with self.exclusive():   # aynı capability'deki iki spec art arda merge olmaz
                    if not self.queued(wi, "spec") and self.merge(wi, pr_no, f"spec: {wi.data['change_id']}", sha, "spec"):
                        self.store.save(wi)
                return
            lint = self.status(wi.repo, sha, self.policy.identity["status_contexts"]["intent_lint"])
            if lint and lint["state"] != "success" and self.queued(wi, "spec"):
                return
            if lint and lint["state"] != "success":   # onaydan sonra main'deki spec değişmiş olabilir: change yeniden yazılır ve yeni onay ister
                fb = self.gate_comment(wi.repo, pr_no, sha) or lint.get("description", "")
                self.lint_failed(wi, fb)
                if self.bump(wi, "intent", "Onaydan sonra intent-lint başarısız oldu. Rapor:\n\n" + fb):
                    self.comment(wi.repo, wi.issue, f"↩️ Onaydan sonra `intent-lint` başarısız oldu ({lint.get('description', '')}); spec yeniden yazılıyor ve yeni onay isteyecek.")
                    self.label(wi.repo, wi.issue, remove=["needs:product"])
                    self.store.transition(wi, "intent", "", "onaydan sonra intent-lint başarısız")
                return
            if (green and self.retry_gate(wi, pr_no, sha)) or (not green and self.rerun_ci(wi, wi.repo, sha)):
                return
            return self.park(wi, f"onaydan sonra spec PR'ı merge edilemedi: gate-policy={'geçti' if ok else 'başarısız'}, ci={'geçti' if green else 'başarısız'} (#{pr_no})", resume_at="gate")
        # onay ya da düzeltme isteği
        for when, ev in self.product_events(wi):
            body = (ev.get("body") or "").strip()
            if body.startswith("/revise"):
                return self.revise(wi, when, ev)
            approved = ev.get("state") == "APPROVED" or (body.startswith(cmd) and ev.get("commit_id"))
            if approved and ev.get("commit_id") == sha:
                wi.data["spec_seen"], wi.data["approved_by"], wi.data["approved_sha"] = when, ev["user"]["login"], sha
                wi.data["approved_actor"], tool = self.actor(ev["user"]), self.policy.delegate(ev["user"].get("id"))
                via = VIA.search(body)
                wi.data["approval"] = {"review": ev.get("id"), "url": ev.get("html_url"), "at": when} | ({"via": via[1]} if via else {}) | ({"for": tool["for"]} if tool else {})
                wi.data.setdefault("first_approved", when)
                wi.data.pop("regate", None)
                if self.queued(wi, "spec"):
                    return
                self.dispatch_gate(wi, pr_no)
                self.clear_wait(wi)
                return self.store.transition(wi, "spec", "gate", f"onay: {ev['user']['login']}")
        if self.regate(wi, pr_no):   # park edilmiş onaylı spec: onay daha önce okundu, yalnızca kontrol yenilenir
            self.store.transition(wi, "spec", "gate", f"onay daha önce verildi: {wi.data.get('approved_by')}")

    def product_events(self, wi: WorkItem) -> list[tuple[str, dict]]:
        """Product rolünün spec PR'ına ve issue'ya yazdığı, henüz işlenmemiş review ve yorumlar, eskiden yeniye."""
        pr_no, seen = wi.data["spec_pr"], wi.data.get("spec_seen", "")
        events = [(r["submitted_at"], r) for r in self.gh.paginate(f"repos/{wi.repo}/pulls/{pr_no}/reviews") if r.get("submitted_at")]
        events += [(c["created_at"], c) for c in self.gh.paginate(f"repos/{wi.repo}/issues/{pr_no}/comments")]
        events += [(c["created_at"], c) for c in self.human_comments(wi)]
        return [(when, ev) for when, ev in sorted(events, key=lambda e: e[0])
                if when > seen and MARK not in (ev.get("body") or "") and "product" in self.policy.human_roles(user_id=ev["user"]["id"], decides_only=True)]

    def revise(self, wi: WorkItem, when: str, ev: dict) -> None:
        wi.data["spec_seen"] = when
        wi.data["rounds"] = {}
        wi.data.pop("regate", None)
        wi.data["revise"] = (wi.data.get("revise", "") + f"\n- ({ev['user']['login']}) {ev['body'].strip()[len('/revise'):].strip()}").strip()
        wi.data["feedback"] = ""
        self.label(wi.repo, wi.issue, remove=["needs:product"])
        self.intervention(wi, "/revise", ev["user"], when)
        self.store.transition(wi, "intent", "", "düzeltme istendi")

    def amend_spec(self, wi: WorkItem, res: sessions.SessionResult) -> None:
        """Agent onaylı bir acceptance example'ın yanlış olduğunu söyledi (F3 `example_change`; çoğu zaman main'e giren başka bir iş davranışı
        değiştirmiştir). Intent agent change'i düzeltir, insan yalnızca farkı onaylar, iş kaldığı yerden sürer."""
        rounds, reason = wi.data.setdefault("rounds", {}), json.dumps(res.request, ensure_ascii=False)
        who = res.role.replace("-", " ")
        if rounds.get("spec_fix", 0) >= self.policy.limits["rounds"].get("spec_fix", 0):
            return self.park(wi, f"{who} `example_change` talebi gönderdi ve spec düzeltme sınırı doldu (`rounds.spec_fix`): {reason[:1500]}", need="product")
        rounds.update(spec_fix=rounds.get("spec_fix", 0) + 1, intent=0)
        why = str(res.request.get("reason") or reason)
        after = wi.data.pop("after_tests", None)
        self.store.audit(wi.id, res.role, "spec.amend_requested", {"from": f"{wi.state}/{wi.step}", "spec_pr": wi.data["spec_pr"], "request": res.request})
        self.reopen_spec(wi, why, after, who=who)

    def reopen_spec(self, wi: WorkItem, why: str, after: dict | None, who: str = "", human: bool = False) -> None:
        """Merge olmuş spec'i yeni bir spec PR'ıyla düzelttirir; fark yeni onay ister."""
        if wi.state == "build":   # testler düzelince coder yarım kalan işini sürdürür
            after = {"todo": list(wi.data.get("todo") or self.code_repos(wi)), "feedback": wi.data.get("feedback", "")}
        if human:
            self.store.audit(wi.id, "orchestrator", "spec.amend_requested", {"from": f"{wi.state}/{wi.step}", "spec_pr": wi.data["spec_pr"], "request": {"type": "revise", "reason": why}})
            wi.data["rounds"] = {}
        if wi.data.get("stack"):
            stack.drop(self, wi, "spec yeniden açıldı", move=False)
        wi.data["amend"] = {"from": wi.state, "why": why, "pr": wi.data["spec_pr"], "after": after, "new": human}
        wi.data.update(spec_pr=None, spec_head="", revise="", todo=[], feedback=(
            f"Bu change onaylanmıştı ve main'dedir. İş yazılırken insan şunu istedi:\n\n{why}\n\n"
            "Change'i yalnızca bu istek için değiştir: gerekiyorsa senaryo ve görev ekle, değiştir ya da kaldır; var olan ID'leri başka anlamda kullanma. Repo listesi aynı kalır; istek başka bir repo "
            "gerektiriyorsa ya da bambaşka bir özellikse `blocked` ile söyle. `outbox/pr.md`'nin ilk bölümünde neyin değiştiğini kısaca yaz: insan yalnızca bu farkı onaylayacak.") if human else (
            f"Bu change onaylanmıştı ve main'dedir. İş yazılırken {who} onaylı bir acceptance example'ın bugünkü sistemle çeliştiğini bildirdi:\n\n{why}\n\n"
            "Bildirimi `openspec/specs/` ve kodla doğrula, sonra yalnızca bu çelişkiyi gider: ilgisiz senaryoya, senaryo ID'lerine, göreve ve repo listesine dokunma. İşin istediği davranış değişmesin; "
            "istenen davranıştan vazgeçmek gerekiyorsa `blocked` ile sor. `outbox/pr.md`'nin ilk bölümünde neyin, neden değiştiğini kısaca yaz: insan yalnızca bu farkı onaylayacak."))
        for k in ("reviewed", "regate", "gate_dispatched", "no_change"):
            wi.data.pop(k, None)
        self.clear_wait(wi)
        self.comment(wi.repo, wi.issue, ("↩️ İsteğiniz alındı; onaylı spec" if human else f"↩️ {who} onaylı spec'te bir çelişki buldu; spec") + " düzeltiliyor ve yalnızca bu fark için yeni onay istenecek.\n\n> " + why[:1500].replace("\n", "\n> "))
        self.store.transition(wi, "intent", "", "insan onaylı spec'i değiştirdi" if human else "onaylı spec'te çelişki bulundu")

    def amended(self, wi: WorkItem) -> None:
        """Düzeltilen spec merge oldu: test writer yalnızca etkilenen testleri günceller, iş kaldığı yerden sürer."""
        a = wi.data.pop("amend")
        wi.data.pop("reviewed", None)
        self.store.audit(wi.id, "orchestrator", "spec.amended", {"pr": wi.data["spec_pr"], "previous": a["pr"]})
        fb = f"Onaylı spec düzeltildi (spec PR'ı #{wi.data['spec_pr']}). Sebep:\n\n{a['why']}\n\nTestlerini change'in bugünkü metniyle karşılaştır; yalnızca artık uymayanları düzelt, yeni senaryo ve görevlerin testini ekle, kaldırılanlarınkini sil. Hepsi uyuyorsa dosya değiştirme, `done` gönder."
        if wi.data.get("work_pr"):   # hub'ın branch'i de düzeltilen change'i taşımalı: agent'lar ve CI onu okur
            repo, own = self.repo(wi.repo), self.policy.role("test-writer")["path_class"]
            repo.sync()
            table = self.policy.path_table(self.factory_yaml(repo))
            sha, files = repo.merge_base_into(f"wi/{wi.id}/work", "origin/main", f"düzeltilen spec'i al\n\nFactory-Work-Item: {wi.id}\nFactory-Role: test-writer\n",
                                              ("factory test-writer", self.policy.identity["bootstrap_commit_email"]), lambda f: table.classify(f) == own, token=self.role_token("test-writer", wi.repo))
            if sha:   # alınamazsa `refresh` sonra yeniden dener ve gerekirse insana gider
                self.set_pr_field(wi, wi.repo, "work_head", sha)
                wi.data["hub_ahead"] = self.multi(wi)
            if sha and files:
                fb += "\n\nMain'den gelen testlerle conflict var; işaretleri (`<<<<<<<`, `=======`, `>>>>>>>`) iki işin testini de koruyarak çöz: " + ", ".join(files)
        if wi.data.get("holdout", {}).get("branch"):   # eski spec'e göre yazıldı; yanlış alarm verirdi
            wi.data["holdout"] = {"repo": wi.data["holdout"]["repo"]}
            self.holdout_skipped(wi, "orchestrator", "onaylı spec sonradan düzeltildi")
        wi.data.update(feedback=fb, spec_amended=a["why"] if a.get("new") else True)
        if a["from"] == "tests_red":
            wi.data["todo"] = list(wi.data.get("pr_set", []))   # `/revise` ilk testten önce geldiyse PR set henüz yok: boş liste, s_tests_red'de bütün repolar demektir (conduit-hub#375)
            return self.store.transition(wi, "tests_red", "", "düzeltilen spec merge oldu")
        wi.data.update(todo=list(dict.fromkeys([wi.repo, *self.code_repos(wi)])), after_tests=a["after"])
        self.store.transition(wi, "verify", "test_fix", "düzeltilen spec merge oldu, testler güncelleniyor")

    # --- tests_red ---------------------------------------------------------------------------
    def change(self, wi: WorkItem, ref: str = "origin/main") -> tuple[Path, Change]:
        """ref'in dosyalarını geçici bir klasöre çıkarır ve işin change'ini döndürür."""
        tmp = self.scratch("factory-")
        self.repo(wi.repo).export(ref, tmp)
        ch = find_change_by_work_item(tmp, wi.id) or Change(tmp, wi.data["change_id"])
        return tmp, ch

    def junit_digest(self, report_dir: Path, fy: dict, service_repo: str | None = None) -> str:
        """service_repo: yalnızca o reponun unit test raporları; None: hub'ın servisleri ve acceptance."""
        lines = []
        for rel in self.report_paths(fy, service_repo):
            f = report_dir / Path(rel).name
            if not f.is_file():
                lines.append(f"- `{rel}`: rapor yok")
                continue
            try:
                root = ET.parse(f).getroot()
            except Exception:
                lines.append(f"- `{rel}`: rapor okunamadı")
                continue
            cases = list(root.iter("testcase"))
            bad = [c for c in cases if c.find("failure") is not None or c.find("error") is not None]
            lines.append(f"- `{rel}`: {len(cases)} test, {len(bad)} başarısız")
            for c in bad[:15]:
                el = c.find("failure") if c.find("failure") is not None else c.find("error")
                detail = ((el.get("message") or "") + "\n" + (el.text or "")).strip()[-900:]
                lines.append(f"\n  **{c.get('classname')}::{c.get('name')}**\n\n```\n{detail}\n```")
        return "\n".join(lines)

    @staticmethod
    def report_paths(fy: dict, service_repo: str | None) -> list[str]:
        svcs = factory_yaml.services_of(fy, service_repo) if service_repo else {n: s for n, s in fy["services"].items() if not s.get("repo") or s["repo"] == fy.get("spec_home")}
        return [s["test"]["report"] for s in svcs.values()] + ([] if service_repo else [fy["acceptance"]["report"]])

    def ci_result(self, wi: WorkItem, sha: str, key: str, full: str | None = None) -> tuple[dict, Path] | None:
        """Tamamlanan CI koşusunu ve raporlarını döndürür; henüz bitmediyse None (gerekirse park eder)."""
        full = full or wi.repo
        run = self.ci_run(full, sha)
        if run is None or run["status"] != "completed":
            late = self.waited_too_long(wi, key)
            if run is None and wi.state == "build" and time.time() - wi.data["waits"][key] > 60 and self.conflicts_with_main(wi, full):
                with self.exclusive():   # GitHub çakışan PR'da koşu başlatmaz: beklemek yerine main alınır
                    if self.refresh(wi, polite=True):
                        if wi.state == "build" and key in wi.data.get("waits", {}):   # sırada: bu süre CI bekleyişi değildir (conduit-hub#714)
                            wi.data["waits"][key] = time.time() - 61   # çakışma her turda yeniden sorulur
                            self.store.save(wi)
                        return None
            if late:
                self.park(wi, f"ci sonucu beklenen sürede gelmedi ({full}, commit {sha[:7]})", resume_at=wi.step)
            else:
                self.store.save(wi)
            return None
        if ":" not in key:   # multi-repo'da öteki beklemelerin süresi sıfırlanmaz
            self.clear_wait(wi)
        dest = self.scratch("factory-reports-")
        self.reports(full, run["id"], dest)
        if self.pr_field(wi, full, "ci_audited") != f"{run['id']}/{run.get('run_attempt')}":   # her koşu bir kez yazılır (M6: flaky oranı)
            flaky = []
            try:
                flaky = json.loads((dest / "ci-summary.json").read_text(encoding="utf-8")).get("acceptance", {}).get("flaky", [])
            except Exception:
                pass
            self.set_pr_field(wi, full, "ci_audited", f"{run['id']}/{run.get('run_attempt')}")
            self.store.audit(wi.id, "orchestrator", "ci.result", {"repo": full, "sha": sha, "state": f"{wi.state}/{wi.step}", "conclusion": run["conclusion"], "flaky": flaky, "run": run["id"]})
        return run, dest

    def conflicts_with_main(self, wi: WorkItem, full: str) -> bool:
        n = self.pr_field(wi, full, "work_pr")
        return bool(n) and self.gh.get(f"repos/{full}/pulls/{n}").get("mergeable") is False

    def classify_repo(self, wi: WorkItem, full: str, rdir: Path, fy: dict) -> dict:
        """Bir reponun tests-red değeri. Multi-repo'da service repo'su kendi görevlerinin unit test'leriyle, hub acceptance ile
        değerlendirilir; tek repoda ikisi birliktedir."""
        repo, sha, short = self.repo(full), self.pr_field(wi, full, "work_head"), full.split("/")[1]
        repo.sync()
        table = self.policy.path_table(fy)
        hub_dir, ch = self.change(wi, wi.data["work_head"])
        head_dir = hub_dir
        if full != wi.repo:
            head_dir = self.scratch("factory-")
            repo.export(sha, head_dir)
        multi, service = self.multi(wi), full != wi.repo
        own = [] if service else self.effect(wi).own   # MODIFIED bloğunda değişmeden taşınan senaryo işin testi değildir
        nums = ch.tasks_by_repo().get(short, []) if multi else ch.task_numbers()
        svcs = factory_yaml.services_of(fy, short) if multi else fy["services"]
        tags = {f"{ch.id}#{n}" for n in nums} | (set() if service else set(own))
        changed = repo.changed_files("origin/main", sha)
        wi_files = set()
        for f in changed:
            p = head_dir / f
            if p.is_file() and table.classify(f) == "test" and p.suffix in (".py", ".ts", ".tsx", ".js", ".jsx"):
                text = p.read_text(encoding="utf-8", errors="replace")
                if any(t in text for t in tags):
                    wi_files.add(f)
        reports = []
        for s in svcs.values():
            rule = self.policy.tool(s["test"]["tool"])
            reports.append((rule, rdir / Path(s["test"]["report"]).name, tests_red.report_base(rule, s["path"])))
        health = True
        if not service:
            reports.append((self.policy.tool(fy["acceptance"]["tool"]), rdir / Path(fy["acceptance"]["report"]).name, ""))
            try:
                health = bool(json.loads((rdir / "ci-summary.json").read_text(encoding="utf-8")).get("preview", {}).get("health", False))
            except Exception:
                health = False
        result = tests_red.classify_pr(reports=reports, work_item_tags=tags, work_item_files=wi_files,
                                       project_mods=tests_red.project_modules(head_dir, [s["path"] for s in svcs.values()]),
                                       diff_classes={table.classify(f) for f in changed}, health_ok=health)
        for d in {hub_dir, head_dir}:
            shutil.rmtree(d, ignore_errors=True)
        if multi and not service and not own and result["value"] in ("no_tests", "green"):
            result = {**result, "value": "valid_red", "reason": "iş yalnızca acceptance example kaldırıyor; hub'da kırmızı test beklenmez"}
        value = result["value"]
        self.store.audit(wi.id, "orchestrator", "tests_red.classified", ({"repo": full} if multi else {}) | {
            "sha": sha, "value": value, "reason": result.get("reason"), "tests": [f"{t['name']}={t['class']}" for t in result["tests"]]})
        self.set_status(full, sha, self.policy.identity["status_contexts"]["tests_red"], value == "valid_red", value + (": " + result["reason"] if result.get("reason") else ""))
        if service:
            for t in result["tests"]:
                t["file"] = f"{short}/{t['file']}"
        return result

    def s_tests_red(self, wi: WorkItem, issue: dict) -> None:
        branch = f"wi/{wi.id}/work"
        hub = self.repo(wi.repo)
        if wi.step == "ci":
            res = self.results(wi, "tests_red")
            if res is None:
                return
            self.clear_wait(wi)
            hub.sync()
            fy = self.factory_yaml(hub)
            each = {r: self.classify_repo(wi, r, d, fy) for r, (_, d) in res.items()}
            if any(x["value"] == "valid_red" for x in each.values()):
                # Kırmızı test işin bütününde aranır: ötekinde yalnızca korunan davranışın testi olan repo geçer (conduit-hub#444)
                for r, x in each.items():
                    if x["value"] == "green":
                        x.update(value="valid_red", reason="bu repoda yalnızca korunan davranışın testleri var; işin kırmızı testi başka repoda")
                        self.store.audit(wi.id, "orchestrator", "tests_red.accepted", {"repo": r, "reason": x["reason"]})
                        self.set_status(r, self.pr_field(wi, r, "work_head"), self.policy.identity["status_contexts"]["tests_red"], True, f"valid_red: {x['reason']}")
            bad = {r: x for r, x in each.items() if x["value"] != "valid_red"}
            first = next(iter(bad.values()), each[wi.repo])
            result = {**first, "tests": [t for x in each.values() for t in x["tests"]]}
            value = result["value"]
            wi.data["tests_red"] = {"sha": wi.data["work_head"], **result}
            if value == "valid_red":
                wi.data["feedback"] = ""
                wi.data.pop("todo", None)   # reddedilen bir turdan kalan liste coder'ı yanlış repoda açmasın (conduit-hub#444)
                return self.store.transition(wi, "build", "", "valid red")
            if any(x["value"] == "environment_unavailable" for x in bad.values()):
                return self.park(wi, "preview environment sağlıksız; tests-red değerlendirilemedi", resume_at="ci")
            rows = "\n".join(f"- `{t['file']}` {t['name']}: {t['class']} {t['reason']}" for t in result["tests"])
            heads = "; ".join((f"{r.split('/')[1]}: " if self.multi(wi) else "") + f"`{x['value']}`. {x.get('reason', '')}" for r, x in bad.items())
            fb = (f"tests-red sonucu: {heads}\n\n{rows}\n\n"
                  "Beklenen: işin her testi çalışmalı ve yalnızca ürün davranışı henüz yazılmadığı için başarısız olmalı (assertion ya da eksik proje sembolü). "
                  "Skip, sözdizimi hatası, eksik fixture ve yanlış import kabul edilmez. Korunan davranışı doğrulayan test zaten geçebilir (green), ama işin en az bir testi kırmızı olmalıdır.\n\n" + self.digest(wi, res, fy))
            wi.data["todo"] = list(bad)
            if self.bump(wi, "tests_fix", fb):
                self.store.transition(wi, "tests_red", "", value)
            return
        hub.sync()
        _, ch = self.change(wi)
        self.start_pr_set(wi, ch, self.factory_yaml(hub))
        todo = wi.data["todo"] = wi.data.get("todo") or list(self.pr_set(wi))
        if self.tests_take_main(wi):
            return
        width = self.policy.limits["session"].get("parallel", 1)
        holdout = self.holdout_job(wi) if self.holdout_repo(wi) and "holdout" not in wi.data else None
        if holdout and width <= 1:   # sırayla: bir tick'te bir session
            return self.holdout_done(wi, self.session(wi, **holdout))
        behavior = self.behavior_note(wi)
        batch = todo[:max(width, 1)]
        jobs = []
        for full in batch:
            what = "Bu change'in bütün acceptance example'leri için acceptance test'leri ve `tasks.md`'deki görevler için unit test'leri yaz." if not self.multi(wi) else \
                   ("Bu change'in bütün acceptance example'leri için acceptance test'leri yaz." if full == wi.repo else "Bu reponun görevleri için unit test'leri yaz; acceptance test yazma.")
            task = (f"Work item: `{wi.id}`. Change: `{self.change_path(wi, ch, full)}`.\n{what}\n" + self.multi_note(wi, ch, full) + behavior
                    + (f"\n## Önceki turdan geri bildirim\n\n{wi.data['feedback']}\n" if wi.data.get("feedback") else ""))
            jobs.append(dict(role="test-writer", task=task, inputs={}, branch=branch, **self.multi_args(wi, "test-writer", full)))
        got = self.parallel(wi, jobs + ([holdout] if holdout else []))
        if holdout:
            self.holdout_done(wi, got.pop())
        sha, trouble, asked = "", [], None
        for full, res in zip(batch, got):   # biten reponun testi, ötekinin sorununu beklemeden push edilir
            if res is None:
                continue
            if res.request["type"] != "done":
                asked = asked or res
                continue
            if not res.violations and not (res.changed or res.deleted) and wi.data.get("spec_amended") and self.pr_field(wi, full, "work_pr"):
                todo.remove(full)   # bu reponun testleri düzeltilen spec'e zaten uyuyor
                continue
            if res.violations or not (res.changed or res.deleted):
                trouble.append(self.tag(wi, full) + (("Yazma iznin olmayan yollara dokundun: " + ", ".join(res.violations)) if res.violations else "Hiçbir dosya değişmedi."))
                continue
            sha = sessions.push(res, self.repo(full), branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"test: {ch.id}", policy=self.policy, token=self.role_token(res.role, full))
            self.set_pr_field(wi, full, "work_head", sha)
            if not self.pr_field(wi, full, "work_pr"):
                at = "" if full == wi.repo else wi.repo
                body = f"`{ch.id}` change'inin testleri ve kodu.\n\nIntent: {at}#{wi.issue}\nSpec: {at}#{wi.data['spec_pr']}\nWork item: `{wi.id}`\n"
                self.set_pr_field(wi, full, "work_pr", self.open_pr(res.role, full, branch, f"{ch.id}: {issue['title']}", body))
            todo.remove(full)
            self.store.save(wi)
        if wi.state == "parked":   # bütçe ya da tekrar eden session hatası
            return
        if asked and asked.request["type"] == "example_change":
            return self.amend_spec(wi, asked)
        if asked:
            return self.park(wi, f"test writer `{asked.request['type']}` talebi gönderdi: {request_text(asked.request)}", need="product")
        if trouble:
            self.bump(wi, "tests_fix", "\n\n".join(trouble))
            return
        if todo:   # kalan repolar sonraki tick'te; geri bildirim o session'a da verilir
            return self.store.save(wi)
        wi.data["feedback"] = ""
        wi.data.pop("spec_amended", None)
        self.clear_wait(wi)
        self.store.transition(wi, "tests_red", "ci", f"testler push edildi ({(sha or wi.data['work_head'])[:7]})")

    def tests_take_main(self, wi: WorkItem) -> bool:
        """Testler yeniden yazılmadan önce, işin açılmış branch'lerine main alınır: düzeltilen spec bu arada biten bir işin koduna
        dayanabilir (conduit-hub#604: coder o kodu bulamadı ve iş park edildi). Testler zaten yeniden koşacağı için ek CI turu açmaz.
        True: başka bir işin PR set'i yarıda; bir sonraki tick beklenir."""
        ready = [r for r in self.pr_set(wi) if self.pr_field(wi, r, "work_head")]
        if not ready:
            return False
        if self.others_merging(wi):
            self.store.save(wi)
            return True
        if not (behind := self.behind(wi, ready)):
            return False
        done, notes = {}, []
        for full, new in behind.items():
            got = self.take_main(wi, full)
            if got["sha"] is None:   # agent'ın yazamadığı yolda conflict: merge'den önceki `refresh` yeniden dener ve gerekirse insana sorar
                continue
            done[full] = {**got, "from_main": new[:50]}
            if got["conflicts"]:
                notes.append(f"- {full.split('/')[1]}: {', '.join(got['conflicts'])}")
                if full not in wi.data["todo"]:
                    wi.data["todo"].append(full)
        if done:
            self.store.audit(wi.id, "orchestrator", "branch.refreshed", {"repos": done, "at": "tests_red"})
        if notes:
            wi.data["feedback"] = (wi.data.get("feedback") or "") + "\n\nBranch main ile birleştirildi. Conflict işaretlerini (`<<<<<<<`, `=======`, `>>>>>>>`) çöz; iki işin testini de koru:\n" + "\n".join(notes)
        self.store.save(wi)
        return False

    def tag(self, wi: WorkItem, full: str) -> str:
        """Birden çok reponun geri bildirimi tek metinde birleşir; multi-repo'da hangi repo olduğu yazılır."""
        return f"`{full.split('/')[1]}`: " if self.multi(wi) else ""

    @staticmethod
    def change_path(wi: WorkItem, ch: Change, full: str) -> str:
        """Onaylı change'in workspace'teki yolu."""
        return f"{'repo' if full == wi.repo else 'context/' + wi.repo.split('/')[1]}/openspec/changes/{ch.id}/"

    # --- holdout (M5; observe) ---------------------------------------------------------------------
    # Holdout senaryoları projenin private holdout reposunda durur; test writer, coder, verifier ve code reviewer görmez.
    # Holdout hiçbir adımı tutmaz: session ya da koşu başarısız olursa audit log'a yazılır ve iş devam eder.
    def holdout_repo(self, wi: WorkItem) -> str | None:
        if self.policy.mode("holdout") == "off":
            return None
        name = self.factory_yaml(self.repo(wi.repo)).get("holdout_repo")
        return f"{self.org}/{name}" if name else None

    def holdout_job(self, wi: WorkItem, error: str = "") -> dict | None:
        """Holdout writer'ın session'ı; hazırlanamazsa sebebi yazılır ve iş onsuz devam eder. `error`: önceki testlerin kurulumu bu hatayla düştü, düzeltilir."""
        full = self.holdout_repo(wi)
        lim = self.policy.limits["holdout"]
        if not error:
            wi.data["holdout"] = {"repo": full}
        try:
            hrepo = self.repo(full)
            hrepo.sync()
            _, ch = self.change(wi)
            guide = {"holdout-" + n: hrepo.git("show", f"origin/main:{n}", check=False) for n in ("README.md", "conftest.py")}
            task = (f"Work item: `{wi.id}`. Change: `repo/openspec/changes/{ch.id}/`.\n"
                    f"Testlerini `repo/holdout/{ch.id}/` klasörüne yaz. Sınırlar: acceptance example başına en çok {lim['per_example']}, "
                    f"toplamda en çok {lim['per_work_item']} holdout senaryosu.\n"
                    "Holdout reposunun kuralları `input/holdout-README.md`, testlerin kullanacağı fixture'lar `input/holdout-conftest.py` dosyasında.\n" + self.behavior_note(wi))
            if error:
                old = wi.data["holdout"]
                guide["holdout-previous.py"] = hrepo.git("show", f"{old['sha']}:{old['tests_dir']}/test_holdout.py")
                task += ("\n## Önceki testlerin kurulumu düştü\n\nBu change'in holdout testlerini daha önce yazdın (`input/holdout-previous.py`). Hepsi, senaryoya varmadan aynı hatayla durdu; ürün sınanmadı:\n\n"
                         f"```\n{error}\n```\n\nDosyayı yeniden yaz: yalnızca bu hatayı doğuran kurulumu düzelt. Senaryoları, girdilerini ve beklenen sonuçlarını değiştirme, assertion'ları gevşetme.\n")
            return dict(role="holdout-writer", task=task, inputs=guide, table=sessions.HoldoutTable(self.policy.path_table(self.factory_yaml(self.repo(wi.repo)))), optional=True)
        except Exception as e:
            self.holdout_skipped(wi, "orchestrator", f"{type(e).__name__}: {e}"[:300])
            return None

    def holdout_skipped(self, wi: WorkItem, actor: str, why: str) -> None:
        wi.data["holdout"]["skipped"] = why
        self.store.audit(wi.id, actor, "holdout.skipped", {"reason": why})

    def holdout_done(self, wi: WorkItem, res: sessions.SessionResult | None) -> None:
        full, lim, branch = wi.data["holdout"]["repo"], self.policy.limits["holdout"], f"wi/{wi.id}/holdout"
        try:
            if res is None and self._runner_down:   # session hiç başlamadı; Docker açılınca yeniden denenir
                wi.data.pop("holdout")
            elif res is None or res.request.get("type") != "done" or res.violations or not res.changed:
                self.holdout_skipped(wi, "holdout-writer", "session başarısız" if res is None else (", ".join(res.violations) or json.dumps(res.request, ensure_ascii=False)[:300] or "değişiklik yok"))
            else:
                hrepo, change = self.repo(full), wi.data["change_id"]
                count = sum(len(re.findall(r"^def test_", (res.workspace / "repo" / f).read_text(encoding="utf-8"), re.M)) for f in res.changed if f.endswith(".py"))
                sha = sessions.push(res, hrepo, branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"holdout: {change}", policy=self.policy, token=self.role_token(res.role, hrepo.full_name))
                wi.data["holdout"].update(branch=branch, sha=sha, tests_dir=f"holdout/{change}", scenarios=count)
                self.store.audit(wi.id, "holdout-writer", "holdout.written", {"repo": full, "branch": branch, "sha": sha, "scenarios": count,
                                                                             "over_limit": count > lim["per_work_item"]})
        except Exception as e:
            self.holdout_skipped(wi, "orchestrator", f"{type(e).__name__}: {e}"[:300])
        self.store.save(wi)

    def dispatch_holdout(self, wi: WorkItem, sha: str) -> None:
        h = wi.data.get("holdout") or {}
        if not h.get("branch") or self.policy.mode("holdout") == "off":
            return
        if h.pop("stacked", None) == sha:   # stack'te bu commit için istenmişti
            return
        try:
            extra = more["refs"] if (more := wi.data.get("stack_refs") or {}).get("head") == sha else {}
            refs = {"refs": json.dumps(extra | {r.split("/")[1]: self.pr_field(wi, r, "work_head") for r in self.pr_set(wi) if r != wi.repo})} if self.multi(wi) else {}
            self.gh.post(f"repos/{h['repo']}/actions/workflows/holdout.yml/dispatches",
                         {"ref": "main", "inputs": {"project_repo": wi.repo, "sha": sha, "branch": h["branch"], "tests": h["tests_dir"], "work_item": wi.id} | refs})
            h.update(run_sha=sha, dispatched=datetime.now(timezone.utc).isoformat())
            self.store.audit(wi.id, "orchestrator", "holdout.dispatched", {"sha": sha, "repo": h["repo"]})
        except GitHubError as e:
            self.store.audit(wi.id, "orchestrator", "holdout.skipped", {"reason": f"koşu istenemedi: {e}"[:300]})

    def holdout_result(self, wi: WorkItem, sha: str) -> bool:
        """Holdout koşusunun sonucunu PR'ın head SHA'sına `factory/holdout` status'ü olarak yazar. True: beklemek bitti.
        Public PR'a yalnızca sayılar yazılır; başarısız senaryoların adları audit log'da kalır (agent'lara verilmez)."""
        h = wi.data["holdout"]
        title = f"holdout {wi.id} {sha}"
        runs = self.gh.get(f"repos/{h['repo']}/actions/runs", params={"event": "workflow_dispatch", "per_page": 30})["workflow_runs"]
        run = next((r for r in runs if r.get("display_title") == title and r["id"] != h.get("broken_run")), None)   # düzeltmeden sonraki koşunun adı aynıdır
        if run is None or run["status"] != "completed":
            waited = time.time() - ts(h["dispatched"]).timestamp() > self.policy.limits["holdout"].get("wait_minutes", 10) * 60
            if waited:
                self.store.audit(wi.id, "orchestrator", "holdout.skipped", {"reason": "koşu beklenen sürede bitmedi", "sha": sha})
                h["run_sha"] = None
                self.store.save(wi)
            return waited
        dest = self.scratch("factory-holdout-")
        summary = {}
        try:
            self.reports(h["repo"], run["id"], dest, name="holdout-reports")
            summary = json.loads((dest / "holdout-summary.json").read_text(encoding="utf-8"))
        except Exception:
            pass
        total, failed = summary.get("total", 0), summary.get("failed", [])
        unset = broken_setup(dest / "holdout.xml") if total and len(failed) == total else ""
        if unset and self.repair_holdout(wi, sha, unset, run):
            return False
        ok = bool(summary) and summary.get("preview", {}).get("health", False) and total > 0 and not failed
        desc = "holdout testleri kurulumda düştü, ürün sınanmadı" if unset else f"{total - len(failed)}/{total} holdout senaryosu geçti" if summary and total else "holdout çalıştırılamadı"
        self.set_status(wi.repo, sha, self.policy.identity["status_contexts"]["holdout"], ok, desc + " (observe)")
        h.update(result={"sha": sha, "ok": ok, "total": total, "failed": len(failed)}, run_sha=None)
        self.store.audit(wi.id, "orchestrator", "holdout.result", {"sha": sha, "ok": ok, "total": total, "failed": failed, "run": run["html_url"]} | ({"broken": unset} if unset else {}))
        self.store.save(wi)
        return True

    def repair_holdout(self, wi: WorkItem, sha: str, error: str, run: dict) -> bool:
        """Kurulumda düşen holdout testlerini holdout writer'a bir kez düzelttirir (`holdout.repairs`) ve koşuyu yeniden ister. True: yeni sonuç beklenecek.
        Düzeltilemezse iş beklemez; sonuç "ürün sınanmadı" diye yazılır."""
        h = wi.data["holdout"]
        if h.get("repairs", 0) >= self.policy.limits["holdout"].get("repairs", 0):
            return False
        if self.draining:   # yeni süreç aynı raporu yeniden okur ve düzeltmeyi o başlatır
            return True
        h.update(repairs=h.get("repairs", 0) + 1, broken_run=run["id"])
        self.store.audit(wi.id, "orchestrator", "holdout.broken", {"sha": sha, "error": error, "run": run["html_url"]})
        if (job := self.holdout_job(wi, error)) is None:
            return False
        was = h["sha"]
        self.holdout_done(wi, self.session(wi, **job))
        if (wi.data.get("holdout") or {}).get("sha") in (None, was):   # session başarısız ya da değişiklik yok
            wi.data.setdefault("holdout", h)
            return False
        h["run_sha"] = None
        self.dispatch_holdout(wi, sha)
        self.store.save(wi)
        return h["run_sha"] == sha   # koşu istenemediyse eski sonuç yazılır

    # --- build -----------------------------------------------------------------------------
    def s_build(self, wi: WorkItem, issue: dict) -> None:
        branch = f"wi/{wi.id}/work"
        hub = self.repo(wi.repo)
        if wi.step == "ci":
            if wi.data.get("hub_ahead"):   # hub main'i düzeltilen spec'le aldı: kod repoları da almadan koşulursa biten işin testleri kodsuz kalır
                with self.exclusive():
                    if self.refresh(wi):
                        return
                wi.data.pop("hub_ahead")
                self.store.save(wi)
            if why := wi.data.pop("coder_first", None):
                wi.data.update(todo=list(self.code_repos(wi)), only_acceptance=True, no_change=0, round_changed=False, feedback=(
                    f"Onaylı spec, kod yazıldıktan sonra değişti (spec PR'ı #{wi.data['spec_pr']}); testler güncellendi. Sebep:\n\n{why}\n\nKodu change'in bugünkü metnine getir. "
                    "Kod zaten uyuyorsa hiçbir dosyayı değiştirme, `done` gönder."))
                return self.store.transition(wi, "build", "", "düzeltilen spec'in kodu yazılıyor")
            res = self.results(wi, "build")
            if res is None:
                return
            wi.data.pop("merging_main", None)
            self.clear_wait(wi)
            red = [r for r, (run, _) in res.items() if run["conclusion"] != "success"]
            if not red:
                wi.data["feedback"] = ""
                wi.data.pop("red_before", None)
                wi.data.pop("last_red", None)
                wi.data["only_acceptance"] = False   # bundan sonraki geri bildirim reviewer'ındır
                wi.data.pop("no_change", None)
                self.dispatch_holdout(wi, wi.data["work_head"])
                return self.store.transition(wi, "verify", "", "ci yeşil")
            wi.data["last_red"] = self.digest(wi, res, self.factory_yaml(hub))[:8000]   # araya conflict ya da spec düzeltmesi girse de coder düşen testleri bilir (conduit-hub#246)
            # etkileşimi yazılmış bir iş bittiyse kırmızının sebebi eskiyen spec olabilir: coder'dan ve merge'den önce gözden geçirilir (conduit-hub#245)
            if not interactions.closing(self, wi) and self.notes_due(wi):
                return
            # kırmızı önce düzeltilir: önce main alınınca 4 koşu yeşil, en az 15'i yine kırmızı çıktı (24–30 Aralık). Aynı test düzeltmeden sonra da kırmızıysa
            # sebep main'e girenler olabilir: main bir kez alınır, sonraki kırmızı yine düzeltmeye gider (conduit-hub#248)
            bad = {t for _, d in res.values() for f in Path(d).rglob("*.xml") for t in failed_tests(f) or ()} or {"(rapor yok)"}
            if self.multi(wi) and bad & set(wi.data.pop("red_before", [])):
                with self.exclusive():
                    if self.refresh(wi):
                        return self.store.save(wi)
            wi.data["red_before"] = sorted(bad)[:200]
            wi.data["only_acceptance"] = red == [wi.repo] and self.multi(wi)
            hub.sync()
            heads = ", ".join((f"{r.split('/')[1]} " if self.multi(wi) else "") + (self.pr_field(wi, r, "work_head") or "")[:7] for r in red)
            wi.data.pop("last_red", None)
            fb = f"CI başarısız (commit {heads}).\n\n" + self.digest(wi, res, self.factory_yaml(hub))
            try:
                s = json.loads((res[wi.repo][1] / "ci-summary.json").read_text(encoding="utf-8"))
                if s.get("acceptance", {}).get("flaky"):
                    fb += f"\n\nFlaky testler (aynı commit'te sonuç değişti): {s['acceptance']['flaky']}" + flaky_text(s["acceptance"].get("flaky_detail", []))
                if not s.get("preview", {}).get("health", True):
                    fb += f"\n\nPreview environment ayağa kalkmadı: {s['preview'].get('steps')}"
            except Exception:
                fb += "\n\n(ci-summary.json okunamadı; CI job'ı raporlardan önce başarısız olmuş olabilir.)"
            if wi.data.get("refreshed"):
                fb = wi.data["refreshed"] + "\n\n" + fb
            if self.multi(wi) and (new := self.behind(wi)):   # PR'ın koşusu main ile birleşik hâli sınar
                fb += "\n\nMain'e bu branch'te olmayan dosyalar girdi: " + "; ".join(f"{r.split('/')[1]}: {', '.join(fs[:10])}" for r, fs in new.items()) + ". Hata bunlardan geliyorsa `summary`'de söyle."
            # unit test'i kırmızı olan repolar düzeltilir; yalnızca acceptance kırmızıysa hangi repo olduğu bilinmez
            wi.data["todo"] = [r for r in red if r in self.code_repos(wi) and r != wi.repo] or list(self.code_repos(wi))
            if self.bump(wi, "build", fb):
                self.store.transition(wi, "build", "", "ci kırmızı")
            return
        hub.sync()
        _, ch = self.change(wi)
        todo = wi.data["todo"] = wi.data.get("todo") or list(self.code_repos(wi))
        behavior = self.behavior_note(wi)
        batch = todo[:max(self.policy.limits["session"].get("parallel", 1), 1)]
        jobs = []
        for full in batch:
            task = (f"Work item: `{wi.id}`. Change: `{self.change_path(wi, ch, full)}`.\n"
                    f"Testleri geçirecek ürün kodunu yaz. Başarısız testler ve nedenleri aşağıda.\n" + self.multi_note(wi, ch, full) + behavior
                    + ("Öteki servislerin kodu aynı anda yazılıyor olabilir; servisler arasındaki interface için onaylı change'i ve `docs/`'u esas al.\n" if len(batch) > 1 else "")
                    + ("Geri bildirimdeki sorun bu repodan kaynaklanmıyorsa hiçbir dosyayı değiştirmeden `done` gönder ve `summary`'ye nedenini yaz.\n" if self.multi(wi) and wi.data.get("feedback") else "")
                    + (f"\n## Geri bildirim\n\n{wi.data['feedback']}\n" if wi.data.get("feedback") else
                       "\n## tests-red\n\n" + "\n".join(f"- `{t['file']}` {t['name']}: {t['reason']}" for t in wi.data.get("tests_red", {}).get("tests", [])))
                    + (f"\n## Son koşuda düşen testler\n\nBu koşudan sonra main ya da spec değişti ve sonuç henüz yinelenmedi. Sebebi hâlâ kodda duruyorsa bu turda düzelt:\n\n{wi.data['last_red']}\n" if wi.data.get("last_red") else ""))
            jobs.append(dict(role="coder", task=task, inputs={}, branch=branch, **self.multi_args(wi, "coder", full)))
        idle, notes, trouble, asked, tests = [], [], [], None, {}
        for full, res in zip(batch, self.parallel(wi, jobs)):   # biten reponun kodu, ötekinin sorununu beklemeden push edilir
            if res is None:
                continue
            named = re.search(r"acceptance/\S+\.py", f"{res.request.get('path') or ''} {res.request.get('reason') or ''}")
            if res.request["type"] == "blocked" and named and wi.data.get("feedback") and wi.data.get("only_acceptance") and not res.violations:
                # kırmızı acceptance testini adıyla gösterip "sorun kodda değil" diyor: bu bir `test_change` isteğidir, iş park edilmez
                res.request.update(type="test_change", path=named[0])
            if res.request["type"] in ("test_change", "example_change", "blocked") and (res.changed or res.deleted) and not res.violations and not self.dependencies(wi, ch, full, res, branch):
                # yazdığı kod kaybolmaz: test ya da spec düzelince, engel kalkınca koşu bununla sürer
                if sha := sessions.push(res, self.repo(full), branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"code: {ch.id}", policy=self.policy, token=self.role_token(res.role, full)):
                    self.set_pr_field(wi, full, "work_head", sha)
                    if res.request["type"] == "blocked":   # geri bildirimin işi yapıldı: `resume` coder'ı değil CI'ı başlatır
                        wi.data["feedback"] = ""
                        wi.data.setdefault("only_acceptance", False)
                wi.data["round_changed"] = True
                todo.remove(full)
            if res.request["type"] == "test_change":
                path, why = str(res.request.get("path") or ""), res.request.get("reason") or json.dumps(res.request, ensure_ascii=False)
                hub_test = "acceptance/" in path   # agent yolu `context/conduit-hub/acceptance/...` diye de yazabilir
                # tek istek iki reponun testini birden anlatabilir (conduit-hub#97): gerekçede adı geçen acceptance testi hub'ın test writer'ına da gider
                for where in dict.fromkeys(([] if hub_test else [full]) + ([wi.repo] if hub_test or named else [])):
                    tests.setdefault(where, []).append(f"- `{path or '(dosya yazılmadı)'}` (isteyen: {full.split('/')[1]} coder'ı): {why}")
                continue
            if res.request["type"] != "done":
                asked = asked or res
                continue
            if res.violations:
                trouble.append(self.tag(wi, full) + "Yazma iznin olmayan yollara dokundun (hiçbir şey push edilmedi): " + ", ".join(res.violations))
                continue
            if not (res.changed or res.deleted):
                idle.append(full)
                notes.append(f"- {full.split('/')[1]}: {res.request.get('summary') or '(neden yazılmadı)'}")
                continue
            problems = self.dependencies(wi, ch, full, res, branch)
            sha = sessions.push(res, self.repo(full), branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"code: {ch.id}", policy=self.policy, token=self.role_token(res.role, full))
            if sha:
                self.set_pr_field(wi, full, "work_head", sha)
            wi.data["round_changed"] = True
            if problems:   # kod push edildi; CI beklenmeden aynı repo coder'a döner
                trouble.append(self.tag(wi, full) + "Dependency sorunu (kodun push edildi, yalnızca manifest'i düzelt):\n\n" + "\n".join(f"- {p}" for p in problems))
            else:
                todo.remove(full)
            self.store.save(wi)
        if wi.state == "parked":   # bütçe ya da tekrar eden session hatası
            return
        if asked and asked.request["type"] == "example_change":
            return self.amend_spec(wi, asked)
        if asked:
            return self.park(wi, f"coder `{asked.request['type']}` talebi gönderdi: {request_text(asked.request)}",
                             need="product" if asked.request["type"] == "scope_change" else "technical")
        if tests:
            return self.change_tests(wi, tests)
        # Düzeltme turunda sorun başka repodaysa session bir şey değiştirmeyebilir; turda hiçbir repo değişmezse tur sayılır
        if idle and self.multi(wi) and wi.data.get("feedback") and (wi.data.get("round_changed") or len(todo) > len(idle)):
            todo[:] = [r for r in todo if r not in idle]
        elif idle and self.multi(wi) and wi.data.get("feedback") and not trouble and (wi.data.get("only_acceptance", True) or wi.data.get("rounds", {}).get("build")):
            # ikinci kez değişiklik yoksa eldeki rapor eskimiş olabilir (conduit-hub#97): coder yeniden çağrılmaz, koşu yinelenir
            return self.not_the_code(wi, notes)
        elif idle:
            trouble += [self.tag(wi, r) + "Hiçbir dosya değişmedi." for r in idle]
        if trouble:
            self.bump(wi, "build", "\n\n".join(trouble + ([wi.data["feedback"]] if wi.data.get("feedback") else [])))
            return
        if todo:
            return self.store.save(wi)
        wi.data["round_changed"] = False
        wi.data.pop("no_change", None)
        self.clear_wait(wi)
        self.store.transition(wi, "build", "ci", f"kod push edildi ({(self.pr_field(wi, batch[-1], 'work_head') or '')[:7]})")

    def change_tests(self, wi: WorkItem, asks: dict[str, list[str]]) -> None:
        """Coder bir testin onaylı change ile çeliştiğini söyledi (F3 `test_change`): kararı test writer verir. Testi değiştirirse koşu yinelenir,
        reddederse gerekçesi coder'a döner."""
        text = "\n".join(x for rows in asks.values() for x in rows)
        rounds = wi.data.setdefault("rounds", {})
        rounds["test_change"] = rounds.get("test_change", 0) + 1
        if rounds["test_change"] > self.policy.limits["rounds"]["test_change"]:
            return self.park(wi, f"coder yeniden test değişikliği istedi ve sınır doldu (`rounds.test_change`):\n\n{text[:1500]}")
        self.store.audit(wi.id, "coder", "test_change.requested", {"asks": {k.split("/")[1]: v for k, v in asks.items()}})
        wi.data["after_tests"] = {"todo": list(wi.data["todo"]), "feedback": wi.data.get("feedback", "")} if wi.data.get("todo") else None
        wi.data.update(todo=list(asks), test_change=True, round_changed=False, feedback=(
            "Kodu yazan agent aşağıdaki testlerin onaylı change ile çeliştiğini söylüyor. Bildirimi change'e ve `openspec/specs/`'e göre doğrula. Haklıysa yalnızca o testleri change'in istediği davranışa "
            "göre düzelt; assertion'ı zayıflatma, testi silme. Haklı değilse dosya değiştirme, `blocked` gönder ve `reason`'a nedenini yaz: iş park edilmez, gerekçen coder'a gider.\n\n" + text + (seen[seen.index(FLAKY_HEAD) - 4:] if FLAKY_HEAD in (seen := (wi.data["after_tests"] or {}).get("feedback", "")) else "")))
        self.clear_wait(wi)
        self.store.transition(wi, "verify", "test_fix", "coder bir testin change ile çeliştiğini söyledi, test writer bakıyor")

    def not_the_code(self, wi: WorkItem, notes: list[str]) -> None:
        """CI kırmızı ve coder'ların hepsi "sorun kodda değil" dedi: önce koşu bir kez yinelenir (geçici hata olabilir), yine kırmızıysa coder'ların
        notlarıyla test writer bakar; o da çözemezse iş nedeniyle park edilir. Kırmızı olan bir servisin kendi `ci`'ıysa yinelenen ve test writer'a verilen
        o repodur: yalnızca acceptance yinelenirse eski kırmızı sonuç yeniden okunurdu (conduit-hub#376)."""
        red = {} if wi.data.get("only_acceptance") else {
            r: run["id"] for r in self.code_repos(wi) if r != wi.repo and (run := self.ci_run(r, self.pr_field(wi, r, "work_head"))) and run["conclusion"] == "failure"}
        n = wi.data["no_change"] = wi.data.get("no_change", 0) + 1
        self.store.audit(wi.id, "orchestrator", "code.unchanged", {"times": n, "notes": [x[:600] for x in notes], "red": [r.split("/")[1] for r in red]})
        wi.data["round_changed"] = False
        wi.data.pop("todo", None)
        self.clear_wait(wi)
        said = "### Kodu yazan agent'lar sorunun kodda olmadığını söylüyor\n\n" + "\n".join(notes)
        where = ", ".join(r.split("/")[1] for r in red)
        if n == 1:
            for r, run in red.items():
                self.gh.post(f"repos/{r}/actions/runs/{run}/rerun-failed-jobs")
                self.store.audit(wi.id, "orchestrator", "ci.rerun", {"repo": r, "sha": self.pr_field(wi, r, "work_head"), "run": run})
            wi.data.pop("acceptance", None)
            return self.store.transition(wi, "build", "ci", f"kod değişmedi, {f'ci ({where}) ve ' if red else ''}acceptance koşusu yineleniyor")
        if n == 2:
            wi.data.update(todo=list(red) or [wi.repo], feedback=said + "\n\n" + wi.data.get("feedback", ""))
            return self.store.transition(wi, "verify", "test_fix", f"{f'ci ({where})' if red else 'acceptance'} yine kırmızı, kodda sorun görülmedi: test writer bakıyor")
        self.park(wi, f"{f'ci ({where})' if red else 'acceptance'} kırmızı; ne coder ne test writer sorunu kendi tarafında buluyor.\n\n" + said + "\n\n" + wi.data.get("feedback", "")[:2500])

    def dependencies(self, wi: WorkItem, ch: Change, full: str, res: sessions.SessionResult, branch: str) -> list[str]:
        """Coder'ın manifest değişikliğini denetler, npm lockfile'ını üretir. Coder'a dönecek sorunları döndürür."""
        repo = self.repo(full)
        ref = f"origin/{branch}" if repo.has_branch(branch) else "origin/main"

        def base_text(path: str) -> str | None:
            return repo.git("show", f"{ref}:{path}") if path in files else None
        files = set(repo.files(ref)) if any(Path(p).name in ("package.json", "package-lock.json", "pyproject.toml") for p in res.changed) else set()
        if not files:
            return []
        plan = "\n".join(f.read_text(encoding="utf-8") for f in sorted(ch.dir.rglob("*.md")))
        packages, problems, extra = dependencies.process(res.workspace / "repo", res.changed, base_text, plan, sessions.clean_env(self.home), self.policy.limits["dependencies"])
        res.changed = sorted(set(res.changed) | set(extra))
        if packages or problems:
            self.store.audit(wi.id, "orchestrator", "dependencies.changed", {"repo": full, "packages": packages, "problems": problems})
        return problems

    def code_repos(self, wi: WorkItem) -> list[str]:
        return wi.data.get("code_repos") or [wi.repo]

    # --- güncel main ----------------------------------------------------------------------------
    def behind(self, wi: WorkItem, repos: list[str] | None = None) -> dict[str, list[str]]:
        """İşin branch'inde olmayan, main'e girmiş dosyalar: {repo: dosyalar}. Boş değilse iş merge'den önce main alır ve yeniden sınanır."""
        table, skip, out = self.policy.path_table(self.factory_yaml(self.repo(wi.repo))), self.policy.limits["orchestrator"]["refresh_ignore"], {}
        for full in repos or self.pr_set(wi):
            repo = self.repo(full)
            repo.sync()
            if new := [f for f in repo.changed_files(self.pr_field(wi, full, "work_head"), "origin/main") if not any(matches(g, f) for g in skip) and (table.classify(f) not in ("spec", "archive") or f.startswith(f"openspec/changes/{wi.data['change_id']}/"))]:
                out[full] = new
        return out

    def refresh(self, wi: WorkItem, polite: bool = False) -> bool:
        """İş yazılırken main'e başka bir işin kodu ya da testi girdiyse main'i işin branch'ine merge eder; CI ve birleşik acceptance
        ikisini birlikte sınar. True: iş başka adıma geçti ya da bekliyor. Yalnızca PR set'ten hiçbir PR merge olmamışken çağrılır.
        polite: öncelikli iş merge olmak üzereyse main şimdi değil, o girince bir kez alınır."""
        if self.others_merging(wi):   # başka işin PR set'i yarıda: kodu girmiş, testleri girmemiş bir main alınmaz
            self.store.save(wi)
            return True
        table = self.policy.path_table(self.factory_yaml(self.repo(wi.repo)))
        if not (behind := self.behind(wi)):
            return False
        if polite and self.yields(wi):
            return True
        if not self.bump(wi, "refresh", "main iş sürerken yeniden değişti: " + ", ".join(behind)):
            return True
        done, conflicts = {}, {}
        for full, new in behind.items():
            got = self.take_main(wi, full)
            files = got["conflicts"]
            if got["sha"] is None:
                self.park(wi, f"{full} main'i ile conflict var ve dosyalar agent'ların yazabildiği yollar değil: {', '.join(files[:8])}. "
                              f"`wi/{wi.id}/work` branch'inde çözüp push edin, sonra `resume` verin.")
                return True
            done[full] = {**got, "from_main": new[:50]}
            if files:
                conflicts[full] = files
        self.store.audit(wi.id, "orchestrator", "branch.refreshed", {"repos": done})
        wi.data["refreshed"] = "Bu branch az önce main ile birleştirildi; main'e başka bir iş girmişti. Oradan gelen dosyalar: " + "; ".join(
            f"{f.split('/')[1]}: {', '.join(d['from_main'][:15])}" for f, d in done.items()) + ". Migration zinciri, ortak liste ve route gibi iki işin de dokunduğu yerlere bak."
        self.clear_wait(wi)
        if conflicts:
            def work(kind: str) -> dict:
                rows = {f: got for f, files in conflicts.items() if (got := [x for x in files if (table.classify(x) == "code") == (kind == "code")])}
                return rows and {"todo": list(rows), "feedback": wi.data["refreshed"] + "\n\nConflict işaretlerini (`<<<<<<<`, `=======`, `>>>>>>>`) çöz; iki işin davranışını da koru:\n"
                                 + "\n".join(f"- {f.split('/')[1]}: {', '.join(files)}" for f, files in rows.items())}
            code, tests = work("code"), work("test")
            wi.data.update(tests or code)
            wi.data["merging_main"] = True   # ci'ın sonucu gelene kadar merge sırasındaki yerini korur
            if tests:   # önce testler; kodda da conflict varsa sonra coder
                wi.data["after_tests"] = code or None
                self.store.transition(wi, "verify", "test_fix", "main ile birleştirildi, testlerdeki conflict test writer'da")
            else:
                self.store.transition(wi, "build", "", "main ile birleştirildi, conflict coder'da")
        else:
            wi.data["feedback"] = ""
            self.store.transition(wi, "build", "ci", "main ile birleştirildi")
        return True

    def take_main(self, wi: WorkItem, full: str, ref: str = "origin/main", why: str = "main ile birleştir") -> dict:
        """Main'i (ya da stack'te öndeki işin commit'ini) bir reponun branch'ine merge edip push eder. `sha` None: conflict agent'ların yazamadığı bir yolda, hiçbir şey push edilmedi."""
        branch, table = f"wi/{wi.id}/work", self.policy.path_table(self.factory_yaml(self.repo(wi.repo)))
        role = "coder" if full in self.code_repos(wi) else "test-writer"
        own, previous = self.policy.role(role)["path_class"], self.pr_field(wi, full, "work_head")
        sha, files = self.repo(full).merge_base_into(
            branch, ref, f"{why}\n\nFactory-Work-Item: {wi.id}\nFactory-Role: {role}\n",
            (f"factory {role}", self.policy.identity["bootstrap_commit_email"]), lambda f: table.classify(f) in ((own, "test") if own == "code" else (own,)), token=self.role_token(role, full))
        if sha is None:
            return {"sha": None, "previous": previous, "conflicts": files}
        fixed = self.settle_merge(wi, full, branch, previous, sha, files, table)
        sha, files = fixed.pop("sha"), fixed.pop("left")
        self.set_pr_field(wi, full, "work_head", sha)
        return {"sha": sha, "previous": previous, "conflicts": files, **fixed}

    def settle_merge(self, wi: WorkItem, full: str, branch: str, previous: str, sha: str, files: list[str], table) -> dict:
        """Main alındıktan sonra karar istemeyen işleri yapar: yalnızca ekleme olan conflict'ler ve migration numarası (`merges`). Merge commit'i
        git'in ürettiği gibi kalır; düzeltme, dosyanın sahibi olan rolün ayrı commit'idir (gate-policy, path-ownership). Kalan conflict agent'a gider."""
        lim, repo = self.policy.limits["orchestrator"], self.repo(full)
        try:
            edits, solved, moved = merges.plan(repo.dir, previous, sha, files, lim["renumber_migrations"], lim["merge_additions"])
        except Exception as e:   # bir kolaylıktır: olmazsa iş eskisi gibi agent'a gider
            self.store.audit(wi.id, "orchestrator", "error", {"where": "settle_merge", "repo": full, "error": f"{type(e).__name__}: {e}"[:500]})
            return {"sha": sha, "left": files}
        roles = {self.policy.role(r)["path_class"]: r for r in (("coder", "test-writer") if full in self.code_repos(wi) else ("test-writer",))}
        for cls, role in roles.items():
            mine = {f: t for f, t in edits.items() if table.classify(f) == cls}
            if not mine:
                continue

            def apply(wt: Path, mine=mine) -> None:
                for f, text in mine.items():
                    if text is None:
                        (wt / f).unlink()
                    else:
                        (wt / f).write_bytes(text.encode("utf-8"))
            sha = repo.commit_and_push(branch, "origin/main", apply, f"main ile uyum: {', '.join(sorted(f for f, t in mine.items() if t is not None))[:200]}\n\nFactory-Work-Item: {wi.id}\nFactory-Role: {role}\n",
                                       (f"factory {role}", self.policy.identity["bootstrap_commit_email"]), token=self.role_token(role, full)) or sha
        done = {f for f in edits if table.classify(f) in roles}
        return {"sha": sha, "left": [f for f in files if f not in done], "solved": [f for f in solved if f in done], "renumbered": [f for f in moved if f in done]}

    def fingerprint(self, wi: WorkItem) -> dict[str, str]:
        """İşin main'e göre değişikliğinin özeti; satır numaraları sayılmaz. Aynı kaldıysa önceki inceleme geçerlidir."""
        out = {}
        for full in self.pr_set(wi):
            text = self.repo(full).diff("origin/main", self.pr_field(wi, full, "work_head"), ["."])
            out[full] = hashlib.sha256("\n".join(ln for ln in text.splitlines() if not ln.startswith(("index ", "@@ "))).encode()).hexdigest()
        return out

    def others_merging(self, wi: WorkItem) -> bool:
        """Aynı projede PR set'inin yalnızca bir kısmı merge olmuş, ilerleyen başka bir iş var mı."""
        return any(o.id != wi.id and o.project == wi.project and o.state == "verify" and 0 < sum(bool(self.pr_field(o, r, "merge_sha")) for r in self.pr_set(o)) < len(self.pr_set(o))
                   for o in self.store.all(active_only=True))

    # --- verify ----------------------------------------------------------------------------
    def s_verify(self, wi: WorkItem, issue: dict) -> None:
        branch, sha, pr_no = f"wi/{wi.id}/work", wi.data["work_head"], wi.data["work_pr"]
        repo, order = self.repo(wi.repo), self.pr_set(wi)
        ctx = self.policy.identity["verdict_contexts"]
        for r in order:   # PR'ı orchestrator dışında biri merge etmiş: kayıt GitHub'a uydurulur, deploy ve arşiv sürer
            if self.pr_field(wi, r, "merge_sha"):
                continue
            n = self.pr_field(wi, r, "work_pr")
            if merged := self.merged_elsewhere(wi, n, r):
                self.set_pr_field(wi, r, "merge_sha", merged)
                self.store.audit(wi.id, "orchestrator", "reconciled", {"repo": r, "pr": n, "merge_sha": merged, "was": f"{wi.state}/{wi.step}"})
        left = [r for r in order if not self.pr_field(wi, r, "merge_sha")]
        if not left:
            return self.store.transition(wi, "merged_test", "", "PR set merge oldu" if self.multi(wi) else "work item PR'ı orchestrator dışında merge edilmiş")
        if len(left) < len(order) and wi.step != "gate":   # PR set'in bir kısmı merge olmuş (resume): sıradaki PR'dan devam edilir
            self.dispatch_gate(wi, self.pr_field(wi, left[0], "work_pr"), left[0])
            self.clear_wait(wi)
            return self.store.transition(wi, "verify", "gate", "PR set'in kalanı merge ediliyor")
        if wi.data.get("stack"):
            return stack.step(self, wi)
        if len(left) == len(order) and wi.step in ("", "gate") and (self.main_before_notes(wi) or self.notes_due(wi)):
            return
        if wi.step == "gate":
            full = left[0]   # merge order: önceki merge olmadan sıradakinde gate-policy istenmez
            n, head = self.pr_field(wi, full, "work_pr"), self.pr_field(wi, full, "work_head")
            if wi.data.pop("regate", None):
                wi.data["gate_resumed"] = head
                self.gate_set(wi, left if len(left) == len(order) else left[:1])
                return self.store.save(wi)
            ok, green = self.gate_ok(wi, head, n, full), self.checks_green(full, head)
            if ok and green and wi.data.get("set_gates") and len(left) == len(order) > 1:
                late = self.set_blocker(wi, left[1:])
                if late is None:
                    ok = None
                elif late:
                    full, n, head, ok = late, self.pr_field(wi, late, "work_pr"), self.pr_field(wi, late, "work_head"), False
            if ok is None or green is None:
                if self.waited_too_long(wi, "gate"):
                    if ok is None:   # set'te sonucu gelmeyen ilk PR: hazır olanın adı yazılmaz
                        full = next((r for r in left if self.gate_ok(wi, self.pr_field(wi, r, "work_head"), self.pr_field(wi, r, "work_pr"), r) is None), full)
                    self.park(wi, f"gate-policy sonucu beklenen sürede gelmedi ({self.pr_ref(wi, full)})", resume_at="gate")
                else:
                    self.store.save(wi)
                return
            self.clear_wait(wi)
            if not (ok and green):
                if green and self.retry_gate(wi, n, head, full):
                    return
                done = [self.pr_ref(wi, r) for r in order if r not in left]
                if green and not done and self.gate_to_tests(wi, full, self.gate_comment(full, n)):
                    return
                # ilk `resume` yalnızca kontrolü yeniler; aynı commit'te yine kalırsa sonraki `resume` verify'ı baştan koşar
                at = "" if wi.data.get("gate_resumed") == head else "gate"
                return self.park(wi, f"{'gate-policy' if not ok else 'ci'} başarısız ({self.pr_ref(wi, full)})" + (f"; merge olmuş PR'lar: {', '.join(done)}" if done else "")
                                 + f":\n\n{self.gate_comment(full, n)[:2500]}", resume_at=at)
            with self.exclusive():   # güncellik kontrolü ile merge arasına başka işin merge'ü giremez
                if len(left) == len(order):
                    if self.notes_due(wi) or self.others_merging(wi):
                        return
                    if self.yields(wi):
                        stack.take(self, wi)
                        return
                    if self.refresh(wi):
                        return
                merged = self.merge(wi, n, f"{wi.data['change_id']}: {issue['title']}", head, "work", full)
                if merged:
                    self.set_pr_field(wi, full, "merge_sha", merged)
                    self.store.save(wi)
            if merged:
                if len(left) == 1:
                    return self.store.transition(wi, "merged_test", "", "PR set merge oldu" if self.multi(wi) else "work item PR'ı merge oldu")
                self.dispatch_gate(wi, self.pr_field(wi, left[1], "work_pr"), left[1])
                self.store.save(wi)
            return
        if wi.step == "holdout":
            if not self.holdout_result(wi, sha):
                return
            self.gate_set(wi, left)
            self.clear_wait(wi)
            return self.store.transition(wi, "verify", "gate", "holdout raporu yazıldı")
        if wi.step == "test_fix":
            # Verify yalnızca testleri reddetti: test writer bulguları giderir (kodu görmez). tests_red'den sonraki
            # test değişikliğidir; audit log'a ayrı event olarak yazılır ve verify baştan çalışır.
            repo.sync()
            _, ch = self.change(wi)
            todo = wi.data["todo"] = wi.data.get("todo") or [wi.repo]
            full = todo[0]
            task = (f"Work item: `{wi.id}`. Change: `{self.change_path(wi, ch, full)}`.\n"
                    "Bu işin testlerini daha önce yazdın; ürün kodu da yazıldı (kodu göremezsin). "
                    + ("" if wi.data.get("spec_amended") else "Testler main'e giren başka bir işin testleriyle çakıştı. " if "<<<<<<<" in wi.data.get("feedback", "") else
                       "Aşağıdaki acceptance testleri kırmızı ve kodu yazan agent'lar nedenin kodda olmadığını söylüyor. Testi onaylı spec'e göre incele: test hatalı, kararsız ya da başka bir işin "
                       "değiştirdiği davranışı bekliyorsa düzelt. Test doğruysa dosya değiştirme, `blocked` gönder ve nedenini yaz. " if wi.data.get("no_change") else "Verifier ya da code reviewer testleri aşağıdaki bulgularla reddetti. ") +
                    "Yalnızca bu bulguları gider; başka testi değiştirme, `trace.yaml` kayıtlarını tutarlı bırak.\n" + self.multi_note(wi, ch, full) + self.behavior_note(wi) +
                    f"\n## Bulgular\n\n{wi.data.get('feedback', '')}\n"
                    + (f"\nBu session yalnızca `{full.split('/')[1]}` testleri içindir; öteki repoların testleri ayrı session'larda güncellenir. Bu repoda değişecek test yoksa dosya değiştirme, `done` gönder.\n"
                       if wi.data.get("spec_amended") and self.multi(wi) else ""))
            res = self.session(wi, "test-writer", task, {}, branch=branch, **self.multi_args(wi, "test-writer", full))
            if res is None:
                return
            if res.request["type"] == "example_change":
                return self.amend_spec(wi, res)
            if wi.data.get("spec_amended") and full != wi.repo and res.request["type"] == "blocked" and not (res.changed or res.deleted or res.violations):
                # hub'ın testi kendi session'ında güncellendi; bu repoda yapacak iş yok demek işi durdurmaz (conduit-hub#245), eksik kalan CI'da görünür
                self.store.audit(wi.id, "test-writer", "tests.unaffected", {"repo": full, "reason": str(res.request.get("reason") or "")[:600]})
                res.request["type"] = "done"
            unchanged = res.request["type"] == "done" and not (res.changed or res.deleted)
            if wi.data.get("test_change") and not res.violations and (unchanged or res.request["type"] == "blocked"):   # test doğruymuş: coder kodu düzeltir
                why = res.request.get("reason") or res.request.get("summary") or "(neden yazılmadı)"
                self.store.audit(wi.id, "test-writer", "test_change.refused", {"repo": full, "reason": str(why)[:600]})
                then = wi.data.pop("after_tests", None) or {}
                wi.data.pop("test_change")
                wi.data.update(todo=list(dict.fromkeys([*(then.get("todo") or []), *([full] if full in self.code_repos(wi) else self.code_repos(wi))])),
                               feedback="Test değişikliği isteğin reddedildi; test doğru, kodu ona göre düzelt. Test writer'ın gerekçesi:\n\n" + str(why) + "\n\n" + (then.get("feedback") or ""))
                return self.store.transition(wi, "build", "", "test writer test değişikliğini reddetti, kod coder'da")
            if (res.request["type"] == "blocked" or unchanged) and not res.violations and not (
                    wi.data.get("no_change") or wi.data.get("spec_amended") or "<<<<<<<" in wi.data.get("feedback", "")):
                # test writer bulguya katılmıyor: gerekçesi reviewer'a bir kez gider; yine reddederse `verify_test_fix` sınırı işi park eder
                why = str(res.request.get("reason") or res.request.get("summary") or "(neden yazılmadı)")
                self.store.audit(wi.id, "test-writer", "finding.disputed", {"repo": full, "reason": why[:600]})
                if len(todo) > 1:   # "bu repoda iş yok" öteki reponun düzeltmesini iptal etmez
                    wi.data["objection"] = why
                    todo.pop(0)
                    return self.store.save(wi)
                self.clear_wait(wi)
                if then := wi.data.pop("after_tests", None):   # aynı ret kodu da hedefliyordu: önce kod düzelir, itiraz sonraki incelemeye kalır
                    wi.data.update(then, objection=why)
                    return self.store.transition(wi, "build", "", "test writer test bulgusuna katılmadı, kod coder'da")
                wi.data.update(objection=why, feedback="", todo=[])
                if wi.data.pop("tests_fixed", None):   # öteki reponun testi bu turda değişti: önce CI
                    return self.store.transition(wi, "build", "ci", "testlerin bir bölümü düzeltildi, kalan bulguya itiraz var")
                return self.store.transition(wi, "verify", "", "test writer bulguya katılmadı, gerekçesiyle yeniden inceleniyor")
            if res.request["type"] != "done" or res.violations or (unchanged and not wi.data.get("spec_amended")):
                return self.park(wi, "test düzeltme turu sonuçsuz: " + (", ".join(res.violations) or json.dumps(res.request, ensure_ascii=False)[:600] or "değişiklik yok"))
            previous = self.pr_field(wi, full, "work_head")
            if not unchanged:
                new = sessions.push(res, self.repo(full), branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"test-fix: {ch.id}", policy=self.policy, token=self.role_token(res.role, full))
                self.store.audit(wi.id, "test-writer", "tests.changed_after_red", {"repo": full, "sha": new, "previous": previous, "changed": res.changed, "deleted": res.deleted})
                self.set_pr_field(wi, full, "work_head", new)
                wi.data["tests_moved"] = isinstance(wi.data.get("spec_amended"), str)
            todo.pop(0)
            if todo:
                wi.data["tests_fixed"] = wi.data.get("tests_fixed") or not unchanged
                return self.store.save(wi)
            wi.data.pop("tests_fixed", None)
            wi.data["feedback"] = ""
            amended = wi.data.pop("spec_amended", None)
            changed = wi.data.pop("test_change", None)
            self.clear_wait(wi)
            if wi.data.pop("tests_moved", None) and isinstance(amended, str):   # spec yeni davranış istedi, kodu daha yazılmadı: koşu kesin kırmızı olurdu
                wi.data.pop("after_tests", None)
                wi.data.update(todo=[], coder_first=amended)
                return self.store.transition(wi, "build", "ci", "düzeltilen spec'in testleri yazıldı, önce kod")
            if (amended or changed) and wi.data.get("after_tests") and self.resume_step(wi, "build") == "ci":
                wi.data.pop("after_tests")   # kod zaten yazılı: coder'ın elindeki hata raporu eski testlere aittir, önce koşu yinelenir
                wi.data.update(todo=[], no_change=0)
                return self.store.transition(wi, "build", "ci", "testler düzeltildi, koşu yineleniyor")
            if then := wi.data.pop("after_tests", None):
                wi.data.update(then)
                return self.store.transition(wi, "build", "", "testler düzeltildi, kod coder'da")
            return self.store.transition(wi, "build", "ci", f"testler düzeltildi ({self.pr_field(wi, full, 'work_head')[:7]})")
        repo.sync()
        fy = self.factory_yaml(repo)
        table = self.policy.path_table(fy)
        # Main'i sırası gelince alır, ama incelenmek için onu beklemez: diff işin kendi değişikliğidir, main alınınca değişmezse inceleme geçerli kalır
        # (`verdict.carried`). Koşu 9'da işler sırada toplam 119 dakika incelenmeden bekledi.
        if not (self.behind(wi) and self.yields(wi)) and self.refresh(wi):
            return
        mark = self.fingerprint(wi)
        if wi.data.get("reviewed") == mark:   # main ile birleştirme işin değişikliğini değiştirmedi
            for role in ("verifier", "code-reviewer"):
                for r in order:
                    self.set_status(r, self.pr_field(wi, r, "work_head"), ctx[role], True, "değişiklik aynı; önceki inceleme geçerli", role=role)
            self.store.audit(wi.id, "orchestrator", "verdict.carried", {"heads": {r: self.pr_field(wi, r, "work_head") for r in order}})
            return self.verified(wi, left[0], sha)
        if time.time() < self._limit_until and wi.data.get("limit_told"):   # kullanım sınırı beklenirken inceleme her turda yeniden hazırlanmaz (conduit-hub#456: 195 satır)
            return
        results = self.results(wi, "verify")
        if results is None:
            return
        run = results[wi.repo][0]
        _, ch = self.change(wi)
        ci_md = f"CI sonucu: **{run['conclusion']}** (commit {sha[:7]})\n\n" + self.digest(wi, results, fy)
        tr = wi.data.get("tests_red", {})
        red_md = f"tests-red (test writer'ın commit'i {tr.get('sha', '')[:7]}): `{tr.get('value')}`\n\n" + "\n".join(
            f"- `{t['file']}` {t['name']}: {t['class']} {t['reason']}" for t in tr.get("tests", []))
        if late := self.late_tests(wi):
            red_md += ("\n\n## Ürün kodundan sonra değişen test dosyaları\n\nBu dosyalar kod yazıldıktan sonra değişti (onaylı spec sonradan düzeltildi ya da bir bulgu giderildi). "
                       "Yukarıda adı geçmeyen testleri için kırmızı kanıt üretilemez.\n\n" + "\n".join(f"- `{p}`" for p in late))
        failures, jobs = [], []
        behavior = self.behavior_note(wi)
        for role in ("verifier", "code-reviewer"):
            inputs = {"ci.md": ci_md, "tests-red.md": red_md}
            if role == "code-reviewer":
                patch = []
                for r in order:
                    rr, head = self.repo(r), self.pr_field(wi, r, "work_head")
                    if r != wi.repo:
                        rr.sync()
                    changed = [f for f in rr.changed_files("origin/main", head) if table.classify(f) in ("code", "test")]
                    if changed or not self.multi(wi):
                        patch.append((f"# repo: {r.split('/')[1]}\n" if self.multi(wi) else "") + rr.diff("origin/main", head, changed))
                inputs["diff.patch"] = "\n".join(patch)
                if shots := self.screens(wi, results[wi.repo][1]):
                    inputs |= shots
            task = (f"Work item: `{wi.id}`. Change: `repo/openspec/changes/{ch.id}/`. İncelenen commit: `{sha}`.\n"
                    f"CI sonucu `input/ci.md`, tests-red sonucu `input/tests-red.md` dosyasında."
                    + (" Değişikliğin diff'i `input/diff.patch` dosyasında." if role == "code-reviewer" else "")
                    + (" Bu commit'in ekran görüntüleri `input/screens/` altında, hangisinin hangi senaryo olduğu `input/screens.md`'de; her birini aç ve bak." if "screens.md" in inputs else "")
                    + (self.multi_note(wi, ch, wi.repo) + "Service repo'larının unit test'leri ve kodu `context/<repo>/` altındadır (rolünün gördüğü kadarı). "
                       "Bulgunun `path`'ini service repo'sunda `<repo>/<yol>` biçiminde yaz.\n" if self.multi(wi) else "") + behavior
                    + (f"\n## Test writer'ın itirazı\n\nÖnceki incelemede testler reddedildi. Test writer bulguya katılmadı ve test değiştirmedi. Gerekçesini koda ve spec'e bakarak kendin değerlendir; "
                       f"haklıysa bulguyu bırak, değilse neyin nasıl düzeltilmesi gerektiğini somut yaz.\n\n{wi.data['objection']}\n" if wi.data.get("objection") else "")
                    + (f"\n## Önceki incelemenin bulguları\n\nİş bu bulgularla geri gönderilmişti. Her birinin giderilip giderilmediğine bugünkü koda ve testlere bakarak karar ver; yeşil CI tek başına kanıt değildir. "
                       f"Giderilmeyeni yeniden yaz, gerçek olmayanı bırak.\n\n{wi.data['rejected'][:6000]}\n" if wi.data.get("rejected") else ""))
            jobs.append(dict(role=role, task=task, inputs=inputs, branch=branch, **self.multi_args(wi, role, wi.repo)))
        for role, res in zip(("verifier", "code-reviewer"), self.parallel(wi, jobs)):
            if res is None:
                return
            if res.request["type"] == "example_change":
                return self.amend_spec(wi, res)
            if res.request["type"] != "done" or res.verdict is None:
                return self.park(wi, f"{role} `{res.request['type']}` talebi gönderdi: {request_text(res.request)}", need="product")
            v = res.verdict
            passed = v["verdict"] == "pass"
            if role == "code-reviewer":  # eşik veridir
                floor = SEVERITY.index(self.policy.limits["code_reviewer"]["fail_severity"])
                passed = not any(SEVERITY.index(f["severity"]) >= floor and f["category"] != "out_of_scope_note" for f in v["findings"])
            for r in order:
                self.set_status(r, self.pr_field(wi, r, "work_head"), ctx[role], passed, v["summary"], role=role)
            rows = "\n".join(f"| {f['severity']} | {f['category']} | {f.get('target', '')} | `{f.get('path', '')}`{':' + str(f['line']) if f.get('line') else ''} | {f['summary']} |" for f in v["findings"])
            self.comment(wi.repo, pr_no, f"### {'✅' if passed else '❌'} {role}: {v['summary']}\n\n" + (
                "| Seviye | Kategori | Hedef | Yer | Bulgu |\n| :-- | :-- | :-- | :-- | :-- |\n" + rows if rows else "Bulgu yok.") + f"\n\n<sub>commit `{sha[:7]}`</sub>")
            items = [{k: f[k] for k in ("severity", "category", "target", "path", "line", "summary") if f.get(k) is not None} for f in v["findings"]]
            self.store.audit(wi.id, role, "verdict", {"sha": sha, "heads": {r: self.pr_field(wi, r, "work_head") for r in order}, "session": res.workspace.name if res.workspace else "", "pass": passed, "summary": v["summary"], "findings": len(items), "items": items})
            wi.data.setdefault("findings", {})[role] = items   # son verdict; iş kapanırken takip issue'suna yazılır
            self.store.save(wi)
            if not passed:
                failures.append((role, v))
        wi.data.pop("objection", None)
        wi.data.pop("after_tests", None)   # yarıda park edilmiş bir turdan kalmış olabilir
        if not failures:
            wi.data["reviewed"] = mark
            wi.data.pop("rejected", None)
            return self.verified(wi, left[0], sha)

        def told(target: str = "") -> str:
            return "\n\n".join(f"### {role} reddetti: {v['summary']}\n" + "\n".join(
                f"- [{f['severity']}/{f['category']}/{f.get('target', 'code')}] `{f.get('path', '')}`: {f['summary']}" for f in rows)
                for role, v in failures if (rows := [f for f in v["findings"] if target in ("", f.get("target", "code"))]) or not target)

        def blocking(findings) -> list[str]:   # `low` bulgu düzeltme istemez: yalnızca onun geçtiği repoya session açılmaz (conduit-hub#341)
            rows = list(findings)
            return [f.get("path", "") for f in rows if f["severity"] != "low"] or [f.get("path", "") for f in rows]
        fb = wi.data["rejected"] = told()
        targets = {f.get("target", "code") for _, v in failures for f in v["findings"]}
        if targets == {"test"}:
            rounds = wi.data.setdefault("rounds", {})
            if rounds.get("verify_test_fix", 0) >= self.policy.limits["rounds"].get("verify_test_fix", 0):
                return self.park(wi, "bulgular yalnızca testleri hedefliyor ve test düzeltme turu sınırı doldu (`rounds.verify_test_fix`):\n\n" + fb)
            rounds["verify_test_fix"] = rounds.get("verify_test_fix", 0) + 1
            wi.data["feedback"] = fb
            wi.data["todo"] = self.targets(wi, blocking(f for _, v in failures for f in v["findings"]))
            return self.store.transition(wi, "verify", "test_fix", "verify reddi yalnızca testleri hedefliyor")
        hit = self.targets(wi, [f.get("path", "") for _, v in failures for f in v["findings"] if f.get("target", "code") == "code"])
        wi.data["todo"] = [r for r in hit if r in self.code_repos(wi)] or list(self.code_repos(wi))
        if not self.bump(wi, "build", fb):
            return
        if "test" in targets:   # test bulgusunu coder gideremez: önce test writer, sonra coder (conduit-hub#203'te zayıf test böyle merge oldu)
            wi.data["after_tests"] = {"todo": list(wi.data["todo"]), "feedback": told("code") + "\n\nTest bulguları ayrıca test writer'a gitti; testler bu turda değişmiş olabilir."}
            wi.data.update(feedback=told("test"), todo=self.targets(wi, blocking(f for _, v in failures for f in v["findings"] if f.get("target", "code") == "test")))
            return self.store.transition(wi, "verify", "test_fix", "verify reddi testleri ve kodu hedefliyor, önce testler")
        self.store.transition(wi, "build", "", "verify reddi")

    def screens(self, wi: WorkItem, reports: Path) -> dict:
        """Code reviewer'ın bakacağı ekranlar. Alınamazsa inceleme ekransız sürer."""
        try:
            limit = self.policy.limits["code_reviewer"].get("screens", 0)
            if not limit or not (reports / "evidence").is_dir():
                return {}
            e = self.effect(wi)
            out = evidence.screens(reports, {i: e.new[i].title for i in e.own}, limit)
            self.store.audit(wi.id, "orchestrator", "screens.shown", {"images": sum(k.endswith(".jpg") for k in out)})
            return out
        except Exception as e:
            self.store.audit(wi.id, "orchestrator", "error", {"where": "screens", "error": f"{type(e).__name__}: {e}"[:300]})
            return {}

    def late_tests(self, wi: WorkItem) -> list[str]:
        """Ürün kodu yazıldıktan sonra değişen test dosyaları; audit log'dan okunur."""
        rows = [r["detail"] for r in self.store.audit_rows(wi.id, limit=2000) if r["event"] == "tests.changed_after_red"]
        return sorted({f"{d['repo'].split('/')[1]}: {p}" for d in rows for p in d["changed"]})

    def verified(self, wi: WorkItem, first: str, sha: str) -> None:
        self.clear_wait(wi)
        if (wi.data.get("holdout") or {}).get("run_sha") == sha:
            return self.store.transition(wi, "verify", "holdout", "verifier ve code reviewer geçti; holdout raporu bekleniyor")
        self.gate_set(wi, [r for r in self.pr_set(wi) if not self.pr_field(wi, r, "merge_sha")])
        self.store.transition(wi, "verify", "gate", "verifier ve code reviewer geçti")

    # --- merged_test → deployed_test → archive ---------------------------------------------------
    def s_merged_test(self, wi: WorkItem, issue: dict) -> None:
        run = self.ci_run(wi.repo, wi.data["merge_sha"], workflow="deploy")
        if run is None or run["status"] != "completed":
            if self.waited_too_long(wi, "deploy"):
                self.park(wi, "test deploy'u beklenen sürede tamamlanmadı")
            else:
                self.store.save(wi)
            return
        self.clear_wait(wi)
        if run["conclusion"] != "success":
            return self.park(wi, f"test environment'a deploy başarısız: {run['html_url']}. Geri alma yolu: merge commit'ini revert eden insan PR'ı.")
        wi.data["deploy_run"] = run["html_url"]
        self.store.transition(wi, "deployed_test", "archive", "test deploy'u ve health geçti")

    def s_deployed_test(self, wi: WorkItem, issue: dict) -> None:
        branch = f"wi/{wi.id}/archive"
        repo = self.repo(wi.repo)
        if wi.step == "archive":
            repo.sync()
            change_id = wi.data["change_id"]
            if change_id not in list_changes(self.change(wi)[0]):
                return self.finish(wi)
            if self.archiving(wi, repo):
                return self.store.save(wi)
            e = self.effect(wi)   # arşivden sonra change'in main'deki spec'e etkisi okunamaz
            wi.data["own_scenarios"] = {i: e.new[i].title for i in e.own}
            cli = self.policy.versions["openspec"]
            npx = shutil.which("npx")

            def apply(wt: Path) -> None:
                if not (wt / "openspec" / "changes" / change_id).exists():
                    return   # önceki denemede push edilmiş; PR'ı ya açılmıştır ya açılacaktır
                p = subprocess.run([npx, "-y", f"@fission-ai/openspec@{cli}", "archive", change_id, "-y"], cwd=wt, capture_output=True, text=True, encoding="utf-8", errors="replace")
                if p.returncode != 0 or (wt / "openspec" / "changes" / change_id).exists():
                    raise RuntimeError(f"openspec archive başarısız: {(p.stdout + p.stderr)[-600:]}")
            try:
                sha = repo.commit_and_push(branch, "origin/main", apply, f"archive: {change_id}\n\nFactory-Work-Item: {wi.id}\nFactory-Role: archive\n",
                                           ("factory archive", self.policy.identity["bootstrap_commit_email"]), token=self.role_token("archive", wi.repo)) or repo.sha(f"origin/{branch}")
            except Exception as e:
                if self.bump(wi, "archive", str(e)):
                    self.store.save(wi)
                return
            pr = self.open_pr("archive", wi.repo, branch, f"archive: {change_id}",
                              f"`{change_id}` change'i arşive taşınır ve spec'i `openspec/specs/` altına işlenir.\n\nIntent: #{wi.issue}\nWork item: `{wi.id}`\n")
            wi.data.update(archive_pr=pr, archive_head=sha)
            self.dispatch_gate(wi, pr)
            self.clear_wait(wi)
            return self.store.transition(wi, "deployed_test", "archive_ci", f"archive PR'ı açıldı (#{pr})")
        if wi.step == "archive_ci":
            sha, pr_no = wi.data["archive_head"], wi.data["archive_pr"]
            if self.gh.get(f"repos/{wi.repo}/pulls/{pr_no}")["merged"]:
                return self.finish(wi)
            if self.regate(wi, pr_no):
                return
            ok, green = self.gate_ok(wi, sha, pr_no), self.checks_green(wi.repo, sha)
            if ok is None or green is None:
                if self.waited_too_long(wi, "archive"):
                    self.park(wi, f"archive PR'ının kontrolleri beklenen sürede gelmedi (#{pr_no})", resume_at="archive_ci")
                else:
                    self.store.save(wi)
                return
            self.clear_wait(wi)
            if not (ok and green):
                if (green and self.retry_gate(wi, pr_no, sha)) or (not green and self.rerun_ci(wi, wi.repo, sha)):
                    return
                return self.park(wi, f"archive PR'ı kontrolleri geçemedi (#{pr_no}). Ürün test environment'ta çalışıyor; yalnızca arşiv adımı kaldı.", resume_at="archive_ci")
            if self.merge(wi, pr_no, f"archive: {wi.data['change_id']}", sha, "archive"):
                self.finish(wi)

    def archiving(self, wi: WorkItem, repo: Repo) -> bool:
        """Aynı capability'ye yazan başka bir archive PR'ı sürüyor mu? İkisi aynı spec dosyasını değiştirir; ikincisi güncel main'den üretilir."""
        def caps(change: str) -> set[str]:
            root = f"openspec/changes/{change}/specs/"
            return {f[len(root):].split("/")[0] for f in repo.files("origin/main") if f.startswith(root)}
        mine = caps(wi.data["change_id"])
        return any(w.state == "deployed_test" and (w.step == "archive_ci" or (w.step == "archive" and w.id < wi.id)) and caps(w.data.get("change_id", "")) & mine
                   for w in self.siblings(wi))

    def track_findings(self, wi: WorkItem) -> None:
        """Son verdict'lerin işi tutmayan bulgularını hub'da iş başına bir issue'ya yazar. Hata işin kapanmasını tutmaz."""
        rows = [(role, f) for role, fs in wi.data.get("findings", {}).items() for f in fs if f["category"] not in self.policy.limits["orchestrator"].get("findings_skip", [])]
        if not rows or wi.data.get("findings_issue") or not self.policy.limits["orchestrator"]["findings_issue"]:
            return
        rows.sort(key=lambda r: -SEVERITY.index(r[1]["severity"]))
        body = (f"{MARK}\n`{wi.data.get('change_id')}` işinin (#{wi.issue}) reviewer bulguları. İşi tutmadılar ve hâlâ açıklar. "
                "Giderilen ya da kabul edilen satırı işaretleyin; hepsi bitince issue'yu kapatın. Fabrika bu issue'dan kendiliğinden iş başlatmaz; "
                "düzeltilmesini istediğiniz satırları sırasıyla yazın: `/fix 1 3` (yalnızca `/fix`: düzeltilecek bütün satırlar).\n\n"
                + "\n".join(f"- [ ] **{f['severity']}** / {f['category']} ({role}) `{f.get('path', '')}{':' + str(f['line']) if f.get('line') else ''}`: "
                            + " ".join(f["summary"].split()) for role, f in rows)
                + f"\n\nPR'lar: {self.pr_refs(wi)}. Work item: `{wi.id}`\n")
        try:
            n = self.gh.post(f"repos/{wi.repo}/issues", {"title": f"Reviewer bulguları: {wi.data.get('change_id')}", "body": body})["number"]
            wi.data["findings_issue"] = n
            self.store.save(wi)
            self.store.audit(wi.id, "orchestrator", "findings.tracked", {"repo": wi.repo, "issue": n, "findings": len(rows)})
            self.label(wi.repo, n, add=["reviewer-findings"])
        except Exception as e:
            self.store.audit(wi.id, "orchestrator", "error", {"where": "track_findings", "error": f"{type(e).__name__}: {e}"[:300]})

    def backup(self) -> None:
        """Kayıtların yedeği. Hata işi tutmaz; audit log'a yazılır."""
        try:
            f = self.store.backup(self.policy.limits["orchestrator"]["backup_keep"])
            self.store.audit(None, "orchestrator", "backup.written", {"file": str(f)})
        except Exception as e:
            self.store.audit(None, "orchestrator", "error", {"where": "backup", "error": f"{type(e).__name__}: {e}"[:300]})

    def finish(self, wi: WorkItem) -> None:
        self.track_findings(wi)
        findings.close(self, wi)
        if self.policy.limits["orchestrator"]["evidence"]:
            wi.data["evidence"] = "pending"
        self.store.transition(wi, "deployed_test", "done", "arşivlendi")
        self.check_chain(wi)
        self.backup()
        self.label(wi.repo, wi.issue, remove=["needs:product", "needs:technical"])
        self.comment(wi.repo, wi.issue, f"✅ **İş tamamlandı** (`deployed_test`).\n\n- Spec: #{wi.data.get('spec_pr')}\n- Kod ve testler: {self.pr_refs(wi)}\n"
                     f"- Archive: #{wi.data.get('archive_pr')}\n- Test deploy'u: {wi.data.get('deploy_run')}\n"
                     + (f"- Açık reviewer bulguları: #{wi.data['findings_issue']}\n" if wi.data.get("findings_issue") else "") +
                     (f"- Karar zinciri: [audit kaydı](https://github.com/{self.org}/{rec}/blob/main/{job_dir(wi)}/trace.md) (private; birkaç dakika içinde yazılır)\n" if (rec := self.policy.limits["orchestrator"]["records_repo"]) else "") +
                     f"- Maliyet: {wi.cost_usd:.2f} USD\n\n"
                     "Geri alma yolu: work item PR'ının merge commit'ini revert eden insan PR'ı.")
        self.gh.patch(f"repos/{wi.repo}/issues/{wi.issue}", {"state": "closed", "state_reason": "completed"})

    def s_cancelled(self, wi: WorkItem, issue: dict) -> None:
        return
