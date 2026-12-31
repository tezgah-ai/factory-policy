"""gate-policy'nin giriş noktası.

  python -m checks.gate_policy --repo owner/name --pr 12
  python -m checks.gate_policy --repo owner/name --sha <head sha>     # status / check_run event'leri

Sonucu PR'ın head SHA'sına commit status olarak yazar (`gate-policy`; spec PR'ında ayrıca `intent-lint`)
ve PR'da tek bir yorumu günceller. PR'ın içeriği yalnızca veri olarak indirilir; hiçbir şey çalıştırılmaz.
"""
from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from ..common.github import GitHub, GitHubError
from ..common.policy import Policy
from ..common.result import Result
from .. import archive_replay
from . import Commit, PRData, evaluate

MARKER = "<!-- factory:gate-policy -->"
ZERO = "0" * 40


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def checkout(repo: str, sha: str, dest: Path, token: str | None, depth: int = 50) -> Path:
    """Verilen commit'i veri olarak indirir. Hook, submodule ve LFS çalıştırılmaz."""
    dest.mkdir(parents=True, exist_ok=True)
    git("init", "-q", cwd=dest)
    url = f"https://github.com/{repo}.git"
    auth = ["-c", f"http.extraheader=AUTHORIZATION: basic {_basic(token)}"] if token else []
    p = git(*auth, "-c", "core.hooksPath=/dev/null", "fetch", "-q", f"--depth={depth}", url, sha, cwd=dest)
    if p.returncode != 0:
        raise RuntimeError(f"fetch başarısız ({repo}@{sha[:7]}): {p.stderr.strip()[:300]}")
    git("-c", "core.hooksPath=/dev/null", "-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD", cwd=dest)
    return dest


def _basic(token: str) -> str:
    import base64
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def mechanical(tree: Path, sha: str, parents: list[str], names: list[str]) -> set[str]:
    """Merge commit'te içeriği git'in kendi birleştirmesiyle aynı olan dosyalar: iki dal aynı dosyanın farklı yerlerine dokunmuş ya da
    conflict işaretleriyle bırakılmıştır, içeriği kimse yazmamıştır. Birleştirme burada yeniden hesaplanır; hesaplanamazsa boş küme döner."""
    def run(*a: str) -> str:
        r = subprocess.run(["git", *a], cwd=tree, capture_output=True)
        if r.returncode not in (0, 1):
            raise OSError(r.stderr.decode("utf-8", "replace")[:300])
        return r.stdout.decode("utf-8", "replace")

    def text(rev: str, name: str) -> list[str]:   # işaretlerin yanındaki dal adı önemsizdir
        return [re.sub(r"^(<{7}|>{7}|\|{7}) .*", r"\1", ln) for ln in run("show", f"{rev}:{name}").split("\n")]
    try:
        merged = run("merge-tree", "--write-tree", *parents).split("\n", 1)[0].strip()
        if not re.fullmatch(r"[0-9a-f]{40,64}", merged):
            return set()
    except OSError:
        return set()
    out = set()
    for n in names:
        try:
            out |= {n} if text(merged, n) == text(sha, n) else set()
        except OSError:   # dosya iki taraftan birinde yok
            pass
    return out


def commit_files(gh: GitHub, repo: str, c: dict, tree: Path | None = None) -> list[dict]:
    """Commit'in dokunduğu dosyalar. Merge commit'te yalnızca iki parent'tan da farklı olan ve git'in kendi birleştirmesinden ayrılan dosyalar."""
    parents = [p["sha"] for p in c["parents"]]
    sha = c["sha"]
    if len(parents) < 2:
        detail = gh.get(f"repos/{repo}/commits/{sha}")
        return [{"filename": f["filename"], "status": f["status"], "previous_filename": f.get("previous_filename")} for f in detail.get("files", [])]
    sets = []
    for p in parents:
        cmp_ = gh.get(f"repos/{repo}/compare/{p}...{sha}")
        sets.append({f["filename"]: f for f in cmp_.get("files", [])})
    both = set(sets[0]) & set(sets[1])
    if both and tree:
        both -= mechanical(tree, sha, parents, sorted(both))
    return [{"filename": n, "status": sets[0][n]["status"]} for n in sorted(both)]


