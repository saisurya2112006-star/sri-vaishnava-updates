"""
Sri Vaishnava Updates
A scheduled RSS-to-Discord publisher for the private
Sri Rangapaduka Srih Discord community.

Configuration is read from sources.json.
Required environment variables:
  DISCORD_BOT_TOKEN
  DISCORD_CHANNEL_ID
Optional environment variable:
  LIBRETRANSLATE_URL (public LibreTranslate-compatible endpoint; no API key)

The monitor checks configured RSS/Atom feeds and website update pages.
Website-only sources are baselined on first run to avoid reposting old links.
"""

from __future__ import annotations

import html
import email.utils
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
SOURCES_FILE = ROOT / "sources.json"
STATE_FILE = ROOT / "seen.json"
PENDING_FILE = ROOT / "pending_translations.json"
DISCORD_API = "https://discord.com/api/v10"


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{path.name} contains invalid JSON: {exc}") from exc


def global_title_key(title: str) -> str:
    """Stable cross-source key that preserves Tamil and other Unicode scripts."""
    import unicodedata

    normalized = unicodedata.normalize("NFKC", clean_text(title)).casefold()
    # Keep every Unicode letter/number; the old ASCII-only pattern erased Tamil,
    # Telugu and other non-Latin headlines, so translation variants escaped dedupe.
    normalized = " ".join(
        "".join(char if char.isalnum() else " " for char in normalized).split()
    )
    return f"__story_title__::{normalized}" if normalized else ""


def clean_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value or "")
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def fetch_url(url: str) -> bytes:
    """Fetch RSS or HTML pages with broadly compatible headers."""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "application/rss+xml, application/atom+xml, application/xml, "
                "text/xml, text/html, application/xhtml+xml, */*"
            ),
            "Accept-Language": "en-IN,en;q=0.9,ta;q=0.8,te;q=0.7",
            "Connection": "close",
        },
    )
    # Retry transient network failures and rate limits. A blocked (405/403)
    # page is not retried endlessly; its separate news-search fallback can work.
    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code not in (408, 425, 429, 500, 502, 503, 504) or attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt == 2:
                raise
        import time
        time.sleep(1.5 * (attempt + 1))
    raise last_error


def child_text(element: ET.Element, names: tuple[str, ...]) -> str:
    for child in element:
        tag = child.tag.rsplit("}", 1)[-1].lower()
        if tag in names:
            if tag == "link":
                href = child.attrib.get("href")
                if href:
                    return href.strip()
            return "".join(child.itertext()).strip()
    return ""

def extract_image_url(element: ET.Element, base_url: str) -> str:
    """Find a publisher-supplied image in common RSS/Atom media fields."""
    candidate = ""
    for node in element.iter():
        tag = node.tag.rsplit("}", 1)[-1].lower()
        if tag in ("thumbnail", "content", "enclosure"):
            media_type = node.attrib.get("type", "").lower()
            url = node.attrib.get("url", "")
            if url and (tag != "enclosure" or media_type.startswith("image/")):
                candidate = url
                if tag == "thumbnail":
                    break
        if tag in ("description", "summary", "encoded", "content"):
            markup = "".join(node.itertext())
            match = re.search(r"<img\b[^>]*?src=[\"']([^\"']+)", markup, re.I)
            if match:
                candidate = match.group(1)
                break
    if not candidate:
        return ""
    resolved = urllib.parse.urljoin(base_url, html.unescape(candidate.strip()))
    return resolved if urllib.parse.urlparse(resolved).scheme in ("http", "https") else ""


class ArticleImageParser(HTMLParser):
    """Read the main image advertised by an article page."""
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.images: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "meta":
            key = (values.get("property") or values.get("name") or "").lower()
            if key in ("og:image", "og:image:url", "twitter:image", "twitter:image:src"):
                candidate = values.get("content", "").strip()
                if candidate:
                    self.images.insert(0, candidate)
        elif tag.lower() == "img":
            candidate = (values.get("src") or values.get("data-src") or
                         values.get("data-lazy-src") or "").strip()
            if candidate:
                self.images.append(candidate)


def extract_article_image(article_url: str) -> str:
    """Fetch an article page and return its Open Graph/featured image URL."""
    request = urllib.request.Request(
        article_url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; SriVaishnavaUpdates/1.0)",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            page_url = response.geturl()
            markup = response.read(2_000_000).decode("utf-8", errors="replace")
        parser = ArticleImageParser()
        parser.feed(markup)
        for candidate in parser.images:
            resolved = urllib.parse.urljoin(page_url, html.unescape(candidate))
            if urllib.parse.urlparse(resolved).scheme in ("http", "https"):
                return resolved
    except Exception as exc:
        print(f"Could not extract article image from {article_url}: {exc}")
    return ""

