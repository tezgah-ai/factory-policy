"""Holdout raporunun okunması: testler ürünü sınadı mı, yoksa kendi kurulumlarında mı düştü?"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path


def broken_setup(report: Path) -> str:
    """Bütün senaryolar aynı yerde, senaryoya varmadan düştüyse hatanın metni; değilse "". Böyle bir koşu ürün için kanıt değildir
    (conduit-hub#98 ve #753: yardımcı fonksiyon, API'nin reddettiği bir e-postayla kullanıcı açtı; beş senaryonun hiçbiri özelliğe bakmadı).

    Aynı yer: bir fixture'ın aynı hatası ya da test dosyasındaki bir yardımcı fonksiyonun aynı satırı. Testin kendi satırında düşen senaryo sayılmaz."""
    try:
        cases = list(ET.parse(report).getroot().iter("testcase"))
    except (OSError, ET.ParseError):
        return ""
    places, first = set(), ""
    for c in cases:
        if (e := c.find("error")) is not None:
            place = ("fixture", e.get("message", ""))
        elif (e := c.find("failure")) is not None:
            lines = re.findall(r"^\S*test_\w+\.py:(\d+):", e.text or "", re.M)
            if len(lines) < 2:   # tek satır: test fonksiyonunun kendisi
                return ""
            place = ("helper", lines[-1])
        else:
            return ""
        places.add(place)
        first = first or e.get("message", "") or "(hata metni yok)"
    return first[:600] if len(cases) > 1 and len(places) == 1 else ""
