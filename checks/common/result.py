"""Kontrollerin ortak çıktı biçimi.

Her madde bir kurala aittir ve dört durumdan birini taşır:
  pass    kural sağlandı
  fail    kural bozuldu ve kural enforce modunda: check başarısız olur
  observe kural bozuldu ama kural observe modunda: raporlanır, merge'ü engellemez
  skip    kural bu PR'a uygulanmadı (ya da kural off modunda)
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict

PASS, FAIL, OBSERVE, SKIP = "pass", "fail", "observe", "skip"
ICON = {PASS: "✅", FAIL: "❌", OBSERVE: "👁️", SKIP: "➖"}


@dataclass
class Item:
    rule: str
    status: str
    message: str = ""
    file: str = ""
    ref: str = ""  # senaryo ID'si, commit SHA'sı vb.


@dataclass
class Result:
    check: str
    items: list[Item] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)

    def add(self, rule: str, ok: bool, message: str = "", *, mode: str = "enforce", file: str = "", ref: str = "", ok_message: str = "") -> bool:
        """Maddeyi kuralın moduna göre ekler. `ok` False ise enforce→fail, observe→observe, off→skip.

        `message` kural bozulduğunda gösterilir; kural sağlandığında yalnızca `ok_message` gösterilir."""
        if mode == "off":
            self.items.append(Item(rule, SKIP, "kural off modunda", file, ref))
            return True
        if ok:
            self.items.append(Item(rule, PASS, ok_message, file, ref))
            return True
        self.items.append(Item(rule, FAIL if mode == "enforce" else OBSERVE, message, file, ref))
        return mode != "enforce"

    def skip(self, rule: str, message: str = "") -> None:
        self.items.append(Item(rule, SKIP, message))

    @property
    def ok(self) -> bool:
        return not any(i.status == FAIL for i in self.items)

    @property
    def failed(self) -> list[Item]:
        return [i for i in self.items if i.status == FAIL]

    @property
    def observed(self) -> list[Item]:
        return [i for i in self.items if i.status == OBSERVE]

    def summary_line(self) -> str:
        f, o = len(self.failed), len(self.observed)
        if f:
            return f"{f} madde başarısız" + (f", {o} gözlem" if o else "")
        return "geçti" + (f", {o} gözlem" if o else "")

    def markdown(self) -> str:
        out = [f"### {ICON[PASS] if self.ok else ICON[FAIL]} {self.check}: {self.summary_line()}", ""]
        shown = [i for i in self.items if i.status in (FAIL, OBSERVE)]
        shown.sort(key=lambda i: 0 if i.status == FAIL else 1)
        if shown:
            out += ["| | Kural | Açıklama | Yer |", "| :-- | :-- | :-- | :-- |"]
            for i in shown:
                where = " ".join(x for x in (f"`{i.file}`" if i.file else "", f"`{i.ref}`" if i.ref else "") if x)
                out.append(f"| {ICON[i.status]} | `{i.rule}` | {i.message.replace('|', chr(92) + '|')} | {where} |")
            out.append("")
        bad = {i.rule for i in shown}
        passed: dict[str, str] = {}
        for i in self.items:
            if i.status == PASS and i.rule not in bad:
                passed[i.rule] = passed.get(i.rule) or i.message
        if passed:
            out.append("Geçen kurallar: " + ", ".join(f"`{r}`" + (f" ({m})" if m else "") for r, m in passed.items()))
        skipped = sorted({i.rule for i in self.items if i.status == SKIP})
        if skipped:
            out += ["", "Uygulanmayan kurallar: " + ", ".join(f"`{r}`" for r in skipped)]
        for n in self.notes:
            out += ["", f"> {n}"]
        return "\n".join(out) + "\n"

    def to_json(self) -> str:
        return json.dumps({"check": self.check, "ok": self.ok, "items": [asdict(i) for i in self.items],
                           "notes": self.notes, "data": self.data}, ensure_ascii=False, indent=2)
