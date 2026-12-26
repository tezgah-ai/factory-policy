"""İşlerin GitHub Projects'teki görünen kopyası: her intent issue'su bir karttır.

Board hiçbir karar için okunmaz; gerçek state kayıttadır (store). Kart yalnızca state, maliyet ya da süre değişince
yazılır; elle taşınan kart işin sonraki değişikliğine kadar öyle kalır. İptal edilen işin kartı arşivlenir.
Hata hiçbir işi tutmaz; sonraki tick'lerde yeniden denenir.
Board'a operator'ın kimliği yazar (`gh` token'ında `project` scope'u gerekir): rol App'lerinin Projects yetkisi yoktur.

Board numarası `projects.yaml`'daki `board`'dur. Board'da aşağıdaki adlarla alanlar ve sütunlar bulunur.
"""
from __future__ import annotations

import time
from datetime import datetime

from checks.common.github import GitHub

from .store import WorkItem

RETRY_SECONDS = 600
STATUS, COST, MINUTES = "Status", "Maliyet (USD)", "Süre (dk)"
SPEC, WAITING, BUILD, VERIFY, PARKED, DONE = COLUMNS = ("Intent/Spec", "Onayını bekliyor", "Build", "Verify", "Parked", "Test environment'ta")
BY_STATE = {"intent": SPEC, "spec": WAITING, "tests_red": BUILD, "build": BUILD, "verify": VERIFY, "merged_test": VERIFY,
            "deployed_test": DONE, "parked": PARKED}
BY_STEP = {("intent", "waiting_answer"): WAITING, ("spec", "gate"): BUILD}   # soru insanı bekler; onaylı spec beklemez

FIELDS = """query($org: String!, $n: Int!) { organization(login: $org) { projectV2(number: $n) { id fields(first: 50) { nodes {
  ... on ProjectV2FieldCommon { id name } ... on ProjectV2SingleSelectField { options { id name } } } } } } }"""
ADD = "mutation($p: ID!, $c: ID!) { addProjectV2ItemById(input: {projectId: $p, contentId: $c}) { item { id } } }"
SET = "mutation($p: ID!, $i: ID!, $f: ID!, $v: ProjectV2FieldValue!) { updateProjectV2ItemFieldValue(input: {projectId: $p, itemId: $i, fieldId: $f, value: $v}) { clientMutationId } }"
ARCHIVE = "mutation($p: ID!, $i: ID!) { archiveProjectV2Item(input: {projectId: $p, itemId: $i}) { clientMutationId } }"


def minutes(rows: list[dict]) -> int | None:
    """Son nokta 1 onayından ilk test deploy'una geçen dakika; deploy yoksa None."""
    end = next((r["ts"] for r in rows if r["event"] == "transition" and r["detail"].get("to") == "deployed_test/archive"), None)
    start = [r["ts"] for r in rows if r["event"] == "point1.approved" and end and r["ts"] <= end]
    return round((datetime.fromisoformat(end) - datetime.fromisoformat(start[-1])).total_seconds() / 60) if start else None


class Board:
    def __init__(self, o, gh: GitHub | None = None):
        self.o, self._gh = o, gh
        self._meta: dict[int, dict] = {}
        self._next: dict[str, float] = {}
        self._error: dict[str, str] = {}

    @property
    def gh(self) -> GitHub:
        if self._gh is None:
            self._gh = GitHub()   # operator
        return self._gh

    def meta(self, number: int) -> dict:
        """Board'un ve alanlarının ID'leri; eksik alan ya da sütun hatadır."""
        if number not in self._meta:
            p = self.gh.graphql(FIELDS, {"org": self.o.org, "n": number})["organization"]["projectV2"]
            f = {x["name"]: x for x in p["fields"]["nodes"] if x}
            opts = {x["name"]: x["id"] for x in f.get(STATUS, {}).get("options", [])}
            missing = [n for n in (STATUS, COST, MINUTES) if n not in f] + [c for c in COLUMNS if c not in opts]
            if missing:
                raise RuntimeError(f"board {number}: eksik alan ya da sütun: {', '.join(missing)}")
            self._meta[number] = {"id": p["id"], "fields": {n: f[n]["id"] for n in (STATUS, COST, MINUTES)}, "options": opts}
        return self._meta[number]

    def wanted(self, wi: WorkItem) -> dict:
        """Kartta görünmesi gereken değerler."""
        if wi.state == "cancelled":
            return {"archived": True}
        out = {STATUS: BY_STEP.get((wi.state, wi.step)) or BY_STATE[wi.state], COST: round(wi.cost_usd, 2)}
        if wi.state == "deployed_test":
            m = (wi.data.get("board") or {}).get("sent", {}).get(MINUTES)
            m = minutes(self.o.store.audit_rows(wi.id, 1_000_000)) if m is None else m
            if m is not None:
                out[MINUTES] = m
        return out

    def push(self, wi: WorkItem, number: int, want: dict) -> None:
        m, b = self.meta(number), dict(wi.data.get("board") or {})
        new = "item" not in b
        if new:
            node = self.o.gh.get(f"repos/{wi.repo}/issues/{wi.issue}")["node_id"]
            b["item"] = self.gh.graphql(ADD, {"p": m["id"], "c": node})["addProjectV2ItemById"]["item"]["id"]
        sent = b.get("sent", {})
        if want.get("archived"):
            self.gh.graphql(ARCHIVE, {"p": m["id"], "i": b["item"]})
        else:
            for name, value in want.items():
                if sent.get(name) != value:
                    v = {"singleSelectOptionId": m["options"][value]} if name == STATUS else {"number": value}
                    self.gh.graphql(SET, {"p": m["id"], "i": b["item"], "f": m["fields"][name], "v": v})
        # Yeni kartta board'un "Item added to project" workflow'u Status'ü sonradan ezebilir: sonraki tick bir kez daha yazar.
        b["sent"] = {k: v for k, v in want.items() if not (new and k == STATUS)}
        wi.data["board"] = b
        self.o.store.save(wi)

    def sync(self) -> int:
        """Değişen kartları yazar; yazılan kart sayısını döndürür. Değişiklik yoksa GitHub'a istek gitmez."""
        n = 0
        boards = {name: p["board"] for name, p in self.o.policy.projects["projects"].items() if p.get("board")}
        for wi in self.o.store.all() if boards else []:
            number = boards.get(wi.project)
            if not number or time.time() < self._next.get(wi.project, 0):
                continue
            if wi.state == "cancelled" and not wi.data.get("board"):
                continue   # hiç kartı olmamış iptal
            try:
                want = self.wanted(wi)
                if (wi.data.get("board") or {}).get("sent") == want:
                    continue
                self.push(wi, number, want)
                n += 1
                self._error.pop(wi.project, None)
            except Exception as e:
                self._next[wi.project], err = time.time() + RETRY_SECONDS, f"{type(e).__name__}: {e}"[:300]
                self._meta.pop(number, None)   # alanlar değişmiş olabilir
                if err != self._error.get(wi.project):   # aynı hata ardı ardına bir kez yazılır
                    self.o.store.audit(wi.id, "orchestrator", "error", {"where": "board", "error": err})
                self._error[wi.project] = err
        return n