def parse_feed(xml_bytes: bytes) -> list[dict[str, str]]:
    root = ET.fromstring(xml_bytes)
    items: list[dict[str, str]] = []

    # RSS: <item>; Atom: <entry>
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1].lower()
        if tag not in ("item", "entry"):
            continue

        title = child_text(element, ("title",))
        link = child_text(element, ("link",))
        if not link:
            link = child_text(element, ("guid", "id"))
        uid = child_text(element, ("guid", "id")) or link
        summary = child_text(element, ("description", "summary", "content", "encoded"))
        published = child_text(element, ("pubdate", "published", "updated", "date"))

        if title and link:
            items.append({
                "id": uid or link,
                "title": clean_text(title),
                "link": link,
                "summary": clean_text(summary),
                "published": clean_text(published),
                "image": extract_image_url(element, link),
            })

    return items


def format_announcement_text(title: str, summary: str) -> str:
    """Make compact RSS summaries readable in Discord embeds."""
    text = clean_text(summary)
    clean_title = clean_text(title)
    if clean_title and text.lower().startswith(clean_title.lower()):
        text = text[len(clean_title):].lstrip(" :-–—|")
    # Separate commonly concatenated labels found in temple/darshan reports.
    labels = (
        "Tonsures", "Hundi kanukalu", "Hundi", "Laddu sale",
        "Annaprasadam", "Ashwini Hospital", "Present Situation",
        "Waiting Compartments", "Outside line", "Approx. Darshan time",
        "Sarvadarshanam", "Total pilgrims who had darshan",
    )
    for label in labels:
        text = re.sub(rf"(?i)(?<!^)(?<!\n)\s*({re.escape(label)}\s*:?)", r"\n\n**\1**", text)
    # Add readable spacing after numeric report values when source omitted separators.
    text = re.sub(r"(?i)(\d)(Tonsures|Hundi kanukalu|Laddu sale|Annaprasadam|Ashwini Hospital)", r"\1\n\n**\2**", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:3500] if text else "Open the original source for details."



