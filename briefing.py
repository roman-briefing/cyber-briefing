"""
Cybersecurity-Morgenbriefing als Podcast.

Holt die Meldungen vom Vortag aus Presse-Feeds, laesst Claude einen deutschen
Sprechtext schreiben, vertont ihn mit einer kostenlosen Microsoft-Stimme
und aktualisiert den Podcast-Feed im Ordner docs/.
"""

import asyncio
import calendar
import html
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import anthropic
import edge_tts
import feedparser

# ---------------------------------------------------------------------------
# Einstellungen (koennen ueber Umgebungsvariablen geaendert werden)
# ---------------------------------------------------------------------------
TZ = ZoneInfo("Europe/Berlin")
MODEL = os.environ.get("MODEL", "claude-sonnet-5-5")
VOICE = os.environ.get("VOICE", "de-DE-ConradNeural")  # oder de-DE-KatjaNeural
TARGET_WORDS = int(os.environ.get("TARGET_WORDS", "1300"))  # ca. 10 Minuten
KEEP_EPISODES = int(os.environ.get("KEEP_EPISODES", "14"))
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
PODCAST_TITLE = os.environ.get("PODCAST_TITLE", "Cyber-Morgenbriefing")

DOCS = Path("docs")
EPISODES_DIR = DOCS / "episodes"
INDEX_FILE = DOCS / "episodes.json"
FEED_FILE = DOCS / "feed.xml"


def gnews(query: str, lang: str = "de") -> str:
    """Google-News-Suche als RSS-Feed (allgemeine Presse)."""
    q = quote_plus(f"{query} when:2d")
    if lang == "de":
        return f"https://news.google.com/rss/search?q={q}&hl=de&gl=DE&ceid=DE:de"
    if lang == "uk":
        return f"https://news.google.com/rss/search?q={q}&hl=en-GB&gl=GB&ceid=GB:en"
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


# Nur Presse, Behoerden und Fachmedien - keine Foren, keine Blogs einzelner Personen.
FEEDS = {
    # Deutschland
    "heise Security": "https://www.heise.de/security/rss/news-atom.xml",
    "Golem Security": "https://rss.golem.de/rss.php?tp=sec&feed=RSS2.0",
    "BSI": "https://www.bsi.bund.de/SiteGlobals/Functions/RSSFeed/RSSNewsfeed/RSSNewsfeed.xml",
    # International / USA
    "BleepingComputer": "https://www.bleepingcomputer.com/feed/",
    "SecurityWeek": "https://www.securityweek.com/feed/",
    "The Record": "https://therecord.media/feed",
    "The Hacker News": "https://feeds.feedburner.com/TheHackersNews",
    "Dark Reading": "https://www.darkreading.com/rss.xml",
    "CISA News": "https://www.cisa.gov/news.xml",
    # Allgemeine Presse ueber Google News
    "Presse DE: Angriffe": gnews('Cyberangriff OR Hackerangriff OR Datenleck OR Ransomware'),
    "Presse DE: Gesetze": gnews('NIS2 OR KRITIS OR "Cyber Resilience Act" OR Cybersicherheit Gesetz OR BSI-Gesetz'),
    "Presse DE: Landespolitik": gnews('IT-Sicherheit Landtag OR Landesregierung OR Innenministerium Cyber'),
    "Presse EU: Regulierung": gnews('EU cybersecurity regulation OR ENISA OR "Cyber Solidarity Act" OR "Cyber Resilience Act"', "uk"),
    "Presse Europa: Angriffe": gnews('cyberattack Europe OR ransomware Europe', "uk"),
    "Presse USA: Angriffe": gnews('cyberattack OR ransomware OR "data breach"', "us"),
    "Presse USA: Politik": gnews('cybersecurity legislation OR CISA OR "cyber executive order"', "us"),
    "Presse: Uebernahmen": gnews('cybersecurity acquisition OR acquires OR merger OR funding round', "us"),
    "Presse: Messen": gnews('cybersecurity conference OR it-sa OR "RSA Conference" OR "Black Hat" OR "Munich Cyber Security Conference"', "us"),
}

MAX_PER_FEED = 25
MAX_ITEMS = 180


def clean(text: str, limit: int = 400) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    return text[:limit]


def entry_time(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        value = entry.get(key)
        if value:
            return datetime.fromtimestamp(calendar.timegm(value), tz=timezone.utc)
    return None


def collect(start: datetime, end: datetime) -> list[dict]:
    items, seen = [], set()
    for name, url in FEEDS.items():
        try:
            feed = feedparser.parse(url, agent="Mozilla/5.0 (cyber-briefing)")
        except Exception as exc:  # ein kaputter Feed soll den Lauf nicht stoppen
            print(f"! {name}: {exc}")
            continue
        count = 0
        for e in feed.entries:
            ts = entry_time(e)
            if not ts or not (start <= ts < end):
                continue
            title = clean(e.get("title", ""), 200)
            key = re.sub(r"\W+", "", title.lower())[:80]
            if not title or key in seen:
                continue
            seen.add(key)
            items.append({
                "quelle": name,
                "zeit": ts.astimezone(TZ).strftime("%d.%m. %H:%M"),
                "titel": title,
                "inhalt": clean(e.get("summary", "")),
                "link": e.get("link", ""),
            })
            count += 1
            if count >= MAX_PER_FEED:
                break
        print(f"{name}: {count} Meldungen")
    return items[:MAX_ITEMS]


MONATE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli",
          "August", "September", "Oktober", "November", "Dezember"]
