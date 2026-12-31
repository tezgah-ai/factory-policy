"""Karar zinciri: bir işin intent'ten test environment'a kadarki kararları, dayanakları ve eksikleri.

  python -m orchestrator trace <WI | #issue | repo#PR | commit SHA>   zincirin tamamı (Markdown ya da --json)
  python -m orchestrator audit verify                                 hash zinciri ve GitHub'a yazılan halkalar
  python -m orchestrator audit check                                  biten bütün işlerin zinciri tam mı

Kaynak yalnızca audit log'dur. Her merge satırı (`pr.merged`) dayandığı satırların `seq` numaralarını taşır (`basis`); `check` aynı
dayanakları satırlardan yeniden bulur, yani merge eden kodun yazdığına güvenmez. Eksik hiçbir işi durdurmaz: uyarı üretir (`chain_gap`).
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .store import Store, WorkItem

ACTIONS = "github-actions[bot]"
WRITERS, REVIEWERS = ("intent-agent", "test-writer", "coder"), ("verifier", "code-reviewer")
NAMES = {"approval": "nokta 1 onayı", "red": "valid red", "ci": "yeşil ci", "acceptance": "yeşil acceptance", "gate": "gate-policy", "spec": "merge olmuş spec",
         "work": "merge olmuş kod", "deploy": "test deploy'u", "verifier": "verifier onayı", "code-reviewer": "code reviewer onayı", "stack": "öndeki işin merge'ü (`stack.landed`)"}


# --- kanıt özetleri ----------------------------------------------------------------------------
def transcripts(ws: Path) -> list[Path]:
    """Session'ın konuşma dökümü; workspace'in yanındaki `.state` klasöründedir."""
    state = ws.with_name(ws.name + ".state")
    return sorted(state.rglob("*.jsonl")) if state.is_dir() else []


def evidence(ws: Path | None) -> dict[str, str]:
    """Agent'a verilenin (prompt ve girdiler), agent'ın verdiğinin ve dökümün SHA-256 özeti: sonradan değişen kanıt fark edilir."""
    if ws is None or not ws.is_dir():
        return {}

    def digest(files: list[Path], root: Path) -> str:
        h = hashlib.sha256()
        for f in files:
            h.update(f"{f.relative_to(root).as_posix()}\0{hashlib.sha256(f.read_bytes()).hexdigest()}\n".encode())
        return h.hexdigest()
    sets = {"input": [f for f in sorted((ws / "input").rglob("*")) if f.is_file()], "output": [f for f in sorted((ws / "outbox").rglob("*")) if f.is_file()],
            "transcript": transcripts(ws)}
    return {k: digest(v, ws.parent) for k, v in sets.items() if v}


# --- dayanaklar ----------------------------------------------------------------------------------
def basis(rows: list[dict], kind: str, repo: str, head: str, hub: str) -> dict[str, int]:
    """Bir merge'ün dayandığı audit satırları (ad -> seq). Aynı adın son satırı geçerlidir: sonradan gelen red eski onayı düşürür."""
    out: dict[str, int] = {}

    def put(name: str, r: dict, good) -> None:
        out.pop(name, None)
        if good:
            out[name] = r["seq"]

    def at(heads: dict | None) -> bool:
        return not head or (heads or {}).get(repo) == head
    for r in rows:
        e, d = r["event"], r["detail"]
        if e == "point1.approved":   # spec PR'ında yalnızca merge edilen commit'in onayı sayılır; sonraki merge'ler son onaya dayanır
            if kind != "spec" or not head or d.get("sha") == head:
                put("approval", r, r["actor"].startswith(("human:", "delegate:")))
        elif e == "pr.merged":
            out[d.get("kind") or "work"] = r["seq"]
        elif e in ("tests_red.classified", "tests_red.accepted"):
            if e == "tests_red.accepted" or d.get("value") == "valid_red":   # iş başına en az bir kırmızı kanıt aranır
                out["red"] = r["seq"]
        elif e == "ci.result" and (d.get("repo") or hub) == repo and (not head or d.get("sha") == head):
            put("ci", r, d.get("conclusion") == "success")
        elif e == "acceptance.result" and at(d.get("heads")):
            put("acceptance", r, d.get("conclusion") == "success")
        elif e == "verdict" and r["actor"] in REVIEWERS:
            put(r["actor"], r, d.get("pass") and (not d.get("heads") or at(d["heads"]) or kind != "work"))
        elif e == "verdict.carried" and at(d.get("heads")):
            out |= {role: r["seq"] for role in REVIEWERS}
        elif e == "stack.landed" and at(d.get("heads")):
            put("stack", r, d.get("fresh"))
        elif e == "transition" and d.get("to") == "deployed_test/archive":
            out["deploy"] = r["seq"]
    need = {"spec": ("approval",), "work": ("approval", "spec", "red", "ci", "acceptance", "stack", *REVIEWERS), "archive": ("work", "deploy")}.get(kind, ())
    return {k: v for k, v in out.items() if k in need}