def translate_to_english(texts: list[str], api_url: str) -> list[str]:
    """Translate non-English text to English using an ordered provider fallback chain."""
    translated_texts: list[str] = []
    configured = api_url.strip().rstrip("/") if api_url else ""
    libre_endpoints = list(dict.fromkeys([
        configured,
        "https://translate.fedilab.app",
        "https://translate.cutie.dating",
        "https://translate.terraprint.co",
        "https://translate.argosopentech.com",
    ]))
    libre_endpoints = [url for url in libre_endpoints if url]

    # MyMemory needs a source-language code. These are real Unicode ranges,
    # not the literal characters "\\u..." (the previous patterns were over-escaped).
    # Google/Lingva auto-detection remains first for languages sharing scripts.
    script_languages = [
        ("ta", r"[\u0B80-\u0BFF]"),  # Tamil
        ("te", r"[\u0C00-\u0C7F]"),  # Telugu
        ("ml", r"[\u0D00-\u0D7F]"),  # Malayalam
        ("kn", r"[\u0C80-\u0CFF]"),  # Kannada
        ("bn", r"[\u0980-\u09FF]"),  # Bengali / Assamese script
        ("gu", r"[\u0A80-\u0AFF]"),  # Gujarati
        ("pa", r"[\u0A00-\u0A7F]"),  # Gurmukhi / Punjabi
        ("or", r"[\u0B00-\u0B7F]"),  # Odia
        ("ur", r"[\u0600-\u06FF]"),  # Urdu / Arabic script
        ("hi", r"[\u0900-\u097F]"),  # Devanagari (Hindi/Nepali/Marathi/Sanskrit)
    ]

    for original in texts:
        if not original.strip():
            translated_texts.append(original)
            continue

        # 1. Google Translate web endpoint (best first choice for Indian languages).
        try:
            query = urllib.parse.urlencode({
                "client": "gtx", "sl": "auto", "tl": "en", "dt": "t", "q": original,
            })
            request = urllib.request.Request(
                "https://translate.googleapis.com/translate_a/single?" + query,
                headers={"User-Agent": "Mozilla/5.0 SriVaishnavaUpdates/1.0"},
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                result = json.loads(response.read().decode("utf-8"))
            detected = str(result[2]).lower() if len(result) > 2 else ""
            if detected.startswith("en"):
                translated_texts.append(original)
                print("Translation skipped: source text is already English.")
                continue
            google_text = "".join(
                str(segment[0]) for segment in result[0]
                if isinstance(segment, list) and segment and segment[0]
            )
            if google_text.strip() and not contains_non_latin_script(google_text):
                translated_texts.append(html.unescape(google_text))
                print(f"Provider 1/4 succeeded: Google Translate (source={detected or 'auto'}).")
                continue
        except Exception as exc:
            print(f"Provider 1/4 Google Translate failed: {exc}")

        # 2. Lingva public REST API (Google-backed alternative frontend).
        try:
            lingva_url = "https://lingva.ml/api/v1/auto/en/" + urllib.parse.quote(original, safe="")
            request = urllib.request.Request(
                lingva_url, headers={"User-Agent": "SriVaishnavaUpdates/1.0"}
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                result = json.loads(response.read().decode("utf-8"))
            lingva_text = result.get("translation", "") if isinstance(result, dict) else ""
            if lingva_text.strip() and not contains_non_latin_script(lingva_text):
                translated_texts.append(html.unescape(lingva_text))
                print("Provider 2/4 succeeded: Lingva.")
                continue
        except Exception as exc:
            print(f"Provider 2/4 Lingva failed: {exc}")

        # 3. MyMemory machine-translation fallback; requests are limited to 500 bytes.
        source_language = next(
            (code for code, pattern in script_languages if re.search(pattern, original)),
            None,
        )
        if source_language:
            try:
                chunks = []
                remaining = original
                while remaining:
                    encoded = remaining.encode("utf-8")
                    if len(encoded) <= 480:
                        chunk, remaining = remaining, ""
                    else:
                        cut = 480
                        while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
                            cut -= 1
                        prefix = encoded[:cut].decode("utf-8", errors="ignore")
                        split_at = max(prefix.rfind(" "), prefix.rfind("\\n"))
                        if split_at > 100:
                            prefix = prefix[:split_at]
                            cut = len(prefix.encode("utf-8"))
                        chunk = encoded[:cut].decode("utf-8", errors="ignore")
                        remaining = encoded[cut:].decode("utf-8", errors="ignore").lstrip()
                    params = urllib.parse.urlencode({
                        "q": chunk, "langpair": f"{source_language}|en", "mt": "1",
                    })
                    request = urllib.request.Request(
                        "https://api.mymemory.translated.net/get?" + params,
                        headers={"User-Agent": "SriVaishnavaUpdates/1.0"},
                    )
                    with urllib.request.urlopen(request, timeout=15) as response:
                        data = json.loads(response.read().decode("utf-8"))
                    translated = data.get("responseData", {}).get("translatedText", "")
                    if int(data.get("responseStatus", 200)) != 200 or not translated.strip():
                        raise RuntimeError(data.get("responseDetails", "empty translation"))
                    chunks.append(html.unescape(translated))
                mymemory_text = " ".join(chunks)
                if mymemory_text.strip() and not contains_non_latin_script(mymemory_text):
                    translated_texts.append(mymemory_text)
                    print(f"Provider 3/4 succeeded: MyMemory ({source_language}->en).")
                    continue
            except Exception as exc:
                print(f"Provider 3/4 MyMemory failed: {exc}")
        else:
            print("Provider 3/4 MyMemory skipped: source script is not mapped.")

        # 4. LibreTranslate-compatible public mirrors, in the configured order.
        translated = ""
        last_error: Exception | None = None
        for base_url in libre_endpoints:
            endpoint = base_url if base_url.endswith("/translate") else base_url + "/translate"
            body = json.dumps(
                {"q": original, "source": "auto", "target": "en", "format": "text"},
                ensure_ascii=False,
            ).encode("utf-8")
            request = urllib.request.Request(
                endpoint, data=body,
                headers={"Content-Type": "application/json", "User-Agent": "SriVaishnavaUpdates/1.0"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=12) as response:
                    data = json.loads(response.read().decode("utf-8"))
                candidate = data.get("translatedText", "") if isinstance(data, dict) else ""
                if candidate and str(candidate).strip() and not contains_non_latin_script(str(candidate)):
                    translated = html.unescape(str(candidate))
                    print(f"Provider 4/4 succeeded: LibreTranslate mirror {base_url}.")
                    break
                last_error = RuntimeError(f"{base_url} returned no valid English translation")
            except Exception as exc:
                last_error = exc
                print(f"LibreTranslate mirror failed ({base_url}): {exc}")

        if translated:
            translated_texts.append(translated)
        else:
            raise RuntimeError(f"All translation providers failed; last error: {last_error}")

    return translated_texts

def contains_non_latin_script(value: str) -> bool:
    """Detect common Indian scripts and other non-Latin writing systems."""
    return bool(re.search(
        r"[\u0600-\u06FF\u0900-\u0DFF\u0E00-\u0E7F\u0F00-\u0FFF"
        r"\u1000-\u109F\u1780-\u17FF\u3040-\u30FF"
        r"\u3400-\u9FFF\uAC00-\uD7AF]",
        value or "",
    ))


def prepare_english_translation(item: dict[str, str], api_url: str) -> None:
    """Keep the source title while adding an English translation when available."""
    original_title = item.get("title", "")
    original_summary = item.get("summary", "")
    # English headlines are already suitable: do not call a translation API.
    if not contains_non_latin_script(original_title):
        return
    if not api_url:
        raise RuntimeError("No translation service is configured for a non-English headline.")
    translated = translate_to_english(
        [original_title] + ([original_summary] if original_summary and contains_non_latin_script(original_summary) else []),
        api_url,
    )
    translated_title = clean_text(translated[0])
    if not translated_title or contains_non_latin_script(translated_title):
        raise RuntimeError("Translation did not produce an English headline.")
    item["original_title"] = original_title
    item["title"] = translated_title
    item["translation_added"] = "true"
    if len(translated) > 1 and translated[1].strip():
        item["summary"] = clean_text(translated[1])


def discord_send_pending(token: str, channel_id: str, source: dict[str, Any],
                         item: dict[str, str]) -> None:
    """Notify the announcements channel that an important non-English item is awaiting translation."""
    source_name = str(source.get("name", "Sri Vaishnava source"))
    original = item.get("title", "Non-English temple update")
    payload = {
        "embeds": [{
            "title": "TRANSLATION PENDING — Temple update",
            "url": item.get("link", ""),
            "description": (
                "This update is saved and will be retried automatically. "
                "It has **not** been discarded.\n\n"
                f"**Original headline:** {original[:900]}\n\n"
                "The English announcement will be published when translation succeeds."
            ),
            "fields": [
                {"name": "Source", "value": source_name[:256], "inline": False},
                {"name": "Status", "value": "Saved for automatic translation retry", "inline": False},
            ],
            "footer": {"text": "Sri Vaishnava Updates • Translation Pending"},
        }]
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{DISCORD_API}/channels/{channel_id}/messages",
        data=body,
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": "SriVaishnavaUpdates/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        if response.status not in (200, 201):
            raise RuntimeError(f"Discord returned HTTP {response.status} for pending notice")


def discord_send(token: str, channel_id: str, source: dict[str, Any],
                 item: dict[str, str]) -> None:
    source_name = str(source.get("name", "Sri Vaishnava source"))
    source_type = str(source.get("type", "community")).lower()
    label = "Official source" if source_type == "official" else "Community source"

    description = format_announcement_text(item["title"], item.get("summary", ""))
    original_title = item.get("original_title", "")
    if original_title and original_title != item["title"]:
        description = f"**Original:** {original_title}\n\n{description}"
    published = item["published"][:100] if item["published"] else "Date not provided by source"

    payload = {
        "embeds": [{
            "title": item["title"][:256],
            "url": item["link"],
            "description": description,
            "fields": [
                {"name": "Source", "value": source_name[:256], "inline": True},
                {"name": "Source type", "value": label, "inline": True},
                {"name": "Published", "value": published, "inline": False},
            ],
            "footer": {"text": "Sri Vaishnava Updates • Śrīraṅgapādukāśrīḥ"},
            **({"image": {"url": item["image"]}} if item.get("image") else {}),
        }]
    }

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{DISCORD_API}/channels/{channel_id}/messages",
        data=body,
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": "SriVaishnavaUpdates/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            if response.status not in (200, 201):
                raise RuntimeError(f"Discord returned HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Discord API error {exc.code}: {detail}") from exc



class PageLinkParser(HTMLParser):
    """Extract visible anchor titles and URLs from an HTML page."""
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.links: list[dict[str, str]] = []
        self.href = ""
        self.parts: list[str] = []
        self.image = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            self.href = dict(attrs).get("href") or ""
            self.parts = []
        elif tag.lower() == "img" and self.href:
            src = dict(attrs).get("src") or dict(attrs).get("data-src") or ""
            if src:
                self.image = urllib.parse.urljoin(self.base_url, src)

    def handle_data(self, data: str) -> None:
        if self.href:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self.href:
            title = clean_text(" ".join(self.parts))
            url = urllib.parse.urljoin(self.base_url, self.href)
            if title and url.startswith(("http://", "https://")):
                image_url = self.image
                self.links.append({
                    "id": url, "title": title[:256], "link": url,
                    "summary": "A new item has appeared on the source updates page.",
                    "published": "",
                    "image": image_url,
                })
            self.href = ""
            self.parts = []
            self.image = ""


def parse_page(page_url: str) -> list[dict[str, str]]:
    parser = PageLinkParser(page_url)
    parser.feed(fetch_url(page_url).decode("utf-8", errors="replace"))
    host = urllib.parse.urlparse(page_url).netloc.lower()
    page_path = urllib.parse.urlparse(page_url).path.rstrip("/")
    found: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for item in parser.links:
        parsed = urllib.parse.urlparse(item["link"])
        if parsed.netloc.lower() != host or item["link"] in seen_urls:
            continue
        if parsed.path.rstrip("/") == page_path:
            continue
        if any(part in parsed.path.lower() for part in ("/wp-content/", "/tag/", "/category/")):
            continue
        seen_urls.add(item["link"])
        found.append(item)
    return found



def is_recent_item(item: dict[str, str], days: int = 30) -> bool:
    """Accept only dated items from the last 30 days; reject undated/invalid dates."""
    raw = (item.get("published") or "").strip()
    if not raw:
        return False
    parsed = None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return False
    if parsed is None:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    return now - timedelta(days=days) <= parsed.astimezone(timezone.utc) <= now + timedelta(days=1)


def is_in_scope(item: dict[str, str], source: dict[str, Any]) -> bool:
    # Dedicated TTD daily statistics feed: accept only the official daily pilgrim-count report.
    if source.get("content_mode") == "ttd_daily_darshan":
        title = clean_text(item.get("title", "")).lower()
        summary = clean_text(item.get("summary", "")).lower()
        report_title = ("total pilgrims who had darshan" in title or "pilgrims had darshan" in title)
        has_count = bool(re.search(r"\b\d{1,3}(?:,\d{3})+\b", title + " " + summary))
        return report_title and has_count
    """
    Strictly allow temple worship, deity, seva, pooja and temple-service updates.
    A source being a Vishnu temple or a Google News search is NOT enough by itself.
    """
    title = clean_text(item.get("title", "")).lower()
    summary = clean_text(item.get("summary", "")).lower()
    source_name = str(source.get("name", "")).lower()
    text = f"{title} {summary}"

    # Reject topics the user explicitly does not want, even when a temple is mentioned.
    excluded = (
        "shiva", "sivan", "nataraja", "murugan", "muruga", "subramanya",
        "ganesha", "vinayagar", "durga", "kali", "amman",
        "முருகன்", "சுப்பிரமணிய", "கந்தன்",
        "film festival", "film industry", "film screening", "cinema festival",
        "brics", "movie festival", "feature film", "short film",
        "college", "university", "school", "student", "students",
        "prize", "award", "awards", "competition", "contest",
        "academic", "scholarship", "convocation", "graduation",
        "brahmin", "brahmins", "community meeting", "community event",
        "shaiva", "shakta", "politic", "election", "political party",
        "minister", "mla", "mp ", "chief minister", "prime minister",
        "actor", "actress", "film star", "cinema", "movie", "celebrity",
        "land dispute", "land issue", "land acquisition", "land encroachment",
        "property dispute", "temple land", "court case", "legal battle",
        "litigation", "protest", "controversy", "scam", "fraud",
        "murder", "arrest", "crime", "accident", "road project",
        "politician", "party leader", "campaign", "vote",
        "offer prayers", "offers prayers", "offered prayers", "pay obeisance",
        "temple visit", "visit to the temple", "visits the temple",
        "visited the temple", "arrives at temple", "arrives at the temple",
        "actor visits", "actress visits", "politician visits",
        "janata darshan", "public grievance", "grievance redressal",
        "youth opportunities", "lucknow janata", "cm highlights",
        "chief minister highlights", "chief minister reviews",
        "chief minister inaugurates", "chief minister launches",
        "yogi adityanath", "press conference", "political rally",
    )
    if any(term in text for term in excluded):
        return False

    dedicated_source_terms = (
        "tirumala tirupati devasthanams", "ttd", "sri ranganathaswamy",
        "srirangam srimad andavan", "sri ahobila mutt", "anudinam",
        "simhachalam devasthanam", "guruvayur devaswom",
        "jagannatha temple", "jagannath temple", "udupi sri krishna",
        "banke bihari", "padmanabhaswamy", "badrinath dham",
        "shrinathji", "nathdwara", "dwaraka tirumala", "dwarkadhish",
        "ram janmabhoomi", "parthasarathy", "srivilliputhur andal",
        "sri andal temple", "varadaraja perumal", "devarajaswamy",
        "aadhikesava", "sarangapani", "srirangam temple — hr&ce official portal",
        "srirangam temple — hr&ce official public services", "dinamalar temple news — srirangam",
        "the news mill — srirangam temple reports", "ttd news — srirangam vaishnava temple relations",
    )
    is_dedicated_source = any(term in source_name for term in dedicated_source_terms)

    deity_terms = (
        "vishnu", "narayana", "perumal", "venkateswara", "venkateshwara",
        "ranganatha", "ranganathar", "govinda", "krishna", "rama",
        "narasimha", "varadaraja", "devaraja", "divya desam",
        "divya desams", "azhwar", "alwar", "acharya", "vaishnava",
        "vaishnav", "sampradaya", "ahobilam", "melkote",
        "thirunarayanapuram", "namperumal", "jagannath", "jagannatha",
        "guruvayurappan", "banke bihari", "shrinathji", "padmanabha",
        "ஸ்ரீ", "பெருமாள்", "திருமால்", "நாராயண", "விஷ்ணு",
        "ரங்கநாத", "வேங்கட", "கிருஷ்ண", "ராம",
        "శ్రీ", "విష్ణు", "నారాయణ", "వేంకటేశ్వర", "రంగనాథ",
        "కృష్ణ", "రామ", "పెరుమాళ్",
    )
    # Official Srirangam temple/ashram pages have a verified, dedicated
    # identity. They may establish the Vishnu/Sri Vaishnava context, but an
    # actual worship, seva or religious-activity keyword is still required.
    # General publishers and district/TTD news pages must name the deity in
    # the article itself.
    trusted_srirangam_source_terms = (
        "srirangam srimad andavan ashramam",
        "arulmigu sri ranganathaswamy temple, srirangam",
        "srirangam ranganathaswamy temple — official hr&ce portal",
        "srirangam temple — hr&ce official public services",
        "srirangam hr&ce — official e-ticket and festival registration",
        "srirangam hr&ce — official temple booking and service notices",
    )
    trusted_srirangam_source = any(
        term in source_name for term in trusted_srirangam_source_terms
    )
    if not trusted_srirangam_source and not any(term in text for term in deity_terms):
        return False

    # Only worship, deity appearance, temple rituals, sevas and practical temple
    # services are eligible. General affairs and unrelated news are excluded.
    temple_activity_terms = (
        "seva", "seva booking", "darshan", "darshana", "pooja", "puja",
        "archana", "abhishekam", "alankaram", "alankara", "adorned",
        "decoration", "ornament", "procession", "utsavam", "utsav",
        "brahmotsavam", "kalyanotsavam", "teppotsavam", "rathotsavam",
        "vaikunta", "vaikuntha", "ekadasi", "ekadashi", "festival",
        "worship", "ritual", "prayer", "prasadam", "prasad",
        "annadanam", "nitya kainkaryam", "kainkaryam", "temple timings",
        "darshan timings", "temple opens", "temple closed", "sanctum",
        "sanctuary", "moolavar", "utsavar", "deity", "idol",
        "namperumal", "thirumanjanam", "mangala harathi", "aarti",
        "suprabhatam", "suprabhata", "tomala", "sahasranama", "aarti", "arti", "dhwaja bandha", "patitapabana",
        "ஸ்ரீ", "பெருமாள்", "திரుమஞ்சனம்", "ఉత్సవం", "సేవ",
    )
    if trusted_srirangam_source:
        # These Sri Vaishnava observance terms apply only to official
        # Srirangam/Andavan pages, never to broad news publishers.
        temple_activity_terms += (
            "thirunakshatram", "mangalasasanam", "samprokshanam",
            "thirumanjanam", "upanyasam", "pravachan", "kalakshepam",
            "acharya aradhanai", "acharya aradhana",
        )
    return any(term in text for term in temple_activity_terms)

def main() -> int:
    token = os.getenv("DISCORD_BOT_TOKEN")
    channel_id = os.getenv("DISCORD_CHANNEL_ID")
    translation_api_url = os.getenv(
        "LIBRETRANSLATE_URL", "https://translate.mentality.rip"
    ).strip()
    print("Automatic English translation: enabled; fallback coverage includes Tamil, Telugu, Malayalam, Kannada, Hindi/Devanagari, Bengali/Assamese, Gujarati, Punjabi, Odia and Urdu.")
    if not token or not channel_id:
        print("Missing DISCORD_BOT_TOKEN or DISCORD_CHANNEL_ID secret.", file=sys.stderr)
        return 2

    config = read_json(SOURCES_FILE, {"sources": []})
    sources = config.get("sources", [])
    if not isinstance(sources, list):
        raise RuntimeError("sources.json must contain a 'sources' list.")

    state = read_json(STATE_FILE, {"seen": []})
    pending_data = read_json(PENDING_FILE, {"items": []})
    pending_queue: list[dict[str, Any]] = list(pending_data.get("items", []))
    pending_at_start = list(pending_queue)
    seen = set(state.get("seen", []))
    newly_seen: list[str] = []
    posted = 0
    checked_ok = 0
    checked_empty = 0
    failed = 0
    totals = {
        "items_found": 0,
        "already_seen": 0,
        "baseline_saved": 0,
        "stale_or_undated": 0,
        "scope_filtered": 0,
        "eligible_new": 0,
        "deferred_by_source_limit": 0,
    }

    for source in sources:
        if not source.get("enabled", True):
            continue
        feed_url = source.get("feed_url")
        page_url = source.get("page_url")
        if not feed_url and not page_url:
            print(f"Skipping {source.get('name', 'unnamed source')}: no feed_url or page_url configured.")
            continue

        try:
            source_key = str(source.get("name", page_url or feed_url))
            page_fallback = False
            if feed_url:
                try:
                    entries = parse_feed(fetch_url(feed_url))
                    print(f"RSS/Atom feed OK for {source_key}: {len(entries)} items.")
                    if not entries and page_url:
                        print(f"RSS feed is empty for {source_key}; checking its webpage.")
                        page_fallback = True
                        entries = parse_page(page_url)
                except Exception as feed_exc:
                    print(f"Feed unavailable for {source_key}: {feed_exc}; trying webpage fallback.")
                    if not page_url:
                        raise
                    page_fallback = True
                    entries = parse_page(page_url)
            else:
                entries = parse_page(page_url)
            baseline_key = f"__baseline__::{source_key}"
            print(f"Checked {source_key}: found {len(entries)} items.")
            totals["items_found"] += len(entries)
            checked_ok += 1
            if not entries:
                checked_empty += 1
            if (source.get("baseline_on_first_run") and baseline_key not in seen) or (page_url and not feed_url and baseline_key not in seen):
                baseline_items = 0
                for item in entries:
                    key = f"{source_key}::{item['id']}"
                    seen.add(key)
                    newly_seen.append(key)
                    baseline_items += 1
                seen.add(baseline_key)
                newly_seen.append(baseline_key)
                totals["baseline_saved"] += baseline_items
                print(f"Baseline saved for {source_key}: {baseline_items} existing links; no old items posted.")
                continue
            # Keep ordinary sources to five posts; the TTD daily-statistics feed
            # publishes only its newest unseen report per run.
            unseen_items = [item for item in entries if f"{source_key}::{item['id']}" not in seen]
            totals["already_seen"] += len(entries) - len(unseen_items)
            is_ttd_daily = source.get("content_mode") == "ttd_daily_darshan"
            source_limit = 1 if is_ttd_daily else 5
            totals["deferred_by_source_limit"] += max(0, len(unseen_items) - source_limit)
            source_counts = {"posted": 0, "stale": 0, "filtered": 0}
            if is_ttd_daily:
                def ttd_publish_time(entry: dict[str, str]) -> datetime:
                    raw_date = (entry.get("published") or "").strip()
                    try:
                        parsed_date = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                    except ValueError:
                        try:
                            parsed_date = email.utils.parsedate_to_datetime(raw_date)
                        except (TypeError, ValueError, OverflowError):
                            return datetime.min.replace(tzinfo=timezone.utc)
                    if parsed_date.tzinfo is None:
                        parsed_date = parsed_date.replace(tzinfo=timezone.utc)
                    return parsed_date.astimezone(timezone.utc)
                unseen_items.sort(key=ttd_publish_time, reverse=True)
                selected_items = unseen_items[:source_limit]
            else:
                selected_items = list(reversed(unseen_items[-source_limit:]))
            for item in selected_items:
                key = f"{source.get('name', feed_url)}::{item['id']}"
                if key in seen:
                    continue
                # Website-only pages often expose new links without a date.
                # Their existing links are baselined on the first run; only newly
                # discovered links are considered, and are labelled undated in Discord.
                undated_new_page_item = (
                    not item.get("published")
                    and bool(page_url)
                    and (not feed_url or page_fallback)
                )
                freshness_days = 1 if source.get("content_mode") == "ttd_daily_darshan" else 30
                if not is_recent_item(item, days=freshness_days) and not undated_new_page_item:
                    print(f"Skipped stale/undated item (older than {freshness_days} days or no valid date): {item['title']} | date={item.get('published', '')}")
                    seen.add(key)
                    newly_seen.append(key)
                    totals["stale_or_undated"] += 1
                    source_counts["stale"] += 1
                    continue
                totals["eligible_new"] += 1
                # Google News RSS often supplies its own generic logo instead of
                # the publisher's photograph. For aggregator-backed items, always
                # inspect the original article page and prefer its Open Graph image.
                is_google_news_backup = (
                    "news.google.com" in str(feed_url or "").lower()
                    or "google news backup" in source_key.lower()
                    or "google news rss" in source_key.lower()
                )
                if is_google_news_backup:
                    publisher_image = extract_article_image(item["link"])
                    if publisher_image:
                        item["image"] = publisher_image
                        print(f"Publisher article image found for: {item['title']}")
                    else:
                        # Do not show Google's generic logo as if it were the article photo.
                        item["image"] = ""
                        print(f"No publisher article image found for: {item['title']}")
                elif not item.get("image"):
                    item["image"] = extract_article_image(item["link"])
                if translation_api_url:
                    try:
                        prepare_english_translation(item, translation_api_url)
                        if item.get("translation_added") == "true":
                            print(f"Translated headline to English: {item['title']}")
                    except Exception as translation_error:
                        if contains_non_latin_script(item.get("title", "")):
                            print(f"Translation failed; saving item for retry: {translation_error}")
                            pending_entry = {
                                "key": key,
                                "source": source,
                                "item": item,
                                "first_seen": datetime.now(timezone.utc).isoformat(),
                                "notice_sent": False,
                            }
                            pending_queue.append(pending_entry)
                            print("Item saved silently; it will be retried until English translation succeeds.")
                            seen.add(key)
                            newly_seen.append(key)
                            continue
                        print(f"Translation unavailable for optional summary; continuing with English headline: {translation_error}")

                # Apply topic filtering only after translation, so Tamil/Telugu
                # political or unrelated stories are not misclassified by script.
                if not is_in_scope(item, source):
                    print(f"Filtered out as not clearly Vishnu/Sri Vaishnava after translation: {item['title']}")
                    seen.add(key)
                    newly_seen.append(key)
                    totals["scope_filtered"] += 1
                    source_counts["filtered"] += 1
                    continue

                # Cross-source duplicate protection: compare the translated headline
                # and the original headline, so mirrors of the same story are skipped.
                title_keys = {
                    global_title_key(item.get("title", "")),
                    global_title_key(item.get("original_title", "")),
                }
                title_keys.discard("")
                duplicate_title = next((title_key for title_key in title_keys if title_key in seen), None)
                if duplicate_title:
                    print(f"Skipped duplicate story already announced by another source: {item['title']}")
                    seen.add(key)
                    newly_seen.append(key)
                    continue

                discord_send(token, channel_id, source, item)
                seen.add(key)
                newly_seen.append(key)
                for title_key in title_keys:
                    seen.add(title_key)
                    newly_seen.append(title_key)
                posted += 1
                source_counts["posted"] += 1
                print(f"Posted: {item['title']} ({source.get('name', feed_url)})")
            if unseen_items:
                print(
                    f"Item breakdown — {source_key}: "
                    f"{len(unseen_items)} unseen; "
                    f"{source_counts['posted']} posted; "
                    f"{source_counts['stale']} stale/undated; "
                    f"{source_counts['filtered']} out of scope; "
                    f"{max(0, len(unseen_items) - 5)} deferred by 5-item limit."
                )
        except Exception as exc:
            failed += 1
            print(f"Source failed ({source.get('name', feed_url)}): {exc}", file=sys.stderr)

    # Retry previously saved non-English items on every scheduled run.
    still_pending: list[dict[str, Any]] = list(pending_queue[len(pending_at_start):])
    for pending_entry in pending_at_start:
        pending_item = dict(pending_entry.get("item", {}))
        pending_source = dict(pending_entry.get("source", {}))
        pending_key = str(pending_entry.get("key", ""))
        try:
            prepare_english_translation(pending_item, translation_api_url)
            if contains_non_latin_script(pending_item.get("title", "")):
                raise RuntimeError("Retry did not produce an English headline.")
            if not is_in_scope(pending_item, pending_source):
                print(f"Pending item rejected by translated content policy: {pending_item.get('title', '')}")
                continue
            title_keys = {
                global_title_key(pending_item.get("title", "")),
                global_title_key(pending_item.get("original_title", "")),
            }
            title_keys.discard("")
            if any(title_key in seen for title_key in title_keys):
                print(f"Pending item skipped as duplicate: {pending_item.get('title', '')}")
                continue
            discord_send(token, channel_id, pending_source, pending_item)
            if pending_key:
                seen.add(pending_key)
                newly_seen.append(pending_key)
            for title_key in title_keys:
                seen.add(title_key)
                newly_seen.append(title_key)
            posted += 1
            print(f"Published previously pending item in English: {pending_item.get('title', '')}")
        except Exception as retry_error:
            pending_entry["item"] = pending_item
            pending_entry["last_error"] = str(retry_error)[:500]
            still_pending.append(pending_entry)
            print(f"Translation still pending; retained for next run: {retry_error}")

    pending_data["items"] = still_pending
    PENDING_FILE.write_text(
        json.dumps(pending_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Keep a bounded history to prevent the state file growing forever.
    history = list(state.get("seen", [])) + newly_seen
    state["seen"] = list(dict.fromkeys(history))[-5000:]
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Source health: {checked_ok} checked, {checked_empty} empty, {failed} failed.")
    print(
        "ITEM TOTALS: "
        f"{totals['items_found']} found; "
        f"{totals['already_seen']} already seen; "
        f"{totals['baseline_saved']} baselined on first run; "
        f"{totals['stale_or_undated']} stale/undated; "
        f"{totals['scope_filtered']} out of Vishnu/Sri Vaishnava scope; "
        f"{totals['eligible_new']} eligible new items; "
        f"{totals['deferred_by_source_limit']} deferred by per-source limit; "
        f"{posted} successfully posted."
    )
    print(f"Finished. New posts sent: {posted}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
