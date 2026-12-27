"""pytest eklentisi: işin senaryolarını sınayan her testin son ekranını ve son API çağrılarını kaydeder.

`checks.ci_runner` acceptance koşusuna ekler; proje reposunda kurulum istemez. Kanıt bir testin sonucunu hiçbir zaman değiştirmez:
buradaki her hata yutulur. Çıktı: FACTORY_EVIDENCE_DIR altında test başına bir JSON ve varsa ekran görüntüleri.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import pytest

SECRET_KEY = re.compile(r"password|passwd|token|secret|authorization|jwt", re.I)
SECRET_TEXT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+|(?<=token=)[^&\s\"']+", re.I)
IDS = set(os.environ.get("FACTORY_EVIDENCE_IDS", "").split())
KEEP_CALLS, KEEP_PAGES = 4, 3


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


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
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
    yield
    if callable(real):
        try:
            del api.call   # sınıfın kendi işlevi geri gelir
        except Exception:
            pass


def shots(item) -> list:
    page = item.funcargs.get("page")
    browser = item.funcargs.get("browser") or (page.context.browser if page else None)
    pages = [p for c in browser.contexts for p in c.pages] if browser else []
    return [p for p in pages or [page] if p and not p.is_closed() and p.url != "about:blank"][-KEEP_PAGES:]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    if call.when != "call" or not IDS:
        return
    try:
        ids = scenario_ids(item)
        if not ids:
            return
        out = Path(os.environ["FACTORY_EVIDENCE_DIR"])
        out.mkdir(parents=True, exist_ok=True)
        name, images = hashlib.sha256(item.nodeid.encode()).hexdigest()[:12], []
        for n, p in enumerate(shots(item), 1):
            try:
                p.screenshot(path=str(out / f"{name}-{n}.jpg"), type="jpeg", quality=70, timeout=5000)
                images.append(f"{name}-{n}.jpg")
            except Exception:
                pass
        row = {"test": item.name, "file": item.nodeid.split("::")[0], "scenarios": ids, "outcome": outcome.get_result().outcome,
               "images": images, "calls": getattr(item, "_factory_calls", [])}
        (out / f"{name}.json").write_text(json.dumps(row, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    except Exception:
        pass
