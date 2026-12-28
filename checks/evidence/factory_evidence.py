"""pytest eklentisi: işin senaryolarını sınayan her testin son ekranını ve son API çağrılarını kaydeder.

`checks.ci_runner` acceptance koşusuna ekler; proje reposunda kurulum istemez. Kanıt bir testin sonucunu hiçbir zaman değiştirmez:
buradaki her hata yutulur. Çıktı: FACTORY_EVIDENCE_DIR altında test başına bir JSON ve varsa ekran görüntüleri.

FACTORY_TRACE_DIR verilirse düşen her testin (FACTORY_TRACE_ALL ile geçenlerin de) tarayıcı istekleri, cevap kodları ve konsol hataları
ayrıca oraya yazılır: aralıklı düşen testte düşen ve geçen deneme karşılaştırılabilsin.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

import pytest

SECRET_KEY = re.compile(r"password|passwd|token|secret|authorization|jwt", re.I)
SECRET_TEXT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+|(?<=token=)[^&\s\"']+", re.I)
IDS = set(os.environ.get("FACTORY_EVIDENCE_IDS", "").split())
KEEP_CALLS, KEEP_PAGES = 4, 3
SETTLE_MS = 3000   # görüntüden önce sayfanın yüklenmesi en çok bu kadar beklenir
LOADED = """() => !document.querySelector('[aria-busy="true"]') && !/^\\s*(Yükleniyor|Loading)\\b[.… ]*$/mi.test((document.querySelector('main') || document.body).innerText)"""
TRACE_DIR, TRACE_ALL, KEEP_TRACE = os.environ.get("FACTORY_TRACE_DIR", ""), bool(os.environ.get("FACTORY_TRACE_ALL")), 60


def masked(value, key: str = ""):
    if SECRET_KEY.search(key) and isinstance(value, (str, int)) and not isinstance(value, bool):
        return "***"
    if isinstance(value, dict):
        return {k: masked(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [masked(v, key) for v in value[:5]]
    return SECRET_TEXT.sub("***", value)[:300] if isinstance(value, str) else value


def scenario_ids(item) -> list[str]:
    said = {str(v) for k, v in item.user_properties if k == "wi"}
    return sorted(i for i in IDS if any(re.search(re.escape(i) + r"(?!\d)", s) for s in said))


def listen(item) -> list[str]:
    """Testin tarayıcı penceresindeki istek, cevap ve hatalar; test başladığından beri geçen saniyeyle."""
    lines, start = [], time.monotonic()
    page = item.funcargs.get("page") if TRACE_DIR else None
    if page is None:
        return lines

    def add(text: str) -> None:
        lines.append(f"{time.monotonic() - start:6.2f} {SECRET_TEXT.sub('***', text)[:300]}")
        del lines[:-KEEP_TRACE]

    def req(sign: str, r, tail="") -> None:
        try:
            if r.resource_type in ("document", "xhr", "fetch"):
                add(f"{sign} {r.method} {re.sub(r'^[a-z]+://[^/]+', '', r.url)} {tail}".rstrip())
        except Exception:
            pass
    for event, seen in {"request": lambda r: req("->", r), "response": lambda r: req("<-", r.request, r.status), "requestfailed": lambda r: req("XX", r, r.failure or ""),
                        "console": lambda m: add(f"konsol: {m.text}") if m.type == "error" else None, "weberror": lambda e: add(f"sayfa hatası: {e.error}")}.items():
        try:
            page.context.on(event, seen)
        except Exception:
            pass
    return lines


def write_trace(item, outcome: str) -> None:
    if TRACE_DIR and (outcome == "failed" or TRACE_ALL):
        out = Path(TRACE_DIR)
        out.mkdir(parents=True, exist_ok=True)
        file, *inner = item.nodeid.split("::")
        row = {"test": "::".join([".".join([file.removesuffix(".py").replace("/", "."), *inner[:-1]]), item.name]), "outcome": outcome,
               "trace": getattr(item, "_factory_trace", []), "calls": [{k: c[k] for k in ("method", "path", "status")} for c in getattr(item, "_factory_calls", [])]}
        (out / f"{hashlib.sha256(item.nodeid.encode()).hexdigest()[:12]}.json").write_text(json.dumps(row, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    item._factory_trace = []
    try:
        item._factory_trace = listen(item)
    except Exception:
        pass
    api, calls = item.funcargs.get("api") if IDS else None, []
    real = getattr(api, "call", None)
    if callable(real):
        def call(method, path, *a, **k):
            out = real(method, path, *a, **k)
            try:
                body = a[0] if a else k.get("body")
                status, answer = out if isinstance(out, tuple) and len(out) == 2 else (None, None)
                calls.append({"method": method, "path": masked(path), "body": masked(body), "status": status, "answer": masked(answer)})
                del calls[:-KEEP_CALLS]
            except Exception:
                pass
            return out
        try:
            api.call = call
        except Exception:
            real = None
    item._factory_calls = calls
    item._factory_closed = []
    browser = item.funcargs.get("browser") if IDS else None
    unwatch = lambda: None  # noqa: E731
    if browser is not None:
        try:
            unwatch = watch_expect(item)
            keep_closing(browser, item._factory_closed, item._factory_seen)
        except Exception:
            pass
    yield
    unwatch()
    try:
        del browser.new_context
    except Exception:
        pass
    if callable(real):
        try:
            del api.call   # sınıfın kendi işlevi geri gelir
        except Exception:
            pass


def watch_expect(item):
    """Testin son baktığı öğe: görüntü onun olduğu yeri göstersin. `expect(...)` yalnızca dinlenir, sonucu değişmez. Geri alma işlevini döndürür."""
    item._factory_seen = {}
    try:
        from playwright.sync_api import expect
    except Exception:
        return lambda: None
    kind = type(expect)
    real = kind.__call__

    def call(self, actual, *a, **k):
        try:
            if hasattr(actual, "scroll_into_view_if_needed"):
                item._factory_seen[id(actual.page)] = actual
        except Exception:
            pass
        return real(self, actual, *a, **k)
    kind.__call__ = call
    return lambda: setattr(kind, "__call__", real)


def settle(page, seen: dict) -> None:
    """Yükleme yazısı gidene kadar bekler ve testin son baktığı öğeye kaydırır. Olmazsa sayfa olduğu gibi çekilir."""
    try:
        page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
    except Exception:
        pass
    try:
        page.wait_for_function(LOADED, timeout=SETTLE_MS)
    except Exception:
        pass
    try:
        at = seen.get(id(page))
        if at is not None and at.count():
            at.first.scroll_into_view_if_needed(timeout=500)
    except Exception:
        pass


def keep_closing(browser, kept: list[bytes], seen: dict) -> None:
    """Testin açıp kendisi kapattığı pencere (ikinci cihaz, ikinci kullanıcı) test bitince yoktur: son ekranı kapanırken alınır."""
    real = getattr(browser, "new_context", None)
    if not callable(real):
        return

    def new_context(*a, **k):
        ctx = real(*a, **k)
        try:
            close = ctx.close

            def closing(*x, **y):
                for p in list(ctx.pages):
                    try:
                        if not p.is_closed() and p.url != "about:blank":
                            settle(p, seen)
                            kept.append(p.screenshot(type="jpeg", quality=70, timeout=5000))
                            del kept[:-KEEP_PAGES]
                    except Exception:
                        pass
                return close(*x, **y)
            ctx.close = closing
        except Exception:
            pass
        return ctx
    browser.new_context = new_context


def shots(item) -> list:
    page = item.funcargs.get("page")
    browser = item.funcargs.get("browser") or (page.context.browser if page else None)
    pages = [p for c in browser.contexts for p in c.pages] if browser else []
    return [p for p in pages or [page] if p and not p.is_closed() and p.url != "about:blank"][-KEEP_PAGES:]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    if call.when != "call":
        return
    try:
        write_trace(item, outcome.get_result().outcome)
    except Exception:
        pass
    if not IDS:
        return
    try:
        ids = scenario_ids(item)
        if not ids:
            return
        out = Path(os.environ["FACTORY_EVIDENCE_DIR"])
        out.mkdir(parents=True, exist_ok=True)
        name, images = hashlib.sha256(item.nodeid.encode()).hexdigest()[:12], []
        closed = getattr(item, "_factory_closed", [])
        for n, p in enumerate([*closed, *shots(item)][-KEEP_PAGES:], 1):
            try:
                if isinstance(p, bytes):
                    (out / f"{name}-{n}.jpg").write_bytes(p)
                else:
                    settle(p, getattr(item, "_factory_seen", {}))
                    p.screenshot(path=str(out / f"{name}-{n}.jpg"), type="jpeg", quality=70, timeout=5000)
                images.append(f"{name}-{n}.jpg")
            except Exception:
                pass
        row = {"test": item.name, "file": item.nodeid.split("::")[0], "scenarios": ids, "outcome": outcome.get_result().outcome,
               "images": images, "calls": getattr(item, "_factory_calls", [])}
        (out / f"{name}.json").write_text(json.dumps(row, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    except Exception:
        pass
