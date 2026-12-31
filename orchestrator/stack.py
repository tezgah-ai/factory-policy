"""Merge stack: sıradaki iş, öndekinin merge'ini beklemeden onun commit'leriyle birlikte sınanır (factory-knowledge, birlikte-sinama.md).

Merge kanıtının kuralı aynıdır: iş yalnızca merge olacağı main ile sınandıysa merge olur. Öndeki merge olunca `behind` bunu doğrular.
Stack'teki branch'te hiçbir agent kod yazmaz; bu yüzden stack'ten çıkmak branch'i önceki commit'ine döndürmekten ibarettir.
`merge_stack: 0` kapatır.
"""
from __future__ import annotations

from .gitops import GitError

FRONT = (("build", "ci"), ("verify", ""), ("verify", "holdout"), ("verify", "gate"))   # öndeki iş bu adımlardayken üstüne iş konur
MERGED = ("merged_test", "deployed_test")
REFRESH_TRIES = 5


def heads(o, wi) -> dict[str, str]:
    return {r: o.pr_field(wi, r, "work_head") for r in o.pr_set(wi)}


def front(o, wi):
    """wi'nin üstüne konabileceği iş; yoksa None. Yalnızca sıranın ikincisi, incelemeden geçmiş ve güncel bir birincinin üstüne konur."""
    if not o.policy.limits["orchestrator"].get("merge_stack", 0) or wi.data.get("stack") or not wi.data.get("reviewed") or o.kill_switch():
        return None
    jobs = o.siblings(wi)
    if any(w.data.get("stack") for w in jobs):
        return None
    mine = o.turn_of(wi)
    ahead = sorted((w for w in jobs if o.near(w) >= 0 and o.turn_of(w) > mine), key=o.turn_of, reverse=True)
    if not ahead or any((w.state, w.step) == ("verify", "gate") for w in ahead[1:]):   # arada hazır bir iş var: sıra onun
        return None
    a = ahead[0]
    if (a.state, a.step) not in FRONT or not a.data.get("reviewed") or a.data.get("merging_main") or any(o.pr_field(a, r, "merge_sha") for r in o.pr_set(a)):
        return None
    if wi.data.get("stack_skip") == heads(o, a) or o.behind(a):
        return None
    return a


def take(o, wi) -> bool:
    """Öndeki işin commit'lerini wi'nin branch'lerine alır. `exclusive` içinde çağrılır. True: iş başka adıma geçti."""
    if (a := front(o, wi)) is None:
        return False
    on, was, late = heads(o, a), heads(o, wi), o.behind(wi)
    s = wi.data["stack"] = {"on": a.id, "issue": a.issue, "was": was, "heads_on": on, "spec": a.data.get("spec_head")}
    o.store.save(wi)   # push'tan önce: yarıda kalırsa branch'ler `was`'a döner
    left: list[str] = []
    for full in was:
        ref = on.get(full) or ("origin/main" if full in late else None)
        if ref is None or o.repo(full).contains(was[full], ref):
            continue
        got = o.take_main(wi, full, ref, f"#{a.issue} ile birlikte sına")
        if left := got["conflicts"] or ([] if got["sha"] else ["(yazılamayan yol)"]):
            break
    s["heads"] = heads(o, wi)
    wi.data["stack_refs"] = {"head": wi.data["work_head"], "refs": {r.split("/")[1]: h for r, h in on.items() if r not in was}}   # PR set dışında öndekinin değiştirdiği repo
    o.store.audit(wi.id, "orchestrator", "stack.taken", {"on": a.id, "issue": a.issue, "heads_on": on, "was": was, "heads": s["heads"]})
    if left:
        wi.data["stack_skip"] = on
        drop(o, wi, "conflict: " + ", ".join(left[:8]))
        return True
    o.clear_wait(wi)
    o.comment(wi.repo, wi.issue, f"🧱 Bu iş #{a.issue} ile birlikte sınanıyor; o merge olunca yeniden sınanmadan sırası gelir.")
    o.store.transition(wi, "verify", "stack", f"#{a.issue} ile birlikte sınanıyor")
    return True


