"""
Sri Vaishnava Updates
A scheduled RSS-to-Discord publisher for the private
Sri Rangapaduka Srih Discord community.

Configuration is read from sources.json.
Required environment variables:
  DISCORD_BOT_TOKEN
  DISCORD_CHANNEL_ID
Optional GitHub Actions secrets:
  AZURE_TRANSLATOR_KEY, AZURE_TRANSLATOR_REGION
  GOOGLE_TRANSLATE_API_KEY
Optional environment variable:
  AZURE_TRANSLATOR_ENDPOINT (defaults to Microsoft's global endpoint)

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


def global_url_key(url: str) -> str:
    """Canonical URL key for cross-source duplicate protection."""
    try:
        parsed = urllib.parse.urlsplit((url or "").strip())
        host = (parsed.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = re.sub(r"/+", "/", parsed.path or "/").rstrip("/")
        # Ignore tracking/query parameters; retain meaningful article IDs only
        # for URLs whose path does not already identify the article.
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        meaningful = {}
        for key in ("p", "id", "article", "post"):
            if key in query and query[key]:
                meaningful[key] = query[key][0]
        canonical = f"{host}{path}"
        if not path or path == "/":
            canonical += "?" + urllib.parse.urlencode(sorted(meaningful.items()))
        return f"__story_url__::{canonical}" if host else ""
    except Exception:
        return ""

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
    return text[:3500] if text else ""



def translate_to_english(texts: list[str], api_url: str) -> list[str]:
    """Translate with official authenticated APIs first, then MyMemory fallback."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    azure_key = os.getenv("AZURE_TRANSLATOR_KEY", "").strip()
    azure_region = os.getenv("AZURE_TRANSLATOR_REGION", "").strip()
    azure_endpoint = os.getenv(
        "AZURE_TRANSLATOR_ENDPOINT",
        "https://api.cognitive.microsofttranslator.com",
    ).strip().rstrip("/")
    google_key = os.getenv("GOOGLE_TRANSLATE_API_KEY", "").strip()

    script_languages = [
        ("ta", r"[\u0B80-\u0BFF]"), ("te", r"[\u0C00-\u0C7F]"),
        ("ml", r"[\u0D00-\u0D7F]"), ("kn", r"[\u0C80-\u0CFF]"),
        ("bn", r"[\u0980-\u09FF]"), ("gu", r"[\u0A80-\u0AFF]"),
        ("pa", r"[\u0A00-\u0A7F]"), ("or", r"[\u0B00-\u0B7F]"),
        ("ur", r"[\u0600-\u06FF]"), ("hi", r"[\u0900-\u097F]"),
    ]

    def valid_english(value: str) -> str:
        value = html.unescape(str(value or "")).strip()
        return value if value and not contains_non_latin_script(value) else ""

    def azure_provider(original: str) -> str:
        if not azure_key or not azure_region:
            return ""
        query = urllib.parse.urlencode({"api-version": "3.0", "to": "en"})
        request = urllib.request.Request(
            f"{azure_endpoint}/translate?{query}",
            data=json.dumps([{"Text": original}], ensure_ascii=False).encode("utf-8"),
            headers={
                "Ocp-Apim-Subscription-Key": azure_key,
                "Ocp-Apim-Subscription-Region": azure_region,
                "Content-Type": "application/json; charset=UTF-8",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
        return valid_english(data[0]["translations"][0]["text"])

    def google_cloud_provider(original: str) -> str:
        if not google_key:
            return ""
        query = urllib.parse.urlencode({
            "key": google_key, "q": original, "target": "en", "format": "text",
        })
        request = urllib.request.Request(
            "https://translation.googleapis.com/language/translate/v2?" + query,
            headers={"User-Agent": "SriVaishnavaUpdates/1.0"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
        return valid_english(data["data"]["translations"][0]["translatedText"])

    def mymemory_provider(original: str) -> str:
        source_language = next(
            (code for code, pattern in script_languages if re.search(pattern, original)), None
        )
        if not source_language:
            return ""
        chunks = []
        remaining = original
        while remaining:
            encoded = remaining.encode("utf-8")
            if len(encoded) <= 480:
                chunk, remaining = remaining, ""
            else:
                cut = 480
                while cut > 0 and cut < len(encoded) and (encoded[cut] & 0xC0) == 0x80:
                    cut -= 1
                prefix = encoded[:cut].decode("utf-8", errors="ignore")
                split_at = max(prefix.rfind(" "), prefix.rfind("\n"))
                if split_at > 100:
                    cut = len(prefix[:split_at].encode("utf-8"))
                chunk = encoded[:cut].decode("utf-8", errors="ignore")
                remaining = encoded[cut:].decode("utf-8", errors="ignore").lstrip()
            params = urllib.parse.urlencode({
                "q": chunk, "langpair": f"{source_language}|en", "mt": "1",
            })
            request = urllib.request.Request(
                "https://api.mymemory.translated.net/get?" + params,
                headers={"User-Agent": "SriVaishnavaUpdates/1.0"},
            )
            with urllib.request.urlopen(request, timeout=7) as response:
                data = json.loads(response.read().decode("utf-8"))
            translated = data.get("responseData", {}).get("translatedText", "")
            if int(data.get("responseStatus", 200)) != 200 or not translated.strip():
                raise RuntimeError(data.get("responseDetails", "empty MyMemory translation"))
            chunks.append(html.unescape(translated))
        return valid_english(" ".join(chunks))

    translated_texts: list[str] = []
    for original in texts:
        if not original.strip() or not contains_non_latin_script(original):
            translated_texts.append(original)
            continue

        official_providers = [
            ("Azure Translator", lambda: azure_provider(original)),
            ("Google Cloud Translation", lambda: google_cloud_provider(original)),
        ]
        result = ""
        errors: list[str] = []

        # MyMemory is the no-key primary. Authenticated providers are
        # fallbacks only, avoiding repeated failures from invalid optional keys.
        configured_official = []
        if azure_key and azure_region:
            configured_official.append(official_providers[0])
        if google_key:
            configured_official.append(official_providers[1])

        try:
            result = valid_english(mymemory_provider(original))
            if result:
                print("Translation succeeded via MyMemory.")
            else:
                errors.append("MyMemory: empty/non-English response")
        except Exception as exc:
            errors.append(f"MyMemory: {exc}")
            print(f"Translation provider failed (MyMemory): {exc}")

        if not result and configured_official:
            with ThreadPoolExecutor(max_workers=len(configured_official)) as pool:
                futures = {pool.submit(call): name for name, call in configured_official}
                for future in as_completed(futures):
                    name = futures[future]
                    try:
                        candidate = valid_english(future.result())
                        if candidate:
                            result = candidate
                            print(f"Translation succeeded via {name}.")
                            for pending in futures:
                                if pending is not future:
                                    pending.cancel()
                            break
                        errors.append(f"{name}: empty/non-English response")
                    except Exception as exc:
                        detail = str(exc)
                        if isinstance(exc, urllib.error.HTTPError):
                            try:
                                detail += " — " + exc.read().decode("utf-8", errors="replace")[:300]
                            except Exception:
                                pass
                        errors.append(f"{name}: {detail}")
                        print(f"Translation provider failed ({name}): {detail}")

        if not result:
            raise RuntimeError("All translation providers failed: " + " | ".join(errors[-3:]))
        translated_texts.append(result)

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
    """Translate every non-English title or summary while preserving original text."""
    original_title = item.get("title", "")
    original_summary = item.get("summary", "")
    title_needs_translation = contains_non_latin_script(original_title)
    summary_needs_translation = bool(original_summary and contains_non_latin_script(original_summary))
    if not title_needs_translation and not summary_needs_translation:
        return
    if not api_url:
        raise RuntimeError("No translation service is configured for non-English content.")

    fields_to_translate = []
    if title_needs_translation:
        fields_to_translate.append(("title", original_title))
    if summary_needs_translation:
        fields_to_translate.append(("summary", original_summary))
    translated = translate_to_english([value for _, value in fields_to_translate], api_url)

    for (field, original), english in zip(fields_to_translate, translated):
        english = clean_text(english)
        if not english or contains_non_latin_script(english):
            raise RuntimeError(f"Translation did not produce English {field}.")
        if field == "title":
            item["original_title"] = original
        else:
            item["original_summary"] = original
        item[field] = english
    item["translation_added"] = "true"


def channel_for_source(default_channel_id: str, source: dict[str, Any]) -> str:
    """Route TTD/Tirumala updates separately when its channel secret is configured."""
    category = str(source.get("category", "")).lower()
    name = str(source.get("name", "")).lower()
    is_ttd = category in ("tirumala", "ttd") or "tirumala" in name or "ttd" in name
    dedicated = os.getenv("TTD_DISCORD_CHANNEL_ID", "").strip()
    return dedicated if is_ttd and dedicated else default_channel_id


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
    source_label = "Official" if source_type == "official" else "Community"

    description = format_announcement_text(item["title"], item.get("summary", ""))
    original_title = item.get("original_title", "")
    if original_title and original_title != item["title"]:
        original_line = f"**Original:** {original_title}"
        description = f"{original_line}\n\n{description}" if description else original_line

    fields = [
        {"name": "Source", "value": f"{source_name} · {source_label}"[:256], "inline": False}
    ]
    published = item.get("published", "").strip()
    if published:
        fields.append({"name": "Published", "value": published[:100], "inline": True})

    payload = {
        "embeds": [{
            "title": item["title"][:256],
            "url": item["link"],
            **({"description": description[:3500]} if description else {}),
            "fields": fields,
            "footer": {"text": "Śrīraṅgapādukāśrīḥ • Sri Vaishnava Updates"},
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
            path_lower = urllib.parse.urlparse(url).path.lower()
            if "cdn-cgi/l/email-protection" in path_lower or path_lower.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".pdf")):
                self.href = ""
                self.parts = []
                self.image = ""
                return
            if title and url.startswith(("http://", "https://")):
                image_url = self.image
                self.links.append({
                    "id": url, "title": title[:256], "link": url,
                    "summary": "",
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



def is_recent_item(item: dict[str, str], days: int = 0) -> bool:
    """Accept only items published today in India; reject undated and older items."""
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
    try:
        from zoneinfo import ZoneInfo
        india = ZoneInfo("Asia/Kolkata")
    except Exception:
        india = timezone(timedelta(hours=5, minutes=30))
    published_india = parsed.astimezone(india)
    now_india = datetime.now(india)
    return published_india.date() == now_india.date() and published_india <= now_india + timedelta(minutes=5)


def is_pending_fresh(entry: dict[str, Any]) -> bool:
    """Keep a pending item if published today or first discovered today in India."""
    item = entry.get("item", {})
    if is_recent_item(item):
        return True
    first_seen = str(entry.get("first_seen", "")).strip()
    if not first_seen:
        return False
    try:
        discovered = datetime.fromisoformat(first_seen.replace("Z", "+00:00"))
        if discovered.tzinfo is None:
            discovered = discovered.replace(tzinfo=timezone.utc)
        try:
            from zoneinfo import ZoneInfo
            india = ZoneInfo("Asia/Kolkata")
        except Exception:
            india = timezone(timedelta(hours=5, minutes=30))
        now_india = datetime.now(india)
        discovered_india = discovered.astimezone(india)
        return discovered_india.date() == now_india.date() and discovered_india <= now_india + timedelta(minutes=5)
    except (TypeError, ValueError, OverflowError):
        return False


def is_in_scope(item: dict[str, str], source: dict[str, Any]) -> bool:
    """
    Keep Vishnu/Sri Vaishnava worship, seva and temple-service updates.
    Verified official Vishnu-temple sources can establish the deity context;
    they still need a clear religious/temple activity in the item itself.
    """
    title = clean_text(item.get("title", "")).lower()
    summary = clean_text(item.get("summary", "")).lower()
    source_name = str(source.get("name", "")).lower()
    source_type = str(source.get("type", "")).lower()
    text = f"{title} {summary}"

    # Dedicated TTD daily statistics feed: accept only its daily pilgrim-count report.
    if source.get("content_mode") == "ttd_daily_darshan":
        report_title = (
            "total pilgrims who had darshan" in title
            or "pilgrims had darshan" in title
        )
        has_count = bool(re.search(r"\\b\\d{1,3}(?:,\\d{3})+\\b", title + " " + summary))
        return report_title and has_count

    # Explicitly excluded subjects remain excluded, even on a trusted temple source.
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

    deity_terms = (
        "vishnu", "narayana", "perumal", "venkateswara", "venkateshwara",
        "ranganatha", "ranganathar", "govinda", "krishna", "rama",
        "narasimha", "varadaraja", "devaraja", "divya desam",
        "divya desams", "azhwar", "alwar", "acharya", "vaishnava",
        "vaishnav", "sampradaya", "ahobilam", "melkote",
        "thirunarayanapuram", "namperumal", "jagannath", "jagannatha",
        "guruvayurappan", "banke bihari", "shrinathji", "padmanabha",
        "srinivasa", "balaji", "venkatachalapathi", "venkatachala",
        "malayappa", "padmavathi", "padmavati", "lakshmi narayana",
        "lakshminarayana", "hayagriva", "matsya", "kurma", "varaha",
        "vaman", "vamana", "parthasarathy", "rangamannar",
        "sampath kumara", "cheluva narayana", "yadugiri",
        "ஸ்ரீ", "பெருமாள்", "திருமால்", "நாராயண", "விஷ்ணு",
        "ரங்கநாத", "வேங்கட", "கிருஷ்ண", "ராம",
        "శ్రీ", "విష్ణు", "నారాయణ", "వేంకటేశ్వర", "రంగనాథ",
        "కృష్ణ", "రామ", "పెరుమాళ్",
    )

    # Only verified official source identities may supply the deity context.
    # Community/news publishers must identify the Vishnu deity in the story itself.
    trusted_official_source_terms = (
        "tirumala tirupati devasthanams", "ttd news",
        "srirangam ranganathaswamy temple",
        "arulmigu sri ranganathaswamy temple",
        "srirangam srimad andavan ashramam",
        "sri ahobila mutt", "simhachalam devasthanam",
        "guruvayur devaswom", "shree jagannatha temple administration",
        "udupi sri krishna", "srivilliputhur andal",
        "sri andal temple", "varadaraja perumal",
        "devarajaswamy", "sri aadhikesava perumal temple",
        "sri sarangapani temple",
        "srirangam temple — hr&ce official",
        "srirangam hr&ce — official",
    )
    trusted_official_source = (
        source_type == "official"
        and any(term in source_name for term in trusted_official_source_terms)
    )

    trusted_srirangam_source = (
        "srirangam" in source_name
        and source_type == "official"
        and any(term in source_name for term in (
            "hr&ce", "srimad andavan", "ranganathaswamy"
        ))
    )

    if not trusted_official_source and not any(term in text for term in deity_terms):
        return False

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
        "suprabhatam", "suprabhata", "tomala", "sahasranama", "arti",
        "dhwaja bandha", "patitapabana", "chakra snanam",
        "theertha mukkoti", "teertha mukkoti", "pushkarini",
        "vaikunta dwara", "vaikuntha dwara", "mukkoti",
        "adhyayanotsavam", "pagal pathu", "rapathu", "ira pathu",
        "kaisika ekadasi", "pavitrotsavam", "pavithrotsavam",
        "vasanthotsavam", "vasanta utsavam", "pushpayagam",
        "dolotsavam", "unjal seva", "sahasra deepalankara",
        "nitya aradhana", "nithya pooja", "daily pooja",
        "suprabhata seva", "tomala seva", "archana seva",
        "kalyana seva", "kalyanotsavam", "nijapada darshanam",
        "vastralankarana", "thiruppavai", "tiruppavai",
        "dhanurmasam", "dhanur masa", "margazhi", "margali",
        "brahmotsava", "rathotsava", "float festival",
        "teppam", "theppotsavam", "garuda seva", "hanumantha vahana",
        "gaja vahana", "surya prabha", "chandra prabha",
        "thirumanjanam", "abhisheka", "sahasranama parayanam",
        "vedaparayanam", "veda parayanam", "divya prabandham",
        "nammalwar", "nammazhwar", "thirumangai azhwar",
        "periyalwar", "andal", "ramanuja", "desikan",
        "manavala mamunigal", "jeeyar", "jeeyangar",
        "upanyasam", "pravachanam", "kalakshepam",
        "ஸ்ரீ", "பெருமாள்", "திருமஞ்சனம்", "உற்சவம்",
        "திருப்பாவை", "வைகுண்ட", "பகல் பத்து", "ராப்பத்து",
        "அத்யயன உற்சவம்", "கைசிக ஏகாதசி",
        "ఉత్సవం", "సేవ", "చక్రస్నానం", "వైకుంఠ ఏకాదశి",
        "తిరుప్పావై", "ధనుర్మాసం", "బ్రహ్మోత్సవం",
        "కల్యాణోత్సవం", "సుప్రభాతం", "అభిషేకం",
    )
    if trusted_srirangam_source:
        temple_activity_terms += (
            "thirunakshatram", "mangalasasanam", "samprokshanam",
            "upanyasam", "pravachan", "kalakshepam",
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
                # Dated items must be published today in India. For website
                # update pages, an undated link may still be announced when it is
                # newly discovered after the source's initial baseline. This lets
                # genuinely new page updates through without replaying old links.
                undated_new_page_item = (
                    not (item.get("published") or "").strip()
                    and bool(page_url)
                    and (not feed_url or page_fallback)
                )
                if not is_recent_item(item) and not undated_new_page_item:
                    print(f"Skipped not-today/undated item: {item['title']} | date={item.get('published', '')}")
                    seen.add(key)
                    newly_seen.append(key)
                    totals["stale_or_undated"] += 1
                    source_counts["stale"] += 1
                    continue
                if undated_new_page_item:
                    print(f"Accepting newly discovered undated page item: {item['title']}")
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
                    global_url_key(item.get("link", "")),
                }
                title_keys.discard("")
                duplicate_title = next((title_key for title_key in title_keys if title_key in seen), None)
                if duplicate_title:
                    print(f"Skipped duplicate story already announced by another source: {item['title']}")
                    seen.add(key)
                    newly_seen.append(key)
                    continue

                discord_send(token, channel_for_source(channel_id, source), source, item)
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
            if not is_pending_fresh(pending_entry):
                print(f"Pending item expired; not published/discovered today in India, discarded: {pending_item.get('title', '')}")
                continue
            prepare_english_translation(pending_item, translation_api_url)
            if contains_non_latin_script(pending_item.get("title", "")):
                raise RuntimeError("Retry did not produce an English headline.")
            if not is_in_scope(pending_item, pending_source):
                print(f"Pending item rejected by translated content policy: {pending_item.get('title', '')}")
                continue
            title_keys = {
                global_title_key(pending_item.get("title", "")),
                global_title_key(pending_item.get("original_title", "")),
                global_url_key(pending_item.get("link", "")),
            }
            title_keys.discard("")
            if any(title_key in seen for title_key in title_keys):
                print(f"Pending item skipped as duplicate: {pending_item.get('title', '')}")
                continue
            discord_send(token, channel_for_source(channel_id, pending_source), pending_source, pending_item)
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
