"""contract-break: bir servisin OpenAPI contract'ında backward incompatible değişiklik (çatı belge, Kural modları).

Yalnızca iki belgeyi karşılaştırır; hiçbir şey çalıştırmaz. Consumer'ı bozan değişiklikler: kaldırılan path, method, başarılı status ya da
cevap alanı; tipi değişen alan; yeni zorunlu parametre ya da istek alanı. Alan eklemek ve zorunluluğu kaldırmak kırılma değildir.
"""
from __future__ import annotations

import json
import re

import yaml

METHODS = ("get", "post", "put", "patch", "delete")


def load(text: str) -> dict:
    d = json.loads(text) if text.lstrip().startswith("{") else yaml.safe_load(text)
    if not isinstance(d, dict) or "paths" not in d:
        raise ValueError("OpenAPI belgesi değil (`paths` yok)")
    return d


def _ref(doc: dict, node):
    for _ in range(20):
        if not isinstance(node, dict) or "$ref" not in node:
            break
        cur = doc
        for part in node["$ref"].removeprefix("#/").split("/"):
            cur = cur.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(cur, dict) else {}
        node = cur
    return node if isinstance(node, dict) else {}


def _type(s: dict) -> frozenset:
    t = s.get("type")
    types = set(t if isinstance(t, list) else [t] if t else [])
    for alt in s.get("anyOf", []) + s.get("oneOf", []):
        types |= _type(alt) if isinstance(alt, dict) else set()
    return frozenset(types)


def _merge(doc: dict, s: dict) -> dict:
    """allOf parçalarını tek şemada toplar."""
    s = _ref(doc, s)
    if "allOf" not in s:
        return s
    out = {k: v for k, v in s.items() if k != "allOf"} | {"properties": dict(s.get("properties", {})), "required": list(s.get("required", []))}
    for part in s["allOf"]:
        p = _merge(doc, part)
        out["properties"] |= p.get("properties", {})
        out["required"] += p.get("required", [])
        out.setdefault("type", p.get("type"))
    return out


def _schema(a_doc, a, b_doc, b, where: str, response: bool, out: list[str], depth: int = 0) -> None:
    if depth > 8:
        return
    a, b = _merge(a_doc, a), _merge(b_doc, b)
    ta, tb = _type(a), _type(b)
    if ta and tb and ((tb - ta) if response else (ta - tb)) - ({"integer"} if response and "number" in ta else set()):
        out.append(f"{where}: tip {'/'.join(sorted(ta))} → {'/'.join(sorted(tb))}")
        return
    pa, pb = a.get("properties", {}), b.get("properties", {})
    if response:
        out += [f"{where}.{k}: cevap alanı kaldırıldı" for k in pa if k not in pb]
    else:
        out += [f"{where}.{k}: yeni zorunlu istek alanı" for k in b.get("required", []) if k not in a.get("required", [])]
    for k in pa:
        if k in pb:
            _schema(a_doc, pa[k], b_doc, pb[k], f"{where}.{k}", response, out, depth + 1)
    if "items" in a and "items" in b:
        _schema(a_doc, a["items"], b_doc, b["items"], f"{where}[]", response, out, depth + 1)


def _body(doc: dict, node) -> dict | None:
    content = _ref(doc, node).get("content") or {}
    return next((c.get("schema", {}) for t, c in content.items() if "json" in t), None)


def _paths(doc: dict) -> dict[str, dict]:
    return {re.sub(r"\{[^}]*\}", "{}", p): _ref(doc, item) for p, item in (doc.get("paths") or {}).items()}


def breaks(old: dict, new: dict) -> list[str]:
    out: list[str] = []
    pa, pb = _paths(old), _paths(new)
    for path, item in pa.items():
        for m in METHODS:
            if m not in item:
                continue
            name = f"{m.upper()} {path}"
            if path not in pb or m not in pb[path]:
                out.append(f"{name}: endpoint kaldırıldı")
                continue
            a, b = item[m], pb[path][m]

            def params(doc, holder, op):
                ps = [_ref(doc, p) for p in [*holder.get("parameters", []), *op.get("parameters", [])]]
                return {(p.get("in"), p.get("name")): p for p in ps if p.get("in") != "path"}
            qa, qb = params(old, item, a), params(new, pb[path], b)
            out += [f"{name}: `{k[1]}` artık zorunlu parametre" for k, p in qb.items() if p.get("required") and not qa.get(k, {}).get("required")]
            ba, bb = _body(old, a.get("requestBody", {})), _body(new, b.get("requestBody", {}))
            if bb is not None:
                if ba is not None:
                    _schema(old, ba, new, bb, f"{name} istek", False, out)
                elif _ref(new, b["requestBody"]).get("required"):
                    out.append(f"{name}: istek gövdesi artık zorunlu")
            ra, rb = a.get("responses", {}), b.get("responses", {})
            for code in (str(c) for c in ra):
                if not code.startswith("2"):
                    continue
                rb_s = {str(k): v for k, v in rb.items()}
                if code not in rb_s:
                    out.append(f"{name}: {code} cevabı kaldırıldı")
                    continue
                sa, sb = _body(old, {str(k): v for k, v in ra.items()}[code]), _body(new, rb_s[code])
                if sa is not None:
                    _schema(old, sa, new, sb or {}, f"{name} {code}", True, out)
    return out
