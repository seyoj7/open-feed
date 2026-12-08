# Read permitted Instagram pages and turn their content into plain dictionaries.
# Posts use visible page elements; reels can also use JSON embedded in the page.
# All media URLs are checked before they are returned for downloading.

import json
import math
import re
from collections.abc import Iterable
from datetime import datetime, timezone
from itertools import chain
from operator import itemgetter
from xml.etree import ElementTree
from urllib.parse import urlsplit

from playwright.async_api import TimeoutError as BrowserTimeout

from services.browser import BrowserService, LOGIN_BLOCKED_PATHS


# Return the canonical URL, post shortcode, and route (p or reel).
def normalize_url(url: str) -> tuple[str, str, str]:
    match = None
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname in {
            "instagram.com",
            "www.instagram.com",
        }:
            match = re.fullmatch(
                r"/(p|reel|reels)/([A-Za-z0-9_-]{1,64})/?", parsed.path
            )
    except ValueError:
        pass
    if not match:
        raise ValueError(
            "Use an HTTPS Instagram /p/SHORTCODE/ or /reel/SHORTCODE/ URL."
        ) from None
    route, shortcode = match.groups()
    route = "reel" if route == "reels" else route
    return f"https://www.instagram.com/{route}/{shortcode}/", shortcode, route


