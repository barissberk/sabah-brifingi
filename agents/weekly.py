"""Haftalık bülten (pazar 18:00): geçen haftanın özeti, önümüzdeki haftanın beklentileri, Beklenti Karnesi.

Girdi : arşivdeki günlük bültenler (ARCHIVE_DIR/gunluk/<tarih>.json), hafta sonu haberleri, piyasa verisi, takvim
Çıktı : output/<pazar>/weekly.json + weekly.html + haftalik_ses.mp3; gönderimden sonra ARCHIVE_DIR/haftalik/'a arşivlenir

Beklenti Karnesi: her hafta yazılan `expectations` arşivlenir; ertesi hafta yapay zekâ bunları yalnızca o haftanın
bültenlerine ve piyasa verisine bakarak değerlendirir. Kanıt yoksa sonuç "belirsiz" olur.

    python -m agents.weekly --prepare                  # hazırla (bulut 1. aşama)
    python -m agents.weekly --dispatch [--no-wait] [--dry-run]
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import re
import sys
import time as _time
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, List, Literal, Optional

from pydantic import BaseModel, Field

from agents import calendar_source, llm
from config import Settings, get_settings

log = logging.getLogger("weekly")
TR_TZ = timezone(timedelta(hours=3))

MARKETS = [("BIST 100", "XU100.IS", "", 2), ("USD/TRY", "USDTRY=X", "", 4),
           ("Brent Petrol", "BZ=F", "$", 2), ("Ons Altın", "GC=F", "$", 2)]
SCRIPT_MIN, SCRIPT_MAX = 330, 400
Outcome = Literal["gerçekleşti", "kısmen", "gerçekleşmedi", "belirsiz"]


# --------------------------------------------------------------------------- modeller
class Development(BaseModel):
    title: str
    what: str = Field(description="Ne oldu: 1-2 cümle")
    why: str = Field(description="Neden önemli / sonucu ne: 1 cümle")
    source: str
    url: Optional[str] = None


class BankWeek(BaseModel):
    bank: str
    summary: str


class Outlook(BaseModel):
    topic: str
    why: str
    up: str = Field(description="Piyasayı destekleyecek senaryo")
    down: str = Field(description="Piyasayı baskılayacak senaryo")


class Verdict(BaseModel):
    no: int = Field(description="Beklentinin verilen numarası")
    outcome: Outcome
    evidence: str = Field(description="Kararın dayandığı veri: 1 cümle")


class WeeklyContent(BaseModel):
    """Yapay zekânın ürettiği kısım."""
    summary: List[str]
    developments: List[Development]
    banks: List[BankWeek]
    outlook: List[Outlook]
    expectations: List[str]
    verdicts: List[Verdict]


class WeekMarket(BaseModel):
    label: str
    value: Optional[float] = None
    change_pct: Optional[float] = None
    unit: str = ""
    decimals: int = 2


class ScoreRow(BaseModel):
    expectation: str
    outcome: Outcome
    evidence: str


class Weekly(BaseModel):
    date: str
    week_start: str
    week_end: str
    next_start: str
    next_end: str
    days_covered: List[str]
    markets: List[WeekMarket]
    summary: List[str] = []
    developments: List[Development] = []
    banks: List[BankWeek] = []
    outlook: List[Outlook] = []
    expectations: List[str] = []
    scorecard: List[ScoreRow] = []
    calendar: List[dict] = []
    calendar_notes: List[str] = []
    ai: bool = True
    unverified_figures: List[str] = []


# --------------------------------------------------------------------------- tarih ve veri
def issue_date(now: Optional[datetime] = None) -> date:
    """Bültenin ait olduğu gün. Pazar işi gecikip pazartesi/salıya sarkarsa yine o pazarın sayısıdır."""
    d = (now or datetime.now(TR_TZ)).astimezone(TR_TZ).date()
    return d - timedelta(days=d.weekday() + 1) if d.weekday() <= 1 else d


def week_market(last_day: date, week_start: date, history: Optional[Callable] = None) -> List[WeekMarket]:
    """Haftanın son kapanışı ile önceki haftanın son kapanışı arasındaki değişim."""
    def yf_closes(symbol: str):
        import yfinance as yf

        return [(i.date(), float(v)) for i, v in yf.Ticker(symbol).history(period="1mo")["Close"].dropna().items()]

    out = []
    for label, symbol, unit, dec in MARKETS:
        row = WeekMarket(label=label, unit=unit, decimals=dec)
        try:
            closes = (history or yf_closes)(symbol)
            this = [v for d, v in closes if week_start <= d <= last_day]
            prev = [v for d, v in closes if d < week_start]
            if this:
                row.value = this[-1]
                row.change_pct = (this[-1] / prev[-1] - 1) * 100 if prev else None
        except Exception as exc:  # noqa: BLE001
            log.warning("%s haftalık verisi alınamadı: %s", label, exc)
        out.append(row)
    return out


def load_dailies(archive: Path, start: date, end: date) -> List[dict]:
    rows = []
    for i in range((end - start).days + 1):
        f = archive / "gunluk" / f"{(start + timedelta(days=i)).isoformat()}.json"
        if f.exists():
            rows.append(json.loads(f.read_text(encoding="utf-8")))
    return rows


def previous_weekly(archive: Path, issue: date) -> Optional[dict]:
    """Bir önceki sayı; 10 günden eskiyse (ör. atlanan hafta) karne yapılmaz."""
    files = sorted((archive / "haftalik").glob("*.json"))
    files = [f for f in files if issue - timedelta(days=10) <= date.fromisoformat(f.stem) < issue]
    return json.loads(files[-1].read_text(encoding="utf-8")) if files else None


def slim(day: dict) -> dict:
    """Günlük bültenin yapay zekâya verilecek özü."""
    news = lambda rows: [{k: n.get(k) for k in ("headline", "summary", "source", "url")} for n in rows or []]  # noqa: E731
    focus = day.get("press_focus") or {}
    return {
        "date": day["date"], "ozet": day.get("executive_summary"),
        "piyasa": [{k: m.get(k) for k in ("label", "value", "change_pct")} for m in day.get("markets", [])],
        "kuresel": news(day.get("global_developments")), "turkiye": news(day.get("turkey_agenda")),
        "bankalar": {w["bank"]: ([w["headline"]] if w.get("is_new") and w.get("headline") else [])
                     + [f"{m['headline']} ({m['source']}, {m['published']})" for m in w.get("mentions", [])]
                     for w in day.get("bank_watch", [])},
        f"basinda_{focus.get('bank', 'QNB')}": [i["headline"] for i in focus.get("items", [])],
    }


# --------------------------------------------------------------------------- yapay zekâ
SYSTEM = """Sen bir yatırım bankasının haftalık piyasa bülteninin baş editörüsün. Pazar akşamı yayımlanan bu sayı,
günlük bültenleri tekrar etmez: haftanın ne anlama geldiğini ve önümüzdeki haftayı anlatır.
Kurallar:
- Yalnızca verilen günlük bültenleri, hafta sonu haberlerini, piyasa verisini ve takvimi kullan. Rakam, tarih, olay uydurma.
- Aynı konu hafta içinde değiştiyse SON durumu yaz; gerekirse seyrini belirt ("salı günü X, cuma Y").
- summary: 3-4 AYRI madde; her biri en fazla 30 kelimelik tek cümle. Haftanın ana hikâyesi.
- Piyasa hareketine neden atfetme; kaynak haber açıkça söylemiyorsa "yükselişi X sağladı" yazma, olayları yan yana ver.
- developments: en önemli 5 gelişme, önem sırasıyla. source ve url'yi verilen haberden aynen al.
- banks: yalnızca o hafta haberi olan bankalar (Garanti BBVA, Akbank, Yapı Kredi, QNB); promosyon haberlerini atla.
- outlook: önümüzdeki hafta izlenecek 3 konu, iki yönlü senaryoyla. Fiyat hedefi ve yatırım tavsiyesi verme.
- expectations: önümüzdeki hafta için 3-5 beklenti. Takvimdeki veri açıklamaları, beklenen kararlar, düzenlemeler ve
  jeopolitik/şirket gelişmeleri hakkında yaz. Gelecek pazar doğru/yanlış denebilecek, tek cümlelik ve ölçülebilir olsun:
  "belirgin", "olumlu" gibi muğlak sözcükler yerine karşılaştırma kur ("önceki aydan yüksek gelir", "karar bu hafta
  açıklanır"). Zaten takvimde yazan bir şeyi beklenti sayma: "TÜİK veriyi pazartesi açıklar" YASAK; verinin önceki döneme
  göre nasıl geleceğini ve kısa gerekçesini yaz. Sonucu gerçekten belirsiz olan konuları seç. Endeks, hisse, kur, faiz veya emtia için SEVİYE ya da YÖN TAHMİNİ YAZMA. Verilende olmayan rakam kullanma.
- verdicts: "onceki_beklentiler" listesindeki HER beklentiyi numarasıyla değerlendir. Yalnızca verilen verilere dayan;
  açık kanıt yoksa outcome "belirsiz" olsun. Yanlış çıkan beklentiyi yumuşatma. Liste boşsa verdicts boş olsun.
- Dil: profesyonel, akıcı Türkçe. Yazıların sonuna uyarı ekleme (bülten altbilgisinde var)."""

SCRIPT_SYSTEM = f"""Sen bir finans kanalının haftalık programının spikerisin; pazar akşamı yayını için konuşma metni yaz.
- {SCRIPT_MIN}-{SCRIPT_MAX} kelime. Selamla başla; haftanın hikâyesi, piyasa karnesi, varsa beklenti karnesinin sonucu,
  önümüzdeki haftanın kritik günleri ve izlenecek konular, kısa kapanış.
- Değerleri birimiyle ve yuvarlayarak yaz: "yüzde 0,6", "puan", "dolar", "lira". Sembol ve kısaltma kullanma.
- Yalnızca verilen bilgileri kullan. Yatırım tavsiyesi verme. Yalnızca okunacak metni döndür; başlık ve madde yok."""


def fallback_content(dailies: List[dict]) -> WeeklyContent:
    """Yapay zekâ yokken: günlük bültenlerdeki yüksek etkili haberler. Beklenti ve senaryo üretilmez."""
    devs, seen = [], set()
    for day in reversed(dailies):
        for n in (day.get("turkey_agenda") or []) + (day.get("global_developments") or []):
            if n.get("impact") == "high" and n["headline"] not in seen and len(devs) < 5:
                seen.add(n["headline"])
                devs.append(Development(title=n["headline"], what=n["summary"], why="", source=n["source"], url=n.get("url")))
    last = dailies[-1].get("executive_summary", [])[:3] if dailies else []
    return WeeklyContent(summary=last, developments=devs, banks=[], outlook=[], expectations=[], verdicts=[])


def unverified(content: WeeklyContent, corpus: str, urls: set) -> List[str]:
    """Kaynakta olmayan linkleri siler, geçmeyen rakamları döndürür."""
    from agents.data_agent import FIGURE_RE, _numeric_forms

    corpus = corpus.lower()
    corpus += " " + _numeric_forms(corpus)
    for d in content.developments:
        if d.url and d.url not in urls:
            log.warning("Kaynakta olmayan link kaldırıldı: %s", d.url)
            d.url = None
    text = json.dumps(content.model_dump(exclude={"verdicts": {"__all__": {"no"}}, "developments": {"__all__": {"url"}}}),
                      ensure_ascii=False).lower()
    return sorted({f for f in FIGURE_RE.findall(text) if f not in corpus})


# --------------------------------------------------------------------------- hazırlama
def weekend_news(settings: Settings) -> list:
    from agents.data_agent import fetch_news

    s = copy.copy(settings)
    s.news_lookback_hours, s.kap_enabled, s.bank_news_enabled = 48, False, False
    try:
        return fetch_news(s)
    except Exception as exc:  # noqa: BLE001
        log.warning("Hafta sonu haberleri alınamadı: %s", exc)
        return []


def build(settings: Settings, issue: date, news: Optional[list] = None, history: Optional[Callable] = None,
          calendar: Callable = calendar_source.week_calendar) -> Weekly:
    from agents.data_agent import fmt_tr

    archive = Path(settings.archive_dir)
    start = issue - timedelta(days=issue.weekday())
    nxt, nxt_end = start + timedelta(days=7), start + timedelta(days=13)
    dailies = load_dailies(archive, start, issue)
    if not dailies:
        raise RuntimeError(f"Arşivde {start} haftasına ait günlük bülten yok; haftalık bülten hazırlanamaz")
    markets = week_market(issue, start, history)
    events, notes = calendar(nxt, nxt_end)
    news = weekend_news(settings) if news is None else news
    prev = previous_weekly(archive, issue)
    expected = (prev or {}).get("expectations", [])

    payload = {
        "hafta": f"{start} - {issue}", "onumuzdeki_hafta": f"{nxt} - {nxt_end}",
        "haftalik_piyasa": [{"gosterge": m.label, "son": fmt_tr(m.value, m.decimals),
                             "haftalik_degisim_yuzde": fmt_tr(m.change_pct, 2)} for m in markets],
        "gunluk_bultenler": [slim(d) for d in dailies],
        "hafta_sonu_haberleri": [{"title": n.title, "source": n.source, "url": n.url} for n in news[:150]],
        "takvim": events, "onceki_beklentiler": [{"no": i, "beklenti": e} for i, e in enumerate(expected, 1)],
    }
    raw = json.dumps(payload, ensure_ascii=False)
    content, ai = None, True
    if llm.available(settings):
        for attempt in (1, 2, 3):
            try:
                content = llm.generate_json(settings, SYSTEM, "Bu haftanın sayısını hazırla:\n\n" + raw, WeeklyContent)
                break
            except Exception as exc:  # noqa: BLE001
                log.error("Haftalık yapay zekâ denemesi %d başarısız: %s", attempt, exc)
                _time.sleep(20 * attempt if attempt < 3 else 0)
    if content is None:
        content, ai = fallback_content(dailies), False

    urls = {n.get("url") for d in dailies for n in (d.get("global_developments") or []) + (d.get("turkey_agenda") or [])}
    urls |= {n.url for n in news}
    flags = unverified(content, raw + " " + " ".join(fmt_tr(m.get("value"), 2) + " " + fmt_tr(abs(m.get("change_pct") or 0), 2)
                                                     for d in dailies for m in d.get("markets", [])), urls) if ai else []
    if flags:
        log.warning("Kaynakta doğrulanamayan rakam/tarih: %s", ", ".join(flags))

    # Kaynakta olmayan rakam (ör. modelin seçtiği bir endeks seviyesi) içeren beklenti yayımlanmaz
    if flags:
        from agents.data_agent import FIGURE_RE

        kept = [e for e in content.expectations if not set(FIGURE_RE.findall(e.lower())) & set(flags)]
        for e in set(content.expectations) - set(kept):
            log.warning("Kaynaksız rakam içeren beklenti çıkarıldı: %s", e)
        content.expectations = kept

    # Karne satırları koddan kurulur: beklenti metni arşivdeki haliyle kalır, atlanan beklenti "belirsiz" sayılır
    by_no = {v.no: v for v in content.verdicts}
    score = [ScoreRow(expectation=e, outcome=by_no[i].outcome if i in by_no else "belirsiz",
                      evidence=by_no[i].evidence if i in by_no else "Değerlendirme yapılamadı.")
             for i, e in enumerate(expected, 1)] if ai else []
    log.info("Haftalık: %d gün, %d takvim olayı, %d karne satırı, yapay zekâ=%s", len(dailies), len(events), len(score), ai)
    return Weekly(date=issue.isoformat(), week_start=start.isoformat(), week_end=(start + timedelta(days=4)).isoformat(),
                  next_start=nxt.isoformat(), next_end=nxt_end.isoformat(), days_covered=[d["date"] for d in dailies],
                  markets=markets, calendar=events, calendar_notes=notes, scorecard=score, ai=ai,
                  unverified_figures=flags, **content.model_dump(exclude={"verdicts"}))


def make_audio(w: Weekly, settings: Settings, out: Path):
    """Spiker metni + 1.25x MP3. Hata bülteni durdurmaz."""
    from agents.speech_text import normalize_for_speech
    from agents.video_agent import MediaResult, _wav_seconds, count_words, export_mp3, gemini_tts

    if not (w.ai and settings.gemini_api_key):
        return MediaResult(status="skipped", detail="yapay zekâ veya Gemini anahtarı yok")
    try:
        data = w.model_dump_json(exclude={"developments": {"__all__": {"url"}}, "unverified_figures": True})
        prompt = script = ""
        for _ in range(3):
            script = llm.generate_text(settings, SCRIPT_SYSTEM, prompt or data)
            n = count_words(script)
            if SCRIPT_MIN - 30 <= n <= SCRIPT_MAX + 30:   # küçük sapma için yeniden yazdırma (ücretli)
                break
            prompt = f"{data}\n\nÖnceki taslak {n} kelimeydi:\n{script}\n\n{SCRIPT_MIN}-{SCRIPT_MAX} kelimeye getir."
        (out / "haftalik_metin.txt").write_text(script, encoding="utf-8")
        wav = out / "haftalik_ses.wav"
        wav.write_bytes(gemini_tts(normalize_for_speech(script), settings))
        mp3 = export_mp3(wav, out / "haftalik_ses.mp3", settings.voice_speed)
        if not mp3:
            raise RuntimeError("MP3 üretilemedi")
        log.info("Haftalık ses hazır (%d kelime)", count_words(script))
        return MediaResult(status="ready", kind="audio", file_path=str(mp3), audio_path=str(mp3),
                           duration=_wav_seconds(wav) / settings.voice_speed)
    except Exception as exc:  # noqa: BLE001
        log.error("Haftalık ses üretilemedi, bülten sessiz gidecek: %s", exc)
        return MediaResult(status="failed", detail=str(exc))


OUTCOME_STYLE = {"gerçekleşti": ("✓", "#10B981"), "kısmen": ("◐", "#F59E0B"), "gerçekleşmedi": ("✗", "#EF4444"),
                 "belirsiz": ("?", "#8B93A1")}


def render(w: Weekly, settings: Settings, media_box: Optional[dict] = None) -> str:
    from agents.html_agent import PALETTE, TR_DAYS, TR_MONTHS, _env

    def day_label(iso: str) -> str:
        d = date.fromisoformat(iso)
        return f"{d.day} {TR_MONTHS[d.month - 1]} {TR_DAYS[d.weekday()]}"

    def span(a: str, b: str) -> str:
        x, y = date.fromisoformat(a), date.fromisoformat(b)
        left = f"{x.day}" if x.month == y.month else f"{x.day} {TR_MONTHS[x.month - 1]}"
        return f"{left} – {y.day} {TR_MONTHS[y.month - 1]} {y.year}"

    env = _env(settings)
    env.filters["day_label"] = day_label
    judged = [s for s in w.scorecard if s.outcome != "belirsiz"]
    points = sum({"gerçekleşti": 1, "kısmen": 0.5}.get(s.outcome, 0) for s in judged)
    score = f"{points:g}".replace(".", ",") + f" / {len(judged)}" if judged else ""
    return env.get_template("weekly.html").render(w=w, c=PALETTE, media_box=media_box, outcome=OUTCOME_STYLE, score=score,
                                                  week=span(w.week_start, w.week_end), next_week=span(w.next_start, w.next_end))


def prepare(settings: Settings, issue: Optional[date] = None) -> Path:
    from main import publish_media

    issue = issue or issue_date()
    out = settings.output_dir / issue.isoformat()
    out.mkdir(parents=True, exist_ok=True)
    llm.FLEX_UNTIL = datetime.combine(issue, settings.weekly_dispatch_time, tzinfo=TR_TZ) - timedelta(minutes=15)
    w = build(settings, issue)
    path = out / "weekly.json"
    path.write_text(w.model_dump_json(indent=1), encoding="utf-8")
    media = publish_media(make_audio(w, settings, out), settings, issue)
    (out / "weekly_media.json").write_text(json.dumps(asdict(media), ensure_ascii=False), encoding="utf-8")
    (out / "weekly.html").write_text(render(w, settings, _media_box(media, settings)), encoding="utf-8")
    log.info("Haftalık bülten hazır → %s", path)
    return path


def _media_box(media, settings: Settings) -> Optional[dict]:
    from agents.dispatch_agent import _fmt_duration

    if media.status != "ready":
        return None
    return {"duration": _fmt_duration(media.duration), "speed": f"{settings.voice_speed:g}x", "audio_url": media.audio_url}


# --------------------------------------------------------------------------- gönderim
def dispatch(settings: Settings, issue: Optional[date] = None, dry_run: bool = False, wait: bool = True):
    from agents import dispatch_agent as da
    from agents.video_agent import MediaResult

    issue = issue or issue_date()
    out = settings.output_dir / issue.isoformat()
    w = Weekly.model_validate_json((out / "weekly.json").read_text(encoding="utf-8"))
    media = MediaResult(**json.loads((out / "weekly_media.json").read_text(encoding="utf-8")))
    attachments = []
    if media.status == "ready" and Path(media.audio_path).exists():
        attachments.append(da.Attachment(f"haftalik-brifing-{w.date}.mp3", Path(media.audio_path).read_bytes(), "audio/mpeg"))
    email = da.OutgoingEmail(
        subject=f"Haftalık Finans Bülteni | {da.fmt_date_tr(w.date)}", html=(out / "weekly.html").read_text(encoding="utf-8"),
        text="\n".join(["Haftalık Finans Bülteni", ""] + [f"- {s}" for s in w.summary]), attachments=attachments)
    at = datetime.combine(issue, settings.weekly_dispatch_time, tzinfo=TR_TZ)
    seconds = (at - datetime.now(TR_TZ)).total_seconds()
    if wait and seconds > 0:
        log.info("Gönderim için %s bekleniyor (%.0f sn)", settings.weekly_dispatch_time.strftime("%H:%M"), seconds)
        _time.sleep(seconds)
    result = da.dispatch(email, settings, dry_run=dry_run, out_dir=out)
    (out / "weekly_report.json").write_text(json.dumps(asdict(result), ensure_ascii=False), encoding="utf-8")
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Haftalık bülten")
    ap.add_argument("--prepare", action="store_true")
    ap.add_argument("--dispatch", action="store_true")
    ap.add_argument("--no-wait", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--date", type=date.fromisoformat, default=None)
    a = ap.parse_args(argv)
    s = get_settings()
    logging.basicConfig(level=s.log_level, format="%(asctime)s %(name)-16s %(levelname)-7s %(message)s")
    if a.prepare:
        prepare(s, a.date)
    if a.dispatch:
        return 1 if dispatch(s, a.date, dry_run=a.dry_run, wait=not a.no_wait).failed else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