def kinds(rows: list[dict], wi: WorkItem) -> dict[int, str]:
    """`pr.merged` satırlarının türü; eski satırlarda türü PR numarasından bulur."""
    spec = {r["detail"].get("pr") for r in rows if r["event"] == "point1.approved"} | {wi.data.get("spec_pr")}
    return {r["seq"]: r["detail"].get("kind") or ("work" if (r["detail"].get("repo") or wi.repo) != wi.repo else "spec" if r["detail"]["pr"] in spec else
                                                  "archive" if r["detail"]["pr"] == wi.data.get("archive_pr") else "work") for r in rows if r["event"] == "pr.merged"}


def check(rows: list[dict], wi: WorkItem, approvers: set[str] | None = None) -> list[str]:
    """Zincirdeki eksikler; tamsa boş. `approvers`: nokta 1'i onaylayabilen hesaplar."""
    gaps, kind = [], kinds(rows, wi)
    writers = {r["detail"].get("session") for r in rows if r["event"] == "session.finished" and r["actor"] in WRITERS} - {None, ""}
    merged = [r for r in rows if r["event"] in ("pr.merged", "reconciled")]
    before = [r | {"detail": r["detail"] | {"kind": kind[r["seq"]]}} if r["seq"] in kind else r for r in rows]
    for r in merged:
        d = r["detail"]
        if r["event"] == "reconciled":   # insan merge etti; dayanağı insanın kendisidir ama görünür kalır
            continue
        repo = d.get("repo") or wi.repo
        k, head, name = kind[r["seq"]], d.get("head") or "", f"{repo.split('/')[1]}#{d['pr']}"
        found = basis([x for x in before if x["seq"] < r["seq"]], k, repo, head, wi.repo)
        multi = any(x["event"] == "acceptance.result" for x in rows)
        need = {"spec": ["approval"], "archive": ["work", "deploy"], "work": ["approval", "spec", "red", *REVIEWERS, *(["acceptance"] if multi else ["ci"]),
                *(["ci"] if multi and repo != wi.repo else [])]}.get(k, [])
        if k == "work" and head and any(x["event"] == "stack.taken" and (x["detail"].get("heads") or {}).get(repo) == head for x in rows if x["seq"] < r["seq"]):
            need.append("stack")   # başka işin commit'leriyle sınanan head, o iş merge olmadan merge olamaz
        if any(x["event"] == "reconciled" for x in merged):
            need = [n for n in need if n != "work"]
        gaps += [f"{name}: {NAMES[n]} kaydı yok" for n in need if n not in found]
        if head:   # bu sürümden sonraki satırlar
            gate = d.get("gate") or {}
            if gate.get("state") != "success" or gate.get("by") != ACTIONS:
                gaps.append(f"{name}: gate-policy sonucu merge edilen commit'te yok ya da GitHub Actions yazmamış ({gate.get('by') or 'yazar yok'})")
    for r in rows:
        d = r["detail"]
        if r["event"] == "point1.approved" and approvers is not None and r["actor"].split(":", 1)[-1] not in approvers:
            gaps.append(f"nokta 1 onayını yetkisi olmayan bir hesap vermiş: {r['actor']}")
        if r["event"] == "verdict" and d.get("session") and d["session"] in writers:
            gaps.append(f"{r['actor']} verdict'i yazan rolün session'ından gelmiş: {d['session']}")
    return list(dict.fromkeys(gaps))