def pushers(gh: GitHub, repo: str, branch: str, shas: list[str]) -> dict[str, dict]:
    """PR commit'lerini, onları branch'e getiren push'un actor'ına eşler (repository activity; F2-D6).

    Pencere head ref'in son oluşturulma kaydından başlar. Kayıt gecikebilir; head SHA görünene kadar beklenir.
    Zorla push daha önce branch'in ucu olmuş bir commit'e dönüyorsa yeni bir şey yazmaz: commit'ler ilk getirenindir (merge stack'ten çıkan iş).
    """
    index = {s: i for i, s in enumerate(shas)}
    for attempt in range(6):
        acts = gh.paginate(f"repos/{repo}/activity", params={"ref": f"refs/heads/{branch}"}, limit=300)
        acts.reverse()  # eskiden yeniye
        start = max((i for i, a in enumerate(acts) if a["activity_type"] == "branch_creation"), default=None)
        if start is not None and any(a["after"] == shas[-1] for a in acts[start:]):
            break
        time.sleep(5)
    else:
        return {}
    out: dict[str, dict] = {}
    tips: dict[str, dict] = {}
    for a in acts[start:]:
        if a["activity_type"] not in ("branch_creation", "push", "force_push"):
            continue
        if a["activity_type"] == "force_push":
            out = dict(tips.get(a["after"], {}))  # geçmiş yeniden yazıldı; güncel commit'lerin hepsi bu push'a aittir
        idx = index.get(a["after"])
        if idx is None:
            continue
        for s in shas[: idx + 1]:
            out.setdefault(s, a["actor"])
        tips.setdefault(a["after"], dict(out))
    return out


def collect(gh: GitHub, repo: str, number: int, workdir: Path, kill_switch: str | None, policy: Policy | None = None) -> PRData:
    pr = gh.get(f"repos/{repo}/pulls/{number}")
    files = gh.paginate(f"repos/{repo}/pulls/{number}/files")
    raw = gh.paginate(f"repos/{repo}/pulls/{number}/commits")
    shas = [c["sha"] for c in raw]
    same_repo = (pr["head"].get("repo") or {}).get("full_name") == repo
    who = pushers(gh, repo, pr["head"]["ref"], shas) if same_repo and shas else {}
    reviews = gh.paginate(f"repos/{repo}/pulls/{number}/reviews")
    statuses: dict[str, dict] = {}
    for s in gh.paginate(f"repos/{repo}/commits/{pr['head']['sha']}/statuses"):
        statuses.setdefault(s["context"], s)  # API en yeniyi önce verir
    token = gh.token
    head_repo = (pr["head"].get("repo") or {}).get("full_name") or repo
    pr_dir = checkout(head_repo, pr["head"]["sha"], workdir / f"pr-{number}", token)
    commits = [Commit(c["sha"], c["commit"]["message"], [p["sha"] for p in c["parents"]], commit_files(gh, repo, c, pr_dir), who.get(c["sha"])) for c in raw]
    base_sha = gh.get(f"repos/{repo}/branches/{pr['base']['ref']}")["commit"]["sha"]
    base_dir = checkout(repo, base_sha, workdir / f"base-{number}", token)
    data = PRData(repo, number, pr, files, commits, reviews, statuses, pr_dir, base_dir, kill_switch)
    if (fork := fork_sha(gh, repo, base_sha, pr["head"]["sha"])) != base_sha:   # main PR'dan sonra ilerlemiş
        data.fork_dir = checkout(repo, fork, workdir / f"fork-{number}", token)
    owner, short = repo.split("/")
    hub = policy.hub_of(short) if policy else None
    if hub and hub != short:
        hub_sha = gh.get(f"repos/{owner}/{hub}/branches/main")["commit"]["sha"]
        data.hub_dir = checkout(f"{owner}/{hub}", hub_sha, workdir / f"hub-{number}", token)
    data.contracts = lambda path: contracts(gh, repo, base_sha, pr["head"]["sha"], path)
    data.pr_merged = lambda other: pr_merged(gh, f"{owner}/{other}", pr["head"]["ref"])
    return data


