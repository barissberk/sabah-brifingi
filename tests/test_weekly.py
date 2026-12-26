"""Haftalık bülten: tarih mantığı, piyasa değişimi, karne, yedek mod, denetim, gönderim; takvim ve KAP yeniden deneme."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest
import requests

from agents import calendar_source, kap_source, llm, weekly
from config import Settings

SUNDAY = date(2026, 12, 27)
CAL = [{"date": "2026-12-30", "time": "10:00", "country": "Türkiye", "event": "İşgücü İstatistikleri", "importance": "high",
        "forecast": None, "previous": None, "source": "TÜİK"}]


def content(**kw) -> weekly.WeeklyContent:
    base = dict(summary=["BIST haftayı yükselişle kapattı."], banks=[], expectations=["Yeni beklenti"], verdicts=[],
                developments=[weekly.Development(title="Faiz indi", what="Politika faizi %35 oldu.", why="Kredi maliyeti düşer.",
                                                 source="Foreks", url="https://k.test/1")],
                outlook=[weekly.Outlook(topic="Enflasyon", why="Yön belirler", up="Düşük gelirse", down="Yüksek gelirse")])
    return weekly.WeeklyContent(**{**base, **kw})


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = Settings()
    s.output_dir, s.archive_dir, s.subscribers = tmp_path / "out", str(tmp_path / "arsiv"), ["a@example.com"]
    daily = tmp_path / "arsiv" / "gunluk"
    daily.mkdir(parents=True)
    (tmp_path / "arsiv" / "haftalik").mkdir()
    for d in ("2026-12-18", "2026-12-21", "2026-12-25"):
        (daily / f"{d}.json").write_text(json.dumps({
            "date": d, "executive_summary": ["Faiz kararı öne çıktı"], "markets": [], "global_developments": [],
            "turkey_agenda": [{"headline": "Faiz indi", "summary": "Politika faizi %35 oldu", "source": "Foreks",
                               "url": "https://k.test/1", "impact": "high"}]}), encoding="utf-8")
    return s


def closes(_symbol):
    return [(date(2026, 12, 18), 100.0), (date(2026, 12, 21), 101.0), (date(2026, 12, 25), 105.0)]


def build(settings, monkeypatch, result):
    monkeypatch.setattr(llm, "available", lambda s: True)
    monkeypatch.setattr(llm, "generate_json", lambda *a: result)
    return weekly.build(settings, SUNDAY, news=[], history=closes, calendar=lambda a, b: (CAL, []))


def test_issue_date_rolls_back_to_sunday():
    at = lambda *a: datetime(*a, 12, tzinfo=timezone(timedelta(hours=3)))  # noqa: E731
    assert weekly.issue_date(at(2026, 12, 27)) == SUNDAY
    assert weekly.issue_date(at(2026, 12, 28)) == SUNDAY == weekly.issue_date(at(2026, 12, 29))   # geciken iş
    assert weekly.issue_date(at(2026, 12, 26)) == date(2026, 12, 26)


def test_week_covers_right_days_and_change(settings, monkeypatch):
    w = build(settings, monkeypatch, content())
    assert w.days_covered == ["2026-12-21", "2026-12-25"]                    # önceki hafta (18 Aralık) girmez
    assert w.markets[0].change_pct == pytest.approx(5.0)                       # önceki cuma kapanışına göre
    assert (w.next_start, w.next_end) == ("2026-12-28", "2027-01-03")
    assert w.scorecard == []                                                   # ilk sayı: karne yok


def test_scorecard_keeps_original_text_and_missing_is_unknown(settings, monkeypatch):
    (Path(settings.archive_dir) / "haftalik" / "2026-12-20.json").write_text(
        json.dumps({"expectations": ["Faiz iner", "Kur düşer"]}), encoding="utf-8")
    w = build(settings, monkeypatch, content(verdicts=[weekly.Verdict(no=1, outcome="gerçekleşti", evidence="Faiz indi")]))
    assert [(s.expectation, s.outcome) for s in w.scorecard] == [("Faiz iner", "gerçekleşti"), ("Kur düşer", "belirsiz")]
    html = weekly.render(w, settings)
    assert "BEKLENTİ KARNESİ · 1 / 1" in html                                 # belirsiz puana girmez


def test_old_weekly_is_not_scored(settings):
    f = Path(settings.archive_dir) / "haftalik" / "2026-12-06.json"
    f.write_text("{}", encoding="utf-8")
    assert weekly.previous_weekly(Path(settings.archive_dir), SUNDAY) is None


def test_invented_link_and_figure_are_caught(settings, monkeypatch):
    bad = content(summary=["Enflasyon %88 oldu."])
    bad.developments[0].url = "https://uydurma.test"
    w = build(settings, monkeypatch, bad)
    assert w.developments[0].url is None and "88" in w.unverified_figures and "35" not in w.unverified_figures


def test_ai_failure_falls_back_without_expectations(settings, monkeypatch):
    monkeypatch.setattr(llm, "available", lambda s: True)
    monkeypatch.setattr(llm, "generate_json", lambda *a: (_ for _ in ()).throw(llm.LLMError("503")))
    monkeypatch.setattr(weekly._time, "sleep", lambda s: None)
    w = weekly.build(settings, SUNDAY, news=[], history=closes, calendar=lambda a, b: (CAL, ["Küresel takvim yok."]))
    html = weekly.render(w, settings)
    assert not w.ai and w.expectations == [] and w.developments[0].title == "Faiz indi"
    assert "Yapay zekâya bu hafta ulaşılamadı" in html and "Küresel takvim yok." in html


def test_empty_week_is_an_error(settings):
    with pytest.raises(RuntimeError):
        weekly.build(settings, date(2026, 11, 1), news=[], history=closes, calendar=lambda a, b: ([], []))


def test_prepare_and_dispatch_end_to_end(settings, monkeypatch):
    w = build(settings, monkeypatch, content())
    monkeypatch.setattr(weekly, "build", lambda s, d: w)
    monkeypatch.setattr(weekly, "make_audio", lambda *a: __import__("agents.video_agent", fromlist=["x"]).MediaResult(status="failed"))
    weekly.prepare(settings, SUNDAY)
    res = weekly.dispatch(settings, SUNDAY, dry_run=True, wait=False)
    msg = BytesParser(policy=policy.default).parsebytes(Path(res.eml_path).read_bytes())
    body = msg.get_body(("html",)).get_content()
    assert "Haftalık Finans Bülteni" in msg["Subject"] and "Yeni beklenti" in body and "30 Aralık Çarşamba" in body


# --- takvim ----------------------------------------------------------------
def test_global_calendar_filters_and_converts(monkeypatch):
    class R:
        def raise_for_status(self): pass
        def json(self):
            return [{"title": "CPI m/m", "country": "USD", "date": "2026-12-29T08:30:00-05:00", "impact": "High", "forecast": "0.3%", "previous": ""},
                    {"title": "Old", "country": "USD", "date": "2026-12-22T08:30:00-05:00", "impact": "High"},
                    {"title": "Low", "country": "USD", "date": "2026-12-29T08:30:00-05:00", "impact": "Low"},
                    {"title": "NZ", "country": "NZD", "date": "2026-12-29T08:30:00-05:00", "impact": "High"}]
    monkeypatch.setattr(calendar_source.requests, "get", lambda *a, **k: R())
    rows = calendar_source.global_events(date(2026, 12, 28), date(2027, 1, 3))
    assert [(r["event"], r["time"], r["forecast"], r["previous"]) for r in rows] == [("CPI m/m", "16:30", "0.3%", None)]


def test_calendar_source_failure_is_reported(monkeypatch):
    boom = lambda a, b: (_ for _ in ()).throw(requests.ConnectionError("x"))  # noqa: E731
    monkeypatch.setattr(calendar_source, "tuik_events", boom)
    monkeypatch.setattr(calendar_source, "global_events", lambda a, b: [])
    rows, notes = calendar_source.week_calendar(date(2027, 1, 18), date(2027, 1, 24))
    assert [r["event"] for r in rows] == ["TCMB faiz kararı (PPK)"] and rows[0]["date"] == "2027-01-21"
    assert len(notes) == 2 and "TÜİK" in notes[0] and "Küresel" in notes[1]


# --- KAP yeniden deneme ------------------------------------------------------
def test_kap_retries_transient_disconnect(monkeypatch):
    calls = []

    class Http:
        def get(self, *a, **k):
            calls.append(1)
            if len(calls) < 3:
                raise requests.ConnectionError("Remote end closed connection")
            return type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: [{"disclosureIndex": 1}]})()
    monkeypatch.setattr(kap_source._time, "sleep", lambda s: None)
    assert kap_source.fetch_raw(Http()) == [{"disclosureIndex": 1}] and len(calls) == 3


def test_kap_gives_up_after_all_retries(monkeypatch):
    http = type("H", (), {"get": lambda s, *a, **k: (_ for _ in ()).throw(requests.ConnectionError("x"))})()
    monkeypatch.setattr(kap_source._time, "sleep", lambda s: None)
    with pytest.raises(requests.ConnectionError):
        kap_source.fetch_raw(http)


def test_expectation_with_invented_level_is_dropped(settings, monkeypatch):
    w = build(settings, monkeypatch, content(expectations=["BIST 100 haftayı 11.000 üzerinde kapatır", "İşgücü verisi 30 Aralık'ta açıklanır"]))
    assert w.expectations == ["İşgücü verisi 30 Aralık'ta açıklanır"]
