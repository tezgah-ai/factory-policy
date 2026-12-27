"""Reviewer bulgularından iş: insan takip issue'suna `/fix 1 3` yazar, orchestrator seçilen satırlardan bir intent açar.

Fabrika kendiliğinden iş başlatmaz; satırı insan seçer. İş bitince satırlar işaretlenir, hepsi bitince takip issue'su kapanır.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

LABEL = "reviewer-findings"
ROW = re.compile(r"^- \[([ xX])\] (.*)$", re.M)
FIX = re.compile(r"^/fix\b[ \t]*([\d ,]*)(.*)", re.S)
NOISE = "/ green_on_main "   # "test kod yazılmadan da yeşildi" notu; düzeltilecek bir şey değildir


def rows(body: str) -> list[tuple[bool, str]]:
    return [(m[1] != " ", m[2].strip()) for m in ROW.finditer(body or "")]


def open_rows(issue: dict) -> dict[int, str]:
    return {n: text for n, (done, text) in enumerate(rows(issue.get("body")), 1) if not done and NOISE not in text}


def listing(o, full: str) -> str:
    """Intent agent'ın okuduğu açık bulgular: kullanıcının şikâyeti bilinen bir bulgu olabilir."""
    out = []
    for i in o.gh.paginate(f"repos/{full}/issues", params={"labels": LABEL, "state": "open"}):
        out += [f"- `#{i['number']}/{n}` {text}" for n, text in open_rows(i).items()]
    return "\n".join(out)


def refs(text: str) -> dict[str, list[int]]:
    """`#65/1` biçimindeki atıflar -> {issue: [satır]}"""
    out: dict[str, list[int]] = {}
    for issue, n in re.findall(r"#(\d+)/(\d+)\b", text or ""):
        if int(n) not in out.setdefault(issue, []):
            out[issue].append(int(n))
    return out


def pick(o) -> None:
    """Yeni `/fix` yorumlarını işler. Yorum bir kez işlenir: işlenenler audit log'dadır."""
    since = (datetime.now(timezone.utc) - timedelta(hours=o.policy.limits["orchestrator"]["fix_window_hours"])).strftime("%Y-%m-%dT%H:00:00Z")
    for project, full in o.hubs():
        for c in o.gh.paginate(f"repos/{full}/issues/comments", params={"since": since, "sort": "created", "direction": "asc"}):
            m = FIX.match((c["body"] or "").strip())
            if not m or not o.policy.human_roles(user_id=c["user"]["id"]) or o.store.db.execute(
                    "SELECT 1 FROM audit WHERE event = 'findings.picked' AND json_extract(detail, '$.comment') = ? LIMIT 1", (c["id"],)).fetchone():
                continue
            n = int(c["issue_url"].rsplit("/", 1)[1])
            issue = o.gh.get(f"repos/{full}/issues/{n}")
            if LABEL not in {lb["name"] for lb in issue["labels"]}:
                continue
            left = open_rows(issue)
            want = [int(x) for x in re.findall(r"\d+", m[1])] or list(left)
            chosen = [x for x in dict.fromkeys(want) if x in left]
            detail = {"repo": full, "comment": c["id"], "findings": n, "rows": chosen, "by": c["user"]["login"]}
            if not chosen:
                o.store.audit(None, "orchestrator", "findings.picked", detail)
                o.comment(full, n, "Seçilen satırlarda açık bir bulgu yok; iş açılmadı.")
                continue
            title = f"Düzeltme: {issue['title'].partition(': ')[2] or issue['title']} ({len(chosen)} bulgu)"
            body = (f"#{n} issue'sundan seçilen reviewer bulguları düzeltilsin. Yalnızca bu satırlar; başka davranış değişmesin.\n\n"
                    + "\n".join(f"- `#{n}/{x}` {left[x]}" for x in chosen) + (f"\n\n{m[2].strip()}" if m[2].strip() else "") + f"\n\nİsteyen: {c['user']['login']}\n")
            new = o.gh.post(f"repos/{full}/issues", {"title": title, "body": body})["number"]
            o.store.audit(None, "orchestrator", "findings.picked", detail | {"issue": new})
            wi = o.store.create(project, full, new, o.policy_sha)
            wi.data["fixes"] = {str(n): chosen}
            o.store.save(wi)
            o.label(full, new, add=["intent"])
            o.comment(full, new, f"🏭 Work item açıldı: `{wi.id}`. Intent agent spec'i hazırlıyor.")
            o.comment(full, n, f"🔧 Seçilen {len(chosen)} bulgu için iş açıldı: #{new}.")


def close(o, wi) -> None:
    """Biten işin giderdiği satırları işaretler. Hata işin kapanmasını tutmaz."""
    for n, done in (wi.data.get("fixes") or {}).items():
        try:
            issue = o.gh.get(f"repos/{wi.repo}/issues/{n}")
            if LABEL not in {lb["name"] for lb in issue["labels"]} or issue["state"] != "open":
                continue
            at = iter(range(1, 10_000))
            body = ROW.sub(lambda m: f"- [x] {m[2].rstrip()} (#{wi.issue})" if next(at) in done and m[1] == " " else m[0], issue["body"] or "")
            change = {"body": body}
            if not open_rows({"body": body}):
                change |= {"state": "closed", "state_reason": "completed"}
            o.gh.patch(f"repos/{wi.repo}/issues/{n}", change)
            o.store.audit(wi.id, "orchestrator", "findings.fixed", {"findings": int(n), "rows": done, "closed": "state" in change})
        except Exception as e:
            o.store.audit(wi.id, "orchestrator", "error", {"where": "findings.close", "error": f"{type(e).__name__}: {e}"[:300]})