def fork_sha(gh: GitHub, repo: str, base: str, head: str) -> str:
    """PR'ın main'den ayrıldığı commit; branch main'i aldıysa aldığı commit."""
    return gh.get(f"repos/{repo}/compare/{base}...{head}")["merge_base_commit"]["sha"]


def contracts(gh: GitHub, repo: str, base: str, head: str, path: str) -> tuple[str | None, str | None]:
    """Karşılaştırma PR'ın main'den ayrıldığı commit'e göredir: main'e sonradan eklenen endpoint kaldırılmış sayılmaz."""
    return contract_text(gh, repo, fork_sha(gh, repo, base, head), path), contract_text(gh, repo, head, path)


def contract_text(gh: GitHub, repo: str, sha: str, path: str) -> str | None:
    """Contract repoda bir dosyadır ya da koddan üretilir: `reports/` altındaki yol, o commit'in `ci` koşusunun raporundan okunur
    (gate-policy PR'ın kodunu çalıştırmaz). Yoksa None."""
    if not path.startswith("reports/"):
        try:
            return gh.request("GET", f"repos/{repo}/contents/{path}", accept="application/vnd.github.raw+json", raw=True, params={"ref": sha}).decode("utf-8")
        except GitHubError as e:
            if e.status == 404:
                return None
            raise
    runs = [r for r in gh.get(f"repos/{repo}/actions/runs", params={"head_sha": sha, "per_page": 50})["workflow_runs"] if r["name"] == "ci" and r["status"] == "completed"]
    if not runs:
        raise RuntimeError(f"{sha[:7]} commit'inin ci koşusu yok")
    run = max(runs, key=lambda r: (r["run_number"], r.get("run_attempt", 1)))
    art = next((a for a in gh.get(f"repos/{repo}/actions/runs/{run['id']}/artifacts")["artifacts"] if a["name"] == "factory-reports" and not a["expired"]), None)
    if art is None:
        raise RuntimeError(f"{sha[:7]} commit'inin ci raporu yok ya da süresi dolmuş")
    with zipfile.ZipFile(io.BytesIO(download(gh, art["archive_download_url"]))) as z:
        name = path.removeprefix("reports/")
        return z.read(name).decode("utf-8") if name in z.namelist() else None


def download(gh: GitHub, url: str) -> bytes:
    """Artifact'ı indirir; yönlendirilen imzalı URL'ye token gönderilmez."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {gh.token}", "User-Agent": "factory-policy"})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location")
        if e.code not in (301, 302, 303, 307) or not loc:
            raise
    with urllib.request.urlopen(loc, timeout=120) as r:
        return r.read()


def pr_merged(gh: GitHub, repo: str, branch: str) -> bool:
    """`branch`'ten main'e açılmış PR merge olmuş ve aynı branch'ten açık PR kalmamış."""
    prs = [p for p in gh.paginate(f"repos/{repo}/pulls", params={"state": "all", "head": f"{repo.split('/')[0]}:{branch}", "base": "main"})
           if p["head"]["ref"] == branch]
    return any(p.get("merged_at") for p in prs) and not any(p["state"] == "open" for p in prs)


def set_status(gh: GitHub, repo: str, sha: str, context: str, ok: bool, description: str, url: str | None = None) -> None:
    body = {"state": "success" if ok else "failure", "context": context, "description": description[:140]}
    if url:
        body["target_url"] = url
    gh.post(f"repos/{repo}/statuses/{sha}", body)


def upsert_comment(gh: GitHub, repo: str, number: int, body: str) -> None:
    body = MARKER + "\n" + body
    for c in gh.paginate(f"repos/{repo}/issues/{number}/comments"):
        if MARKER in (c.get("body") or ""):
            if c["body"] != body:
                gh.patch(f"repos/{repo}/issues/comments/{c['id']}", {"body": body})
            return
    gh.post(f"repos/{repo}/issues/{number}/comments", {"body": body})


