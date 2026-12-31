"""Yan yana süren işlerin birbirinden haberi: intent agent'ın düştüğü notlar kayıt olur ve unutulmaz.

Agent spec PR'ında "#97 önce biterse metinler Türkçe olmalı" gibi bir not yazar. İki işten biri bitince ötekinin spec'i merge'den önce
bu nota göre bir kez gözden geçirilir. Değişiklik gerekmezse iş insana sormadan sürer; gerekirse insan yalnızca farkı onaylar.
Not iki yöne de geçerlidir: hangi iş önce biterse sonraki iş uyar (conduit-hub#97 ile #163 birbirini görmüş, yine de kimse uymamıştı).
"""
from __future__ import annotations

import re

UNSEEN = "iki spec aynı anda, birbirini görmeden yazıldı; etkileşim olup olmadığına şimdi bak"
HEADING, COVERED = "Süren işlerle etkileşim", "Kapsanan bulgular"
SPEC_CHARS = 14_000


def section(text: str, title: str) -> str:
    m = re.search(rf"^## {re.escape(title)}\s*$(.*?)(?=^## |\Z)", text or "", re.M | re.S)
    return m[1].strip() if m else ""


def parse(pr_body: str, active: set[str]) -> dict[str, str]:
    """`- #97: önce biterse ...` satırları -> {issue: not}. Yalnızca o sırada süren işler sayılır."""
    out: dict[str, str] = {}
    for line in re.split(r"\n(?=- )", section(pr_body, HEADING)):
        m = re.match(r"- \W{0,3}#(\d+)\b\W*(.*)", line.strip(), re.S)
        if m and m[1] in active:
            out[m[1]] = " ".join(m[2].split())[:800]
    return out


def unseen(wi, w) -> bool:
    """Yan yana sürmüş, ama iki agent'ın da ötekinin spec'ini okumadığı iki iş (aynı anda açılan istekler)."""
    def beside(a, b) -> bool:
        return str(b.issue) in a.data["active"] if "active" in a.data else b.created < a.updated and b.updated > a.created
    def read(a, b) -> bool:
        return str(b.issue) in a.data.get("specs_read", [])
    return (beside(wi, w) or beside(w, wi)) and not read(wi, w) and not read(w, wi)


def related(o, wi) -> list[tuple[object, str]]:
    """Bu işle arasında not olan ve bu işin henüz değerlendirmediği öteki işler."""
    seen, mine, out = set(wi.data.get("notes_seen", [])), wi.data.get("interactions", {}), []
    for w in o.store.all():
        if w.repo != wi.repo or w.id == wi.id or str(w.issue) in seen or w.state == "cancelled":
            continue
        notes = [n for n in ((wi.data.get("depends_on") or {}).get(str(w.issue), {}).get("reason"), mine.get(str(w.issue)), w.data.get("interactions", {}).get(str(wi.issue))) if n]
        if notes or unseen(wi, w):
            out.append((w, " / ".join(dict.fromkeys(notes)) or UNSEEN))
    return out


def due(o, wi) -> list[tuple[object, str]]:
    return [(w, n) for w, n in related(o, wi) if w.state == "deployed_test" and w.step == "done" or w.id == (wi.data.get("stack") or {}).get("on")]


def told(wi, rows: list) -> str:
    """"#1, #2 bitti"; işin üstüne konduğu iş henüz merge olmadı (stack)."""
    on = (wi.data.get("stack") or {}).get("on")
    done, soon = [f"#{w.issue}" for w, _ in rows if w.id != on], [f"#{w.issue}" for w, _ in rows if w.id == on]
    return "; ".join(([", ".join(done) + " bitti"] if done else []) + ([soon[0] + " merge olmak üzere"] if soon else []))


def closing(o, wi) -> bool:
    """Notu olan iş merge olmuş ama arşivlenmemiş: spec'i birkaç dakika içinde `openspec/specs/`'e girer, bu iş onu bekler."""
    return any(w.state in ("merged_test", "deployed_test") and w.step != "done" for w, _ in related(o, wi))


def task(rows: list[tuple[object, str]], on: str | None = None) -> str:
    if not rows:
        return ""
    return ("\n## Etkileşimi olan iş bitti\n\nBu işin spec'i yazılırken aşağıdaki işler sürüyordu; artık bittiler ve spec'leri `repo/openspec/specs/`'tedir. Notları bugünkü spec ve kodla "
            "karşılaştır. Bu change'in ürüne bugün uyması için gerekiyorsa senaryoları ve görevleri değiştir ya da ekle (metin dili, yeni ekranın ortak kurala uyması, yeni kuralın bu özelliği de kapsaması gibi). "
            "İşin istediği davranışın kendisini değiştirme. Zaten uyuyorsa hiçbir dosyayı değiştirme, `done` gönder ve `summary`'ye neden uyduğunu bir iki cümleyle yaz; insan onu okur.\n\n"
            + "\n".join(f"- #{w.issue} `{w.data.get('change_id')}` ({w.data.get('title', '')}): {n}"
                        + (f" Bu iş merge olmak üzeredir: onaylı change'i `repo/openspec/changes/{w.data.get('change_id')}/`'dedir, `specs/`'e daha girmedi." if w.id == on else "") for w, n in rows) + "\n")


def specs(o, wi, repo) -> dict[str, str]:
    """Süren işlerin spec'leri, agent okusun diye: input/jobs/<issue>.md. Main'e girmemiş spec yalnızca burada görünür."""
    out = {}
    for w in o.siblings(wi):
        change, ref = w.data.get("change_id"), f"origin/wi/{w.id}/spec"
        if not change:   # spec'i henüz yazılmadı: agent en azından isteği bilir
            if w.data.get("ask"):
                out[f"jobs/{w.issue}.md"] = f"# #{w.issue} {w.data.get('title', '')}\n\nSpec'i henüz yazılmadı. İstek:\n\n{w.data['ask'][:2000]}\n"
            continue
        root = f"openspec/changes/{change}/"
        if not repo.has_branch(f"wi/{w.id}/spec"):
            ref = "origin/main"
        files = sorted(f for f in repo.files(ref) if f.startswith(root) and (f.endswith("/spec.md") or f.endswith("/proposal.md")))
        text = "\n\n".join(f"<!-- {f} -->\n" + repo.git("show", f"{ref}:{f}") for f in files)
        if text:
            out[f"jobs/{w.issue}.md"] = f"# #{w.issue} {w.data.get('title', '')} ({w.state})\n\n" + text[:SPEC_CHARS] + ("\n\n… (kısaltıldı)" if len(text) > SPEC_CHARS else "") + "\n"
    return out