TAGE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def de_date(d: datetime) -> str:
    return f"{TAGE[d.weekday()]}, {d.day}. {MONATE[d.month - 1]} {d.year}"


SYSTEM = f"""Du bist Redakteur eines deutschsprachigen Audio-Briefings zur Cybersicherheit
für einen Fachmann aus der Branche. Du bekommst eine Liste von Presse-Meldungen des Vortags.

Aufgabe: Schreibe daraus einen Sprechtext mit etwa {TARGET_WORDS} Wörtern (rund zehn Minuten).

Inhalt und Auswahl:
- Nutze nur die gelieferten Meldungen, erfinde nichts dazu.
- Ignoriere Meinungsbeiträge, Kommentare, Werbung, Webinare und reine Produktankündigungen.
- Fasse Meldungen zum selben Ereignis zusammen.
- Gewichte nach Relevanz für Unternehmen und Behörden in Deutschland.

Gliederung, in dieser Reihenfolge:
1. Kurze Begrüßung mit Datum und die drei wichtigsten Punkte in je einem Satz.
2. Gesetze und Regulierung: deutsche Bundes- und Landesgesetze, EU-Regulierung (z. B. NIS2, Cyber Resilience Act, DORA).
3. Vorfälle und Angriffe: zuerst USA, dann Europa, dann weltweit.
4. Branche: Trends, Messen und Konferenzen, Übernahmen und Finanzierungen.
5. Kurzer Abschluss in einem Satz.
Lass einen Abschnitt weg, wenn es dazu nichts gibt, und sage das in einem Satz.

Stil für das Hören:
- Reiner Fließtext, kein Markdown, keine Aufzählungszeichen, keine Links, keine Emojis.
- Kurze Sätze, klare Übergänge zwischen den Abschnitten.
- Nenne bei jeder Meldung kurz die Quelle, z. B. "laut heise".
- Englische Fachbegriffe sind erlaubt, Abkürzungen beim ersten Mal kurz erklären.
- Zahlen so schreiben, wie man sie spricht, z. B. "rund zwei Millionen" statt "2.000.000".
"""


def write_script(items: list[dict], day: datetime) -> str:
    client = anthropic.Anthropic()
    payload = json.dumps(items, ensure_ascii=False, indent=0)
    messages = [{
        "role": "user",
        "content": f"Datum des Briefings: {de_date(day + timedelta(days=1))}\n"
                   f"Meldungen vom {de_date(day)} ({len(items)} Stück):\n\n{payload}\n\n"
                   f"Schreibe jetzt den vollständigen Sprechtext mit etwa {TARGET_WORDS} Wörtern. "
                   f"Antworte ausschließlich mit dem Sprechtext selbst, ohne Vorbemerkung und ohne Rückfrage.",
    }]
    best = ""
    for attempt in range(1, 4):
        msg = client.messages.create(
            model=MODEL,
            max_tokens=8000,
            system=SYSTEM,
            messages=messages,
        )
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
        words = len(text.split())
        print(f"Versuch {attempt}: Claude stop_reason: {msg.stop_reason}, {words} Wörter")
        print(f"  Textanfang: {text[:300]!r}")
        if words > len(best.split()):
            best = text
        if words >= TARGET_WORDS * 0.6:
            return text
        # Zu kurz: Claude ausdruecklich um den vollstaendigen Text bitten
        messages = messages[:1] + [
            {"role": "assistant", "content": text or "(leer)"},
            {"role": "user", "content": f"Das sind nur {words} Wörter. Bitte schreibe jetzt den "
                                        f"kompletten Sprechtext mit etwa {TARGET_WORDS} Wörtern "
                                        f"aus den gelieferten Meldungen, nur den Text selbst."},
        ]
    if len(best.split()) < 300:
        sys.exit("Sprechtext bleibt zu kurz - siehe Textanfang im Protokoll.")
    return best


def split_text(text: str, max_chars: int = 1200) -> list[str]:
    """Teilt den Text an Absatz- und Satzgrenzen in kleine Stuecke."""
    sentences = re.split(r"(?<=[.!?])\s+", re.sub(r"\s*\n+\s*", " \n", text).strip())
    chunks, current = [], ""
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if current and len(current) + len(s) + 1 > max_chars:
            chunks.append(current)
            current = s
        else:
            current = f"{current} {s}".strip()
    if current:
        chunks.append(current)
    return chunks