def run_one(gh: GitHub, policy: Policy, repo: str, number: int, kill_switch: str | None, *, dry_run: bool, workdir: Path) -> Result:
    data = collect(gh, repo, number, workdir, kill_switch, policy)
    if data.pr["state"] != "open":
        return Result("gate-policy", notes=[f"PR #{number} açık değil; değerlendirilmedi"])
    data.archive_replay = lambda change_id: archive_replay.replay(data.base_dir, change_id, str(policy.versions["openspec"]))
    data.issue_closed = lambda n: gh.get(f"repos/{repo}/issues/{n}")["state"] == "closed"
    res = evaluate(data, policy)
    sc = policy.identity["status_contexts"]
    run_url = None
    if os.environ.get("GITHUB_RUN_ID"):
        run_url = f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    md = res.markdown()
    if data.intent_lint is not None:
        md += "\n" + data.intent_lint.markdown()
    if res.data.get("unlinked_tests"):
        md += f"\n@{repo.split('/')[0]}/technical onaylı bir intent'e bağlı olmayan assertion değişikliği var: {', '.join(res.data['unlinked_tests'])}.\n"
    md += f"\n<sub>head `{data.head_sha[:7]}` · factory-policy `{os.environ.get('FACTORY_POLICY_SHA', '?')[:7]}`</sub>\n"
    if dry_run:
        print(md)
        return res
    if data.intent_lint is not None:
        set_status(gh, repo, data.head_sha, sc["intent_lint"], data.intent_lint.ok, data.intent_lint.summary_line(), run_url)
    set_status(gh, repo, data.head_sha, sc["gate_policy"], res.ok, res.summary_line(), run_url)
    try:
        upsert_comment(gh, repo, number, md)
    except GitHubError as e:  # yorum yazılamaması sonucu değiştirmez
        print(f"uyarı: yorum yazılamadı: {e}", file=sys.stderr)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## PR #{number}\n\n{md}\n")
    return res


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="gate-policy")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--pr", type=int)
    ap.add_argument("--sha", help="bu head SHA'ya sahip açık PR'lar değerlendirilir")
    ap.add_argument("--all-open", action="store_true", help="repodaki bütün açık PR'lar (kill switch kapanınca)")
    ap.add_argument("--kill-switch", default=os.environ.get("FACTORY_KILL_SWITCH"), help="organization variable'ın değeri; verilmezse okunamadı sayılır")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    gh, policy = GitHub(), Policy()
    if a.pr:
        numbers = [a.pr]
    elif a.sha:
        numbers = [p["number"] for p in gh.get(f"repos/{a.repo}/commits/{a.sha}/pulls") if p["state"] == "open" and p["head"]["sha"] == a.sha]
    elif a.all_open:
        numbers = [p["number"] for p in gh.paginate(f"repos/{a.repo}/pulls", params={"state": "open"})]
    else:
        ap.error("--pr, --sha ya da --all-open gerekli")
    if not numbers:
        print("değerlendirilecek açık PR yok")
        return 0
    rc = 0
    with tempfile.TemporaryDirectory() as tmp:
        for n in numbers:
            try:
                res = run_one(gh, policy, a.repo, n, a.kill_switch, dry_run=a.dry_run, workdir=Path(tmp))
                print(f"PR #{n}: {res.summary_line()}")
            except Exception as e:  # girdi okunamazsa sonuç başarısızdır (G6)
                rc = 1
                print(f"PR #{n}: değerlendirilemedi: {e}", file=sys.stderr)
                if not a.dry_run:
                    try:
                        sha = gh.get(f"repos/{a.repo}/pulls/{n}")["head"]["sha"]
                        set_status(gh, a.repo, sha, policy.identity["status_contexts"]["gate_policy"], False, f"değerlendirilemedi: {e}")
                    except Exception:
                        pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
