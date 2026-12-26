"""Ekonomik takvim: önümüzdeki haftanın veri ve karar açıklamaları.

  - Türkiye verileri : TÜİK'in resmî takvimi (takvim.tuik.gov.tr — sitenin kendi takvim bileşeninin servisi)
  - TCMB toplantıları: data/ppk_takvimi.json (yıllık, resmî metinden)
  - Tatiller         : `holidays` paketi (borsanın kapalı olduğu günler)
  - Küresel          : Forex Factory haftalık dosyası (beklenti + önceki değer). Yalnızca içinde bulunulan haftayı
                       verir; hafta (pazar başlar) henüz dönmemişse bölüm boş kalır ve `notes` ile bildirilir.

Her kaynak bağımsızdır; biri okunamazsa diğerleri etkilenmez.
"""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import List, Tuple

import requests

from config import BASE_DIR

log = logging.getLogger("takvim")

TR_TZ = timezone(timedelta(hours=3))
UA = {"User-Agent": "Mozilla/5.0 MorningBriefing/1.0"}
TUIK_URL = "https://takvim.tuik.gov.tr/Home/GetTakvim/"
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_COUNTRIES = {"USD": "ABD", "EUR": "Euro", "GBP": "İngiltere", "CNY": "Çin", "JPY": "Japonya"}
# TÜİK bültenlerinden piyasayı ilgilendirenler ("high" = yüksek önem)
TUIK_HIGH = ("tüketici fiyat endeksi", "gayrisafi yurt içi hasıla", "dönemsel gayrisafi", "işgücü istatistikleri")
TUIK_MEDIUM = ("üretici fiyat", "sanayi üretim", "dış ticaret", "güven endeks", "perakende", "konut satış", "ciro",
               "işgücü girdi", "turizm istatistik", "inşaat maliyet", "hanehalkı")


def _event(day: date, time: str, country: str, event: str, importance: str, source: str,
           forecast=None, previous=None) -> dict:
    return {"date": day.isoformat(), "time": time, "country": country, "event": event, "importance": importance,
            "forecast": forecast or None, "previous": previous or None, "source": source}


def tuik_events(start: date, end: date) -> List[dict]:
    def one(day: date) -> List[dict]:
        r = requests.get(TUIK_URL, params={"value": day.strftime("%d/%m/%Y"), "dilId": 1}, timeout=20, headers=UA)
        r.raise_for_status()
        out = []
        for x in r.json() or []:
            name = (x.get("adi") or "").strip()
            low = name.replace("İ", "i").replace("I", "ı").lower()
            level = "high" if any(k in low for k in TUIK_HIGH) else "medium" if any(k in low for k in TUIK_MEDIUM) else None
            if level and "uydu" not in low:
                out.append(_event(day, (x.get("g_TARIH") or "T10:00")[11:16] or "10:00", "Türkiye",
                                  f"{name} ({x.get('donemi')})" if x.get("donemi") else name, level, "TÜİK"))
        return out

    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    with ThreadPoolExecutor(3) as ex:
        return [e for rows in ex.map(one, days) for e in rows]


def tcmb_events(start: date, end: date) -> List[dict]:
    data = json.loads((BASE_DIR / "data" / "ppk_takvimi.json").read_text(encoding="utf-8"))
    out = []
    for key, time, title in (("faiz_karari", "14:00", "TCMB faiz kararı (PPK)"),
                             ("enflasyon_raporu", "10:30", "TCMB Enflasyon Raporu")):
        out += [_event(date.fromisoformat(d), time, "Türkiye", title, "high", "TCMB")
                for d in data.get(key, []) if start <= date.fromisoformat(d) <= end]
    return out


def holiday_events(start: date, end: date) -> List[dict]:
    import holidays

    tr = holidays.Turkey(years={start.year, end.year}, language="tr")
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    return [_event(d, "", "Türkiye", f"Resmî tatil: {tr[d]} (borsa kapalı)", "high", "Takvim")
            for d in days if d in tr and d.weekday() < 5]


def global_events(start: date, end: date) -> List[dict]:
    r = requests.get(FF_URL, timeout=20, headers=UA)
    r.raise_for_status()
    out = []
    for x in r.json():
        if x.get("country") not in FF_COUNTRIES or x.get("impact") not in ("High", "Medium"):
            continue
        when = datetime.fromisoformat(x["date"]).astimezone(TR_TZ)
        if start <= when.date() <= end:
            out.append(_event(when.date(), when.strftime("%H:%M"), FF_COUNTRIES[x["country"]], x["title"],
                              x["impact"].lower(), "Forex Factory", x.get("forecast"), x.get("previous")))
    return out


def week_calendar(start: date, end: date) -> Tuple[List[dict], List[str]]:
    """(olaylar, notlar) — notlar, okunamayan veya henüz yayımlanmamış kaynakları okuyucuya bildirir."""
    events: List[dict] = []
    notes: List[str] = []
    for name, fn in (("TÜİK", tuik_events), ("TCMB", tcmb_events), ("tatil", holiday_events), ("küresel", global_events)):
        try:
            rows = fn(start, end)
        except Exception as exc:  # noqa: BLE001 — her kaynak bağımsız
            log.warning("%s takvimi okunamadı: %s", name, exc)
            notes.append(f"{name.capitalize() if name != 'TÜİK' else name} takvimine bu hafta ulaşılamadı.")
            continue
        if name == "küresel" and not rows:
            notes.append("Küresel takvim henüz yeni haftayı içermiyor.")
        log.info("%s takvimi: %d olay", name, len(rows))
        events += rows
    return sorted(events, key=lambda e: (e["date"], e["time"])), notes


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    monday = datetime.now(TR_TZ).date()
    monday += timedelta(days=7 - monday.weekday())
    rows, info = week_calendar(monday, monday + timedelta(days=6))
    for e in rows:
        print(e["date"], e["time"] or "  —  ", e["country"], "|", e["event"], "|", e["importance"], e["forecast"], e["previous"])
    print(info)