# Allow only HTTPS media hosted on Instagram's supported CDN domains.
def media_url_allowed(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = parsed.hostname or ""
    return parsed.scheme == "https" and any(
        host == domain or host.endswith("." + domain)
        for domain in ("cdninstagram.com", "fbcdn.net")
    )


# JavaScript run by page.evaluate() inside the browser. It reads visible post
# elements and standard metadata without calling private API endpoints.
EXTRACT_PAGE = r"""() => {
    const meta = key => document.querySelector(`meta[property="${key}"]`)?.content || '';
    const scope = document.querySelector('article') || document.querySelector('main');
    const visible = el => el.getClientRects().length > 0;
    const currentPost = location.pathname.match(/^\/(?:p|reel|reels)\/([^/]+)/);
    const belongsToPost = el => {
        const link = el.closest('a[href]');
        if (!link) return true;
        const linkedPost = new URL(link.href, location.href).pathname.match(/^\/(?:p|reel|reels)\/([^/]+)/);
        return !linkedPost || (currentPost && linkedPost[1] === currentPost[1]);
    };
    const media = [];
    if (scope) {
        for (const video of scope.querySelectorAll('video')) {
            if (visible(video) && belongsToPost(video)) media.push({kind: 'video',
                url: video.currentSrc || video.src || video.querySelector('source')?.src || '',
                thumbnail: video.poster || null});
        }
        for (const img of scope.querySelectorAll('img')) {
            const box = img.getBoundingClientRect();
            if (visible(img) && belongsToPost(img) && !img.closest('header')
                && img.naturalWidth >= 200 && img.naturalHeight >= 200
                && box.width >= 200 && box.height >= 120)
                media.push({kind: 'image', url: img.currentSrc || img.src,
                    thumbnail: null});
        }
    }
    const video = meta('og:video:secure_url') || meta('og:video');
    const image = meta('og:image');
    if (video) media.push({kind: 'video', url: video, thumbnail: image || null});
    if (!media.length && image)
        media.push({kind: 'image', url: image, thumbnail: null});
    return {caption: scope?.querySelector('h1')?.textContent?.trim() || '',
        description: meta('og:description'), media,
        published_at: scope?.querySelector('time')?.dateTime || null,
        author: meta('instapp:owner_user_name') || null};
}"""


# Clean a page snapshot and build the result saved by OpenFeed.
def build_content(snapshot: dict, url: str, shortcode: str, route: str) -> dict:
    caption = snapshot.get("caption") or ""
    if not caption:
        description = snapshot.get("description") or ""
        quoted = re.search(r':\s*["“]([\s\S]*)["”]\s*$', description)
        caption = quoted.group(1) if quoted else description
    media = []
    seen = set()
    for item in snapshot.get("media", []):
        kind = item.get("kind")
        if kind not in {"image", "video"}:
            continue
        source = item.get("url", "")
        if not media_url_allowed(source):
            continue

        parsed_source = urlsplit(source)
        identity = (kind, parsed_source.hostname, parsed_source.path)
        if identity in seen:
            continue
        seen.add(identity)
        thumbnail = item.get("thumbnail")
        cleaned_item = {
            "kind": kind,
            "url": source,
            "thumbnail": (
                thumbnail if thumbnail and media_url_allowed(thumbnail) else None
            ),
        }
        if kind == "video":
            if "duration" in item:
                cleaned_item["duration"] = item["duration"]
            audio_url = item.get("audio_url")
            if audio_url and media_url_allowed(audio_url):
                cleaned_item["audio_url"] = audio_url
        media.append(cleaned_item)
    if not caption and not media:
        raise RuntimeError(
            "No accessible post content found. The post may be unavailable or the page layout changed."
        )
    return {
        "id": f"instagram:{shortcode}",
        "url": url,
        "type": "reel" if route == "reel" else "post",
        "author": snapshot.get("author"),
        "caption": caption,
        "published_at": snapshot.get("published_at"),
        "media": media,
        "warnings": (
            []
            if media
            else ["No supported media URL found; only text metadata was retrieved."]
        ),
    }


# Treat missing, nonnumeric, and infinite page values as zero.
def _number(value) -> float:
    if not isinstance(value, (int, float)):
        return 0
    try:
        number = float(value)
        return number if math.isfinite(number) else 0
    except OverflowError:
        return 0


# Choose the largest video up to 720 × 1280, or the smallest available.
def _best_video(versions: Iterable[dict]) -> dict | None:
    smallest = None
    smallest_area = 0
    modest = None
    modest_area = 0
    for item in versions:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        width = _number(item.get("width"))
        height = _number(item.get("height"))
        area = width * height

        # Keep the first smallest video, matching the original stable sort.
        if smallest is None or area < smallest_area:
            smallest, smallest_area = item, area
        # For videos within the size limit, the last equal-sized video wins.
        if width <= 720 and height <= 1280 and (modest is None or area >= modest_area):
            modest, modest_area = item, area
    return modest if modest is not None else smallest


# Remove an optional XML namespace from a tag name.
def _xml_tag(element) -> str:
    return element.tag.rsplit("}", 1)[-1]


# Read complete video/audio files from DASH XML, a playback description.
# Protected, live, and segmented playback are deliberately unsupported.
def _dash_sources(manifest: str) -> tuple[list[dict], list[dict], float | None]:
    if not manifest or len(manifest) > 2_000_000:
        return [], [], None
    upper_manifest = manifest.upper()
    if "<!DOCTYPE" in upper_manifest or "<!ENTITY" in upper_manifest:
        raise ValueError("Unsupported video manifest declarations.")
    try:
        root = ElementTree.fromstring(manifest)
    except ElementTree.ParseError:
        return [], [], None
    if _xml_tag(root) != "MPD":
        return [], [], None
    if any(_xml_tag(element) == "ContentProtection" for element in root.iter()):
        raise ValueError("Protected video playback is not supported.")
    if root.get("type", "static") != "static":
        raise ValueError("Live video playback is not supported.")
    periods = root.findall("{*}Period")
    if len(periods) != 1:
        return [], [], None
    duration = None
    match = re.fullmatch(
        r"PT(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?",
        root.get("mediaPresentationDuration", ""),
    )
    if match:
        duration = sum(
            float(value or 0) * scale
            for value, scale in zip(match.groups(), (3600, 60, 1))
        )
    videos = []
    audios = []
    for adaptation in periods[0].findall("{*}AdaptationSet"):
        if any(
            _xml_tag(element) in {"SegmentTemplate", "SegmentList"}
            for element in adaptation.iter()
        ):
            continue
        default_mime = adaptation.get("mimeType", "")
        defaults = {
            name: adaptation.get(name, "0") for name in ("width", "height", "bandwidth")
        }
        for representation in adaptation.findall("{*}Representation"):
            mime = representation.get("mimeType", default_mime)
            base = representation.findtext("{*}BaseURL")
            if not base:
                continue
            item: dict = {"url": base.strip()}
            for name in ("width", "height", "bandwidth"):
                value = representation.get(name, defaults[name])
                item[name] = int(value) if value.isdigit() else 0
            if mime == "video/mp4":
                videos.append(item)
            elif mime == "audio/mp4":
                audios.append(item)
    return videos, audios, duration


# Read media and caption from one record belonging to the requested reel.
def _reel_details(record: dict) -> dict | None:
    manifest = record.get("video_dash_manifest")
    if not manifest:
        dash_info = record.get("dash_info")
        if isinstance(dash_info, dict):
            manifest = dash_info.get("video_dash_manifest")
    videos, audios, duration = _dash_sources(
        manifest if isinstance(manifest, str) else ""
    )

    versions = record.get("video_versions")
    if not isinstance(versions, list):
        versions = []
    video_url = record.get("video_url")
    if isinstance(video_url, str):
        versions = chain(versions, ({"url": video_url},))

    # Prefer a complete video file. DASH may supply audio as a separate file.
    selected = _best_video(
        version
        for version in versions
        if isinstance(version, dict) and media_url_allowed(version.get("url", ""))
    )
    if selected is None:
        selected = _best_video(
            video for video in videos if media_url_allowed(video["url"])
        )
    if selected is None:
        return None

    media: dict = {"kind": "video", "url": selected["url"]}
    if duration and math.isfinite(duration) and duration > 0:
        media["duration"] = duration
    audio = max(
        (audio for audio in audios if media_url_allowed(audio["url"])),
        key=itemgetter("bandwidth"),
        default=None,
    )
    if audio is not None:
        media["audio_url"] = audio["url"]

    caption = record.get("caption")
    if isinstance(caption, dict):
        caption = caption.get("text", "")
    if not isinstance(caption, str):
        caption = ""

    user = record.get("user") or record.get("owner") or {}
    author = user.get("username") if isinstance(user, dict) else None
    details = {"media": [media], "caption": caption, "author": author}
    taken_at = _number(record.get("taken_at"))
    if taken_at > 0:
        try:
            details["published_at"] = datetime.fromtimestamp(
                taken_at, timezone.utc
            ).isoformat()
        except (ValueError, OverflowError, OSError):
            pass  # Ignore dates that cannot be represented on this system.
    return details


# Find the requested reel in JSON embedded in the page, ignoring recommendations.
def extract_reel(documents: list[str], shortcode: str) -> dict | None:
    remaining = 200_000
    for document in documents:
        if len(document) > 8_000_000 or shortcode not in document:
            continue
        try:
            stack = [json.loads(document)]
        except (ValueError, RecursionError):
            continue

        # Preserve depth-first order with a shared budget across all documents.
        while stack:
            remaining -= 1
            record = stack.pop()
            if isinstance(record, dict):
                if (
                    record.get("code") == shortcode
                    or record.get("shortcode") == shortcode
                ):
                    details = _reel_details(record)
                    if details:
                        return details
                children = record.values()
            elif isinstance(record, list):
                children = record
            else:
                children = ()

            if not remaining:
                return None
            stack.extend(child for child in children if isinstance(child, (dict, list)))
    return None


# Stop on login prompts, challenges, unavailable posts, or access limits.
async def _check_access(page) -> None:
    parsed = urlsplit(page.url)
    if parsed.scheme != "https" or parsed.hostname not in {
        "www.instagram.com",
        "instagram.com",
    }:
        raise RuntimeError(
            "Instagram redirected outside the supported website. Stopped."
        )
    if any(part in parsed.path for part in LOGIN_BLOCKED_PATHS):
        raise RuntimeError(
            "Login or an account challenge is required. Run 'python server.py login' locally."
        )
    login = page.locator('input[name="username"], input[type="password"]')
    for field in await login.all():
        if await field.is_visible():
            raise RuntimeError(
                "Instagram requires login. Run 'python server.py login' locally."
            )
    text = (await page.locator("body").inner_text(timeout=10000)).lower()
    if any(
        marker in text
        for marker in (
            "sorry, this page isn't available",
            "this account is private",
            "try again later",
            "we restrict certain activity",
            "automated behavior",
            "confirm it's you",
            "too many requests",
            "page isn't available right now",
        )
    ):
        raise RuntimeError(
            "Instagram reports unavailable content or an access restriction. "
            "Stopped without retrying; check the site manually."
        )


# Give visible images or video time to load before reading the page.
async def _wait_for_media(page) -> None:
    try:
        await page.wait_for_function(
            """() => {
                const scope = document.querySelector('article') || document.querySelector('main');
                return scope && (
                    [...scope.querySelectorAll('img')].some(img => img.complete && img.naturalWidth >= 200)
                    || [...scope.querySelectorAll('video')].some(video => video.currentSrc || video.src)
                );
            }""",
            timeout=10000,
        )
    except BrowserTimeout:
        pass  # Standard metadata may still be available even without visible media.


# Replace visible media with data for the exact reel, when available.
async def _add_reel_details(page, snapshot: dict, shortcode: str) -> None:
    documents = await page.locator(
        'script[type="application/json"]'
    ).all_text_contents()
    try:
        details = extract_reel(documents, shortcode)
    except ValueError as error:
        raise RuntimeError(str(error)) from None
    if not details:
        return

    snapshot["media"] = details["media"]
    for field in ("caption", "author", "published_at"):
        if details.get(field):
            snapshot[field] = details[field]


# Add up to 19 more slides to the first slide already in the snapshot.
# Scope the button to the article so we never navigate to another post.
async def _collect_carousel(page, snapshot: dict) -> list[str]:
    next_button = page.locator(
        'article button:has(svg[aria-label="Next"]), '
        'article [role="button"]:has(svg[aria-label="Next"]), '
        'article button[aria-label="Next"]'
    ).first
    known_urls = {item.get("url") for item in snapshot["media"]}
    for _ in range(19):
        if not await next_button.is_visible():
            return []

        await next_button.click(timeout=5000)
        try:
            await page.wait_for_function(
                """knownUrls => {
                    const article = document.querySelector('article');
                    if (!article) return false;
                    const known = new Set(knownUrls);
                    return [...article.querySelectorAll('img, video')].some(media => {
                        const url = media.currentSrc || media.src || media.querySelector('source')?.src;
                        if (!url || known.has(url) || !media.getClientRects().length)
                            return false;
                        if (media.tagName === 'VIDEO') return media.readyState >= 2;
                        const box = media.getBoundingClientRect();
                        return !media.closest('header') && media.complete
                            && media.naturalWidth >= 200 && media.naturalHeight >= 200
                            && box.width >= 200 && box.height >= 120;
                    });
                }""",
                arg=list(known_urls),
                timeout=10000,
            )
        except BrowserTimeout:
            await _check_access(page)
            return [
                "Carousel did not expose another loaded slide; returned the items loaded so far."
            ]
        await _check_access(page)
        slide = await page.evaluate(EXTRACT_PAGE)
        new_items = [
            item for item in slide["media"] if item.get("url") not in known_urls
        ]
        if not new_items:
            return [
                "Carousel did not expose another slide; returned the items loaded so far."
            ]
        snapshot["media"].extend(new_items)
        known_urls.update(item.get("url") for item in new_items)

    return ["Carousel inspection is limited to 20 slides."]


# Open an authorized post, read its content, and return a consistent result.
async def fetch_instagram(browser: BrowserService, url: str) -> dict:
    canonical, shortcode, route = normalize_url(url)
    async with browser.authenticated() as context:
        page = await context.new_page()
        response = await page.goto(
            canonical, wait_until="domcontentloaded", timeout=45000
        )
        if response is None or response.status >= 400:
            raise RuntimeError(
                "Instagram refused the request or the content is unavailable. No retry was made."
            )

        await _check_access(page)
        await _wait_for_media(page)
        await _check_access(page)
        snapshot = await page.evaluate(EXTRACT_PAGE)

        warnings = []
        if route == "reel":
            await _add_reel_details(page, snapshot, shortcode)
        else:
            warnings = await _collect_carousel(page, snapshot)

        await _check_access(page)
        result = build_content(snapshot, canonical, shortcode, route)
        result["warnings"].extend(warnings)
        return result