def step(o, wi) -> None:
    """Stack'teki işin her turu: spec'i öndekine göre gözden geçirilir, sonuçları toplanır, öndekinin merge'i beklenir."""
    s, a = wi.data["stack"], o.store.get(wi.data["stack"]["on"])
    with o.exclusive():
        if s.get("heads") != heads(o, wi):
            return drop(o, wi, "stack yarıda kaldı")
        if a is not None and (a.state in MERGED or all(o.pr_field(a, r, "merge_sha") for r in o.pr_set(a))):
            return land(o, wi, a)
        if a is None or o.near(a) < 0:
            return drop(o, wi, f"#{s['issue']} sıradan çıktı ({a.state if a else 'yok'})")
    if wi.step != "stack":
        return o.store.transition(wi, "verify", "stack", f"#{s['issue']} bekleniyor")
    if o.notes_due(wi):
        return
    if "ci" not in s:
        res = o.results(wi, "verify")
        if res is None:
            return
        s["ci"] = "success" if all(run["conclusion"] == "success" for run, _ in res.values()) else "failure"
        o.clear_wait(wi)
        if s["ci"] == "success":   # kırmızı şimdi kimseye gitmez: öndeki merge olursa gerçektir, düşerse anlamsızdır
            o.dispatch_holdout(wi, wi.data["work_head"])
            if wi.data.get("holdout", {}).get("run_sha") == wi.data["work_head"]:
                wi.data["holdout"]["stacked"] = wi.data["work_head"]
    o.store.save(wi)


def land(o, wi, a) -> None:
    """Öndeki merge oldu: sınanan içerik bugünkü main ile işin toplamıysa sonuç geçerlidir, değilse main alınır."""
    s = wi.data["stack"]
    late = o.behind(wi)
    if not late and not fresh_prs(o, wi, s):
        return o.store.save(wi)
    if a.data.get("spec_head") != s.get("spec"):   # öndekinin spec'i gözden geçirmeden sonra değişti
        wi.data["notes_seen"] = [n for n in wi.data.get("notes_seen", []) if n != str(a.issue)]
    o.store.audit(wi.id, "orchestrator", "stack.landed", {"on": a.id, "issue": a.issue, "heads": s["heads"], "merged": {r: o.pr_field(a, r, "merge_sha") for r in o.pr_set(a)},
                                                          "fresh": not late, "behind": {r: f[:20] for r, f in late.items()}})
    wi.data.pop("stack")
    o.clear_wait(wi)
    if late:
        return o.store.transition(wi, "verify", "", f"#{a.issue} merge oldu, main ayrıca ilerledi")
    o.store.transition(wi, "build", "ci", f"#{a.issue} merge oldu, birlikte koşunun sonucu geçerli")


def fresh_prs(o, wi, s: dict) -> bool:
    """GitHub, base ilerleyince açık PR'ın farkını kendiliğinden yenilemez: öndekinin commit'leri PR'da görünmeye devam eder ve gate-policy onları bu işe
    sayar. Base aynı değerle yazılınca fark yenilenir, `ci` yinelenmez (factory-drill-fixture#298). True: PR'lar güncel ya da beklemekten vazgeçildi."""
    old = []
    for full, on in s["heads_on"].items():
        if full not in s["heads"]:
            continue
        pr = o.gh.get(f"repos/{full}/pulls/{o.pr_field(wi, full, 'work_pr')}")
        base = (pr.get("base") or {}).get("sha")
        if base and not o.repo(full).contains(base, on):
            old.append(full)
            o.gh.patch(f"repos/{full}/pulls/{o.pr_field(wi, full, 'work_pr')}", {"base": pr["base"]["ref"]})
    s["tries"] = s.get("tries", 0) + 1
    return not old or s["tries"] > REFRESH_TRIES


def drop(o, wi, why: str, move: bool = True) -> None:
    """Stack'ten çıkar: branch'ler önceki commit'lerine döner. İşin incelemesi o commit'ler için geçerliydi, öyle de kalır."""
    s = wi.data["stack"]
    for full, sha in s["was"].items():
        role = "coder" if full in o.code_repos(wi) else "test-writer"
        try:
            o.repo(full).move_back(f"wi/{wi.id}/work", sha, (s.get("heads") or {}).get(full), token=o.role_token(role, full))
        except GitError as e:   # branch'e dışarıdan commit gelmiş: üzerine yazılmaz
            return o.park(wi, f"iş #{s['issue']} ile birlikte sınanırken {full} branch'i değişti ve önceki commit'ine ({sha[:7]}) döndürülemedi: {str(e)[:300]}\n\n"
                              "Branch'i o commit'e döndürüp `resume` verin.")
        o.set_pr_field(wi, full, "work_head", sha)
    o.store.audit(wi.id, "orchestrator", "stack.dropped", {"on": s["on"], "issue": s["issue"], "why": why[:300], "heads": s["was"]})
    for k in ("stack", "stack_refs"):
        wi.data.pop(k, None)
    o.clear_wait(wi)
    if move:
        o.store.transition(wi, "verify", "", f"stack'ten çıktı: {why}"[:300])
    else:
        o.store.save(wi)