# --- arama ------------------------------------------------------------------------------------------
def find(store: Store, ref: str) -> WorkItem | None:
    """WI ID'si, `#444`, `conduit-hub#444`, `conduit-api#63` (PR) ya da commit SHA'sı -> iş. Birden çok uyan varsa sonuncusu."""
    if wi := store.get(ref):
        return wi
    jobs = list(reversed(store.all()))
    if m := re.fullmatch(r"(?:(?:(?:[\w.-]+/)?([\w.-]+))?#)?(\d{1,6})", ref):
        repo, n = m[1], int(m[2])

        def same(full: str) -> bool:
            return not repo or full.split("/")[1] == repo
        for w in jobs:
            if w.issue == n and same(w.repo):
                return w
        for w in jobs:
            prs = {(w.repo, w.data.get(k)) for k in ("spec_pr", "work_pr", "archive_pr")} | {(r, p.get("work_pr")) for r, p in w.data.get("prs", {}).items()}
            if any(p == n and same(r) for r, p in prs):
                return w
    if re.fullmatch(r"[0-9a-f]{7,40}", ref):
        own = "AND event = 'pr.merged' AND (json_extract(detail, '$.sha') LIKE ? OR json_extract(detail, '$.head') LIKE ?)", (f"{ref}%", f"{ref}%")
        # Merge commit'i sonraki işlerin session'larında başlangıç commit'i olarak da geçer: önce commit'i merge eden iş aranır (conduit-hub#459)
        for where, args in (own, ("AND event != 'session.started' AND detail LIKE ?", (f'%"{ref}%',)), ("AND detail LIKE ?", (f'%"{ref}%',))):
            if row := store.db.execute(f"SELECT work_item FROM audit WHERE work_item IS NOT NULL {where} ORDER BY seq DESC LIMIT 1", args).fetchone():
                return store.get(row[0])
    return None


# --- görünüm ----------------------------------------------------------------------------------------
def _url(repo: str, kind: str, n) -> str:
    return f"https://github.com/{repo}/{kind}/{n}"


