"""Biten bir işi geri alma: plan, conflict denemesi ve insan PR'ları.

  python -m orchestrator revert WI|#issue|repo#PR|SHA [--open --reason "..."]

Plan hiçbir şey yazmaz. İşin merge'leri audit log'dan bulunur ve ters sırayla, repo başına tek branch'te geri alınır: önce hub (testler ve
spec), sonra servisler; böylece kaldırılan özelliğin testi hiçbir anda main'de kalmaz. `--open` yalnızca bütün repolar temiz dönüyorsa
PR'ları operator hesabıyla açar (revert insan PR'ıdır: F0, Geri alma yolları). Merge'i insan yapar.
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from . import chain
from .gitops import GitError, Repo
from .store import WorkItem

MIGRATIONS = "/versions/"


def branch(wi: WorkItem) -> str:
    return f"revert/{wi.id}"


def merges(rows: list[dict], wi: WorkItem) -> dict[str, list[dict]]:
    """repo -> geri alınacak merge'ler; repolar da merge'ler de sondan başa."""
    kind, out = chain.kinds(rows, wi), {}
    for r in reversed(rows):
        if r["event"] == "pr.merged" and r["detail"].get("sha"):
            repo = r["detail"].get("repo") or wi.repo
            out.setdefault(repo, []).append({"pr": r["detail"]["pr"], "sha": r["detail"]["sha"], "kind": kind[r["seq"]], "seq": r["seq"]})
    return out


def rehearse(repo: Repo, todo: list[dict], message: str = "", author: tuple[str, str] = ("factory revert", "revert@localhost")) -> dict:
    """main'in üstünde geri almayı dener. Clone'un kendi worktree'sine dokunmaz; sonuç commit'i yalnızca nesne olarak kalır."""
    base = Path(tempfile.mkdtemp(prefix="factory-revert-"))
    wt, who = base / "wt", ("-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}")
    out = {"files": [], "conflicts": [], "later": [], "migrations": [], "sha": None, "empty": False}
    try:
        repo.git("worktree", "add", "-q", "--detach", str(wt), "origin/main")
        start = repo.git("rev-parse", "HEAD", cwd=wt).strip()
        touched: set[str] = set()
        for m in todo:
            parents = repo.git("rev-list", "--parents", "-n", "1", m["sha"]).split()[1:]
            files = [f for f in repo.git("diff", "--name-only", "-z", f"{m['sha']}^1", m["sha"]).split("\0") if f]
            touched |= set(files)
            added = {f for f in repo.git("diff", "--name-only", "--diff-filter=A", "-z", f"{m['sha']}^1", m["sha"]).split("\0") if f}
            out["migrations"] += sorted(f for f in added if MIGRATIONS in f and f.endswith(".py"))
            repo.git(*who, "revert", "--no-commit", *(["-m", "1"] if len(parents) > 1 else []), m["sha"], cwd=wt, check=False)
            if bad := [f for f in repo.git("diff", "--name-only", "--diff-filter=U", "-z", cwd=wt).split("\0") if f]:
                out["conflicts"] = bad
                break
        out["files"] = sorted(touched)
        first = min(todo, key=lambda m: m["seq"])["sha"]
        own = {m["sha"] for m in todo}
        out["later"] = [ln for ln in repo.git("log", "--first-parent", "--format=%H %s", f"{first}..origin/main", "--", *sorted(touched)).splitlines() if ln.split()[0] not in own]
        for mig in out["migrations"]:   # üstüne migration eklendiyse zincir ortadan kopar; git bunu conflict saymaz
            folder = mig.rsplit("/", 1)[0]
            newer = [f for f in repo.git("diff", "--name-only", "--diff-filter=A", "-z", first, "origin/main", "--", folder).split("\0") if f and f not in out["migrations"]]
            if newer and mig not in out["conflicts"]:
                out["conflicts"].append(f"{mig} (üstüne eklenen migration: {', '.join(x.rsplit('/', 1)[-1] for x in newer[:3])})")
        if not out["conflicts"]:
            repo.git(*who, "commit", "-q", "--allow-empty", "-m", message or "revert denemesi", cwd=wt)
            sha = repo.git("rev-parse", "HEAD", cwd=wt).strip()
            out["empty"] = not repo.git("diff", "--name-only", start, sha).strip()
            out["sha"] = sha
        return out
    finally:
        repo.git("worktree", "remove", "--force", str(wt), check=False)
        shutil.rmtree(base, ignore_errors=True)


def plan(o, wi: WorkItem, reason: str = "") -> dict:
    out = {"work_item": wi.id, "issue": f"{wi.repo}#{wi.issue}", "change": wi.data.get("change_id"), "state": f"{wi.state}/{wi.step}", "repos": []}
    for full, todo in merges(o.store.audit_rows(wi.id, 1_000_000), wi).items():
        repo = o.repo(full)
        repo.sync()
        msg = f"revert: {wi.data.get('change_id') or wi.id}\n\n" + "".join(f"Geri alınan merge: {m['sha']} (#{m['pr']}, {m['kind']})\n" for m in todo) + (f"\nNeden: {reason}\n" if reason else "") \
            + f"\nReverts-Work-Item: {wi.id}\n"
        op = o.policy.identity["bootstrap_operators"][0]["login"]
        out["repos"].append({"repo": full, "merges": todo} | rehearse(repo, todo, msg, (op, o.policy.identity["bootstrap_commit_email"])))
    out["clean"] = bool(out["repos"]) and all(r["sha"] for r in out["repos"])
    return out


def markdown(p: dict) -> str:
    lines = [f"# Geri alma planı: {p['issue']}" + (f" — {p['change']}" if p["change"] else ""), "", f"- Work item: `{p['work_item']}`; state: `{p['state']}`",
             "- Sonuç: " + ("✅ temiz geri alınabilir" if p["clean"] else "⚠️ bu iş hiç merge olmamış" if not p["repos"] else "⚠️ üstüne iş binmiş; davranışı yeni bir intent'le düzeltin"), ""]
    for i, r in enumerate(p["repos"], 1):
        lines += [f"## {i}. {r['repo']}", "", "- Geri alınacak: " + ", ".join(f"#{m['pr']} ({m['kind']}, `{m['sha'][:7]}`)" for m in r["merges"]), f"- Dosya: {len(r['files'])}"]
        if r["later"]:
            lines.append(f"- Aynı dosyalara sonradan giren merge: {len(r['later'])}" + "".join(f"\n  - `{x[:7]}` {x[41:120]}" for x in r["later"][:8]))
        if r["migrations"]:
            lines.append("- ⚠️ Migration geri alınıyor: " + ", ".join(f"`{m}`" for m in r["migrations"]) + ". Veritabanı her deploy'da baştan kurulmuyorsa önce verisini düşünün.")
        lines.append("- Conflict: " + ("yok" if not r["conflicts"] else ", ".join(f"`{c}`" for c in r["conflicts"])) + ("; değişiklik main'de zaten yok" if r["empty"] else ""))
        lines.append("")
    if p["clean"]:
        lines += ["PR'ları açmak için aynı komuta `--open --reason \"...\"` ekleyin; yukarıdaki sırayla merge edin."]
    return "\n".join(lines) + "\n"


def open_prs(o, wi: WorkItem, p: dict, reason: str, gh) -> list[dict]:
    """Branch'leri push eder ve PR'ları `gh` kimliğiyle (operator) açar. Yarıda kalan çağrı yeniden koşulabilir: açık PR ikinci kez açılmaz."""
    if not p["clean"]:
        raise GitError("plan temiz değil; PR açılmadı")
    out, todo = [], [r for r in p["repos"] if not r["empty"]]
    for i, r in enumerate(todo, 1):
        full, repo = r["repo"], o.repo(r["repo"])
        owner = full.split("/")[0]
        have = list(gh.paginate(f"repos/{full}/pulls", params={"state": "open", "head": f"{owner}:{branch(wi)}"}))
        if have:
            out.append({"repo": full, "pr": have[0]["number"], "url": have[0]["html_url"]})
            continue
        repo.git("push", "-q", "--force", "origin", f"{r['sha']}:refs/heads/{branch(wi)}", auth=True, token=gh.token)
        body = (f"{wi.repo}#{wi.issue} işini geri alır.\n\n**Neden:** {reason}\n\n**Merge sırası:** {i}/{len(todo)} — " + " → ".join(f"`{x['repo'].split('/')[1]}`" for x in todo)
                + "\n\nGeri alınan merge'ler: " + ", ".join(f"#{m['pr']} ({m['kind']})" for m in r["merges"])
                + "\n\nBu bir insan PR'ıdır; `ci` ve `gate-policy` geçince sırayla merge edin. Geri alma yolu: bu PR'ın revert'i.\n")
        pr = gh.post(f"repos/{full}/pulls", {"title": f"revert: {wi.data.get('change_id') or wi.id}", "head": branch(wi), "base": "main", "body": body})
        out.append({"repo": full, "pr": pr["number"], "url": pr["html_url"]})
    return out


def who(user: dict | None) -> str:
    return f"{'bot' if (user or {}).get('type') == 'Bot' else 'human'}:{(user or {}).get('login') or 'bilinmiyor'}"


def watch(o) -> None:
    """Açılan revert PR'larının sonucunu audit log'a yazar; hepsi kapanınca intent issue'suna bir kez haber verir."""
    q = "SELECT DISTINCT work_item FROM audit WHERE event = 'revert.opened' AND work_item NOT IN (SELECT work_item FROM audit a WHERE event = 'revert.closed' AND a.seq > audit.seq)"
    for (wid,) in o.store.db.execute(q).fetchall():
        wi, rows = o.store.get(wid), o.store.audit_rows(wid, 1_000_000)
        opened = next(r for r in reversed(rows) if r["event"] == "revert.opened")
        done = {(r["detail"]["repo"], r["detail"]["pr"]): r["detail"]["merged"] for r in rows if r["event"] == "revert.pr" and r["seq"] > opened["seq"]}
        for p in opened["detail"]["prs"]:
            key = (p["repo"], p["pr"])
            if key in done:
                continue
            pr = o.gh.get(f"repos/{p['repo']}/pulls/{p['pr']}")
            if pr["state"] != "closed":
                continue
            done[key] = bool(pr.get("merged"))
            o.store.audit(wid, who(pr.get("merged_by")) if done[key] else "github", "revert.pr", {"repo": p["repo"], "pr": p["pr"], "merged": done[key], "sha": pr.get("merge_commit_sha") if done[key] else None})
        if len(done) == len(opened["detail"]["prs"]):
            ok = all(done.values())
            o.store.audit(wid, "orchestrator", "revert.closed", {"ok": ok})
            o.comment(wi.repo, wi.issue, "↩️ Bu iş geri alındı: " + ", ".join(f"{r.split('/')[1]}#{n}" for r, n in done) if ok else
                      "⚠️ Geri alma yarım kaldı: " + ", ".join(f"{r.split('/')[1]}#{n} {'merge oldu' if m else 'merge edilmeden kapandı'}" for (r, n), m in done.items()))