async def speak_chunk(text: str, attempts: int = 4) -> bytes:
    """Vertont ein Stueck; wiederholt bei Abbruch der Verbindung."""
    for attempt in range(1, attempts + 1):
        try:
            audio = bytearray()
            async for part in edge_tts.Communicate(text, VOICE).stream():
                if part["type"] == "audio":
                    audio.extend(part["data"])
            # grobe Plausibilitaet: ca. 2 KB Audio pro 10 Zeichen Text
            if len(audio) >= len(text) * 100:
                return bytes(audio)
            print(f"! Stueck zu kurz ({len(audio)} Bytes), Versuch {attempt}")
        except Exception as exc:
            print(f"! Sprachausgabe-Fehler, Versuch {attempt}: {exc}")
        await asyncio.sleep(3 * attempt)
    raise RuntimeError("Sprachausgabe mehrfach fehlgeschlagen.")


async def speak(text: str, path: Path) -> None:
    chunks = split_text(text)
    print(f"Sprachausgabe in {len(chunks)} Stuecken")
    audio = bytearray()
    for i, chunk in enumerate(chunks, 1):
        audio.extend(await speak_chunk(chunk))
        print(f"  Stueck {i}/{len(chunks)} fertig")
    path.write_bytes(bytes(audio))
    # 48 kbit/s MP3 = 6 KB pro Sekunde
    print(f"Geschaetzte Laenge: {len(audio) / 6000 / 60:.1f} Minuten")


def x(text: str) -> str:
    return html.escape(text, quote=True)


def build_feed(episodes: list[dict]) -> str:
    items = []
    for ep in episodes:
        items.append(f"""    <item>
      <title>{x(ep['title'])}</title>
      <description>{x(ep['description'])}</description>
      <pubDate>{ep['pubDate']}</pubDate>
      <guid isPermaLink="false">{x(ep['guid'])}</guid>
      <enclosure url="{x(ep['url'])}" length="{ep['bytes']}" type="audio/mpeg"/>
      <itunes:explicit>false</itunes:explicit>
    </item>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>{x(PODCAST_TITLE)}</title>
    <link>{x(BASE_URL)}</link>
    <language>de-de</language>
    <description>Tägliches Cybersecurity-Briefing mit den Meldungen vom Vortag.</description>
    <itunes:author>Cyber-Morgenbriefing</itunes:author>
    <itunes:block>Yes</itunes:block>
    <itunes:explicit>false</itunes:explicit>
    <itunes:category text="Technology"/>
{chr(10).join(items)}
  </channel>
</rss>
"""


def main() -> None:
    if not BASE_URL:
        sys.exit("BASE_URL fehlt.")
    now = datetime.now(TZ)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)

    items = collect(yesterday.astimezone(timezone.utc), today.astimezone(timezone.utc))
    print(f"Gesamt: {len(items)} Meldungen")
    if len(items) < 5:
        sys.exit("Zu wenige Meldungen gefunden - bitte Feeds prüfen.")

    script = write_script(items, yesterday)
    words = len(script.split())
    print(f"Sprechtext: {words} Wörter")

    EPISODES_DIR.mkdir(parents=True, exist_ok=True)
    # Jeder Lauf bekommt eine eigene Kennung, damit Podcast-Apps auch
    # einen zweiten Lauf am selben Tag als neue Folge erkennen.
    stem = now.strftime("%Y-%m-%d-%H%M")
    mp3 = EPISODES_DIR / f"{stem}.mp3"
    (EPISODES_DIR / f"{stem}.txt").write_text(script, encoding="utf-8")
    asyncio.run(speak(script, mp3))

    episodes = json.loads(INDEX_FILE.read_text("utf-8")) if INDEX_FILE.exists() else []
    # Fruehere Laeufe vom selben Tag ersetzen
    day_prefix = today.strftime("%Y-%m-%d")
    for e in [e for e in episodes if e["guid"].startswith(day_prefix)]:
        for ext in (".mp3", ".txt"):
            (EPISODES_DIR / f"{e['guid']}{ext}").unlink(missing_ok=True)
    episodes = [e for e in episodes if not e["guid"].startswith(day_prefix)]
    episodes.insert(0, {
        "guid": stem,
        "title": f"Briefing {today.strftime('%d.%m.%Y')} ({now.strftime('%H:%M')}) – Meldungen vom {yesterday.strftime('%d.%m.')}",
        "description": script[:3500],
        "pubDate": format_datetime(now),
        "url": f"{BASE_URL}/episodes/{stem}.mp3",
        "bytes": mp3.stat().st_size,
    })

    # Alte Folgen entfernen, damit das Repository klein bleibt
    for old in episodes[KEEP_EPISODES:]:
        for ext in (".mp3", ".txt"):
            (EPISODES_DIR / f"{old['guid']}{ext}").unlink(missing_ok=True)
    episodes = episodes[:KEEP_EPISODES]

    INDEX_FILE.write_text(json.dumps(episodes, ensure_ascii=False, indent=2), encoding="utf-8")
    FEED_FILE.write_text(build_feed(episodes), encoding="utf-8")
    (DOCS / ".nojekyll").touch()
    print(f"Fertig: {mp3} ({mp3.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