def step(r: dict, wi: WorkItem, kind: dict[int, str]) -> tuple[str, str] | None:
    """Karar satırı: (ne oldu, bağlantı). None: ayrıntı satırı, zincirde gösterilmez."""
    e, d, repo = r["event"], r["detail"], (r["detail"].get("repo") or wi.repo)
    short = repo.split("/")[-1]
    if e == "work_item.created":
        return f"İş açıldı (factory-policy `{str(d.get('policy_sha'))[:7]}`)", _url(wi.repo, "issues", wi.issue)
    if e == "intent.received":
        return f"Intent: {d.get('title')}", d.get("url", "")
    if e == "point1.approved":
        return f"Nokta 1 onayı, spec `{str(d.get('sha'))[:7]}`" + (f"; onayı veren araç: {d['via']}" if d.get("via") else "") + (f"; {d['for']} adına" if d.get("for") else ""), d.get("url") or _url(wi.repo, "pull", d.get("pr"))
    if e == "intervention":
        return f"{'İnsan' if r['actor'].startswith('human:') else 'Araç'} müdahalesi: {d.get('kind')}", _url(wi.repo, "issues", wi.issue)
    if e == "tests_red.classified":
        return f"tests-red ({short}): {d.get('value')}" + (f" — {d['reason']}" if d.get("reason") else ""), _url(repo, "commit", d.get("sha"))
    if e == "tests_red.accepted":
        return f"tests-red ({short}) kabul edildi: {d.get('reason')}", ""
    if e in ("ci.result", "acceptance.result"):
        return f"{e.split('.')[0]} ({short}): {d.get('conclusion')}" + (f"; flaky: {', '.join(map(str, d['flaky']))[:200]}" if d.get("flaky") else ""), _url(repo, "actions/runs", d.get("run"))
    if e == "verdict":
        return f"{r['actor']}: {'geçti' if d.get('pass') else 'reddetti'} — {str(d.get('summary'))[:300]}", _url(wi.repo, "commit", d.get("sha"))
    if e == "verdict.carried":
        return "Önceki inceleme geçerli: main alındı, değişiklik aynı", ""
    if e == "holdout.result":
        return "holdout: testler kurulumda düştü, ürün sınanmadı" if d.get("broken") else f"holdout: {d.get('total', 0) - len(d.get('failed') or [])}/{d.get('total', 0)}", str(d.get("run") or "")
    if e == "pr.merged":
        on = ", ".join(f"{NAMES.get(k, k)} {v}" for k, v in (d.get("basis") or {}).items())
        return f"Merge ({kind.get(r['seq'])}): {short}#{d['pr']}" + (f", commit `{d['head'][:7]}`" if d.get("head") else "") + (f", merge eden {d['by']}" if d.get("by") else "") \
            + (f"; dayanak: {on}" if on else ""), _url(repo, "pull", d["pr"])
    if e == "reconciled":
        return f"PR'ı orchestrator dışında biri merge etti: {short}#{d.get('pr')}", _url(repo, "pull", d.get("pr"))
    if e == "revert.opened":
        return "Geri alma PR'ları açıldı: " + ", ".join(f"{p['repo'].split('/')[-1]}#{p['pr']}" for p in d.get("prs") or []) + f" — {d.get('reason')}", ((d.get("prs") or [{}])[0]).get("url", "")
    if e == "revert.pr":
        return f"Geri alma {'merge oldu' if d.get('merged') else 'merge edilmeden kapandı'}: {short}#{d.get('pr')}", _url(repo, "pull", d.get("pr"))
    if e == "revert.closed":
        return "Geri alma " + ("tamamlandı" if d.get("ok") else "yarım kaldı"), ""
    if e == "signal.raised":
        return f"Uyarı `{d.get('rule')}`: {str(d.get('text'))[:300]}", ""
    if e == "diagnosis.finished":
        return f"Teşhis: {str(d.get('cause') or 'neden bulunamadı')[:300]}", ""
    if e == "diagnosis.rated":
        return f"Teşhis değerlendirildi: {d.get('verdict')}" + (f", {d['note']}" if d.get("note") else ""), ""
    if e == "chain.checked":
        return "Zincir denetimi: " + ("tam" if d.get("ok") else "eksik — " + "; ".join(d.get("gaps") or [])), ""
    if e == "transition" and (str(d.get("to")).startswith(("parked", "cancelled", "deployed_test")) or str(d.get("from")).startswith("parked")):
        return f"State: {d.get('from')} → {d.get('to')}" + (f" ({str(d['reason'])[:200]})" if d.get("reason") else ""), str(wi.data.get("deploy_run") or "") if d.get("to") == "deployed_test/archive" else ""
    if e in ("stack.taken", "stack.landed", "stack.dropped"):
        return {"stack.taken": f"#{d.get('issue')} ile birlikte sınanmaya başladı", "stack.landed": f"#{d.get('issue')} merge oldu; birlikte koşunun sonucu " + ("geçerli" if d.get("fresh") else "geçersiz, main alınıyor"),
                "stack.dropped": f"Stack'ten çıktı: {d.get('why')}"}[e], ""
    if e in ("spec.amend_requested", "tests.changed_after_red", "test_change.requested", "test_change.refused", "finding.disputed", "branch.refreshed", "merge.refused", "gate.foreign"):
        why = d.get("reason") or (d.get("request") or {}).get("reason") or d.get("error") or ""
        return f"{e}" + (f": {str(why)[:200]}" if why else ""), ""
    return None


def trace(store: Store, wi: WorkItem, approvers: set[str] | None = None) -> dict:
    rows = store.audit_rows(wi.id, 1_000_000)
    kind, steps, sess, started = kinds(rows, wi), [], [], {}
    for r in rows:
        d = r["detail"]
        if r["event"] == "session.started":
            started[(r["actor"], d.get("repo"))] = r
        elif r["event"] in ("session.finished", "diagnosis.finished"):
            s = next((started.pop(k) for k in list(started) if k[0] == r["actor"]), None) if r["event"] == "session.finished" else None
            sess.append({"seq": r["seq"], "ts": r["ts"], "role": r["actor"], "session": d.get("session"), "ok": d.get("ok"), "request": d.get("request"), "model": d.get("model") or (s or {"detail": {}})["detail"].get("model"),
                         "commit": d.get("commit"), "cost_usd": d.get("cost_usd"), "seconds": d.get("seconds"), "changed": d.get("changed") or [], "evidence": d.get("evidence") or {}})
        if got := step(r, wi, kind):
            text = " ".join(got[0].split())
            steps.append({"seq": r["seq"], "ts": r["ts"], "actor": r["actor"], "event": r["event"], "text": text, "url": got[1], "policy": r["policy"], "hash": r["hash"]})
    return {"work_item": wi.id, "project": wi.project, "issue": f"{wi.repo}#{wi.issue}", "change": wi.data.get("change_id"), "state": f"{wi.state}/{wi.step}", "cost_usd": round(wi.cost_usd, 2),
            "gaps": check(rows, wi, approvers), "steps": steps, "sessions": sess}


def markdown(t: dict) -> str:
    def cell(x) -> str:
        return str(x if x is not None else "").replace("|", "\\|").replace("\n", " ")
    lines = [f"# Karar zinciri: {t['issue']}" + (f" — {t['change']}" if t["change"] else ""), "",
             f"- Work item: `{t['work_item']}`; state: `{t['state']}`; maliyet: {t['cost_usd']:.2f} USD",
             "- Zincir: " + ("✅ tam" if not t["gaps"] else "⚠️ eksik\n" + "\n".join(f"  - {g}" for g in t["gaps"])),
             "- `Seq` audit log'daki satırdır; dayanaklar bu numaralarla yazılır. `Hash` o satırın hash zincirindeki halkasıdır.", "",
             "## Kararlar", "", "| Seq | Zaman (UTC) | Kim | Karar | Hash |", "| --: | :-- | :-- | :-- | :-- |"]
    for s in t["steps"]:
        text = f"[{cell(s['text'])}]({s['url']})" if s["url"] and "[" not in s["text"] else cell(s["text"]) + (f" ([kanıt]({s['url']}))" if s["url"] else "")
        lines.append(f"| {s['seq']} | {s['ts'][:19].replace('T', ' ')} | {cell(s['actor'])} | {text} | `{(s['hash'] or '')[:10]}` |")
    lines += ["", "## Session'lar", "", "| Seq | Rol | Model | Sonuç | USD | Sn | Değişen dosya | Girdi / çıktı / döküm özeti |", "| --: | :-- | :-- | :-- | --: | --: | --: | :-- |"]
    for s in t["sessions"]:
        ev = s["evidence"]
        lines.append(f"| {s['seq']} | {s['role']} | {s['model'] or '—'} | {'tamam' if s['ok'] else 'hata'}{' / ' + s['request'] if s['request'] else ''} | {s['cost_usd'] or 0:.2f} | {s['seconds'] or 0:.0f} | {len(s['changed'])} | "
                     + (" / ".join(f"`{ev[k][:10]}`" if k in ev else "—" for k in ("input", "output", "transcript"))) + " |")
    return "\n".join(lines) + "\n"
