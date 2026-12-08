import asyncio
import json
import math
import re
from datetime import datetime, timezone
from xml.etree import ElementTree
from urllib.parse import urlsplit

from playwright.async_api import TimeoutError as BrowserTimeout

from services.browser import BrowserService, LOGIN_BLOCKED_PATHS


def normalize_url(url: str) -> tuple[str, str, str]:
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"instagram.com", "www.instagram.com"}
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
        ):
            raise ValueError
        match = re.fullmatch(r"/(p|reel|reels)/([A-Za-z0-9_-]{1,64})/?", parsed.path)
        if not match:
            raise ValueError
    except ValueError:
        raise ValueError(
            "Use an HTTPS Instagram /p/SHORTCODE/ or /reel/SHORTCODE/ URL."
        ) from None
    route, shortcode = match.groups()
    route = "reel" if route == "reels" else route
    return f"https://www.instagram.com/{route}/{shortcode}/", shortcode, route


def media_url_allowed(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return bool(
            parsed.scheme == "https"
            and not parsed.username
            and not parsed.password
            and parsed.port in (None, 443)
            and any(
                host == domain or host.endswith("." + domain)
                for domain in ("cdninstagram.com", "fbcdn.net")
            )
        )
    except ValueError:
        return False


# Read visible post elements and standard metadata, without private API endpoints.
EXTRACT_PAGE = r"""() => {
    const meta = key => document.querySelector(`meta[property="${key}"]`)?.content || '';
    const article = document.querySelector('article');
    const scope = article || document.querySelector('main');
    const visible = el => el.getClientRects().length > 0;
    const belongsToPost = el => {
        const link = el.closest('a[href]');
        if (!link) return true;
        const linkedPost = new URL(link.href, location.href).pathname.match(/^\/(?:p|reel|reels)\/([^/]+)/);
        const currentPost = location.pathname.match(/^\/(?:p|reel|reels)\/([^/]+)/);
        return !linkedPost || (currentPost && linkedPost[1] === currentPost[1]);
    };
    const media = [];
    if (scope) {
        for (const video of scope.querySelectorAll('video')) {
            if (visible(video) && belongsToPost(video)) media.push({kind: 'video',
                url: video.currentSrc || video.src || video.querySelector('source')?.src || '',
                thumbnail: video.poster || null, alt: ''});
        }
        for (const img of scope.querySelectorAll('img')) {
            const box = img.getBoundingClientRect();
            if (visible(img) && belongsToPost(img) && !img.closest('header')
                && img.naturalWidth >= 200 && img.naturalHeight >= 200
                && box.width >= 200 && box.height >= 120)
                media.push({kind: 'image', url: img.currentSrc || img.src,
                    thumbnail: null, alt: img.alt || ''});
        }
    }
    const video = meta('og:video:secure_url') || meta('og:video');
    if (video) media.push({kind: 'video', url: video, thumbnail: meta('og:image') || null, alt: ''});
    if (!media.length && meta('og:image'))
        media.push({kind: 'image', url: meta('og:image'), thumbnail: null, alt: ''});
    return {caption: scope?.querySelector('h1')?.textContent?.trim() || '',
        description: meta('og:description'), media,
        published_at: scope?.querySelector('time')?.dateTime || null,
        author: meta('instapp:owner_user_name') || null,
        title: meta('og:title')};
}"""


def build_content(snapshot: dict, url: str, shortcode: str, route: str) -> dict:
    caption = snapshot.get("caption") or ""
    caption_source = snapshot.get("caption_source", "page") if caption else "metadata"
    if not caption:
        description = snapshot.get("description") or ""
        quoted = re.search(r':\s*["“]([\s\S]*)["”]\s*$', description)
        caption = quoted.group(1) if quoted else description
    media, seen = [], set()
    warnings = []
    for item in snapshot.get("media", []):
        if item.get("kind") not in {"image", "video"}:
            continue
        source = item.get("url", "")
        if not media_url_allowed(source):
            if item["kind"] == "video":
                warnings.append(
                    "Video has no supported direct media URL (it may use blob/DASH playback)."
                )
            continue
        identity = (item["kind"], urlsplit(source).hostname, urlsplit(source).path)
        if identity in seen:
            continue
        seen.add(identity)
        thumbnail = item.get("thumbnail")
        media.append(
            {
                "kind": item["kind"],
                "url": source,
                "thumbnail": (
                    thumbnail if thumbnail and media_url_allowed(thumbnail) else None
                ),
                "alt": item.get("alt", ""),
            }
        )
        if item.get("source") == "page_data" and item["kind"] == "video":
            media[-1]["source"] = "page_data"
            if "duration" in item:
                media[-1]["duration"] = item["duration"]
            if item.get("audio_url"):
                if not media_url_allowed(item["audio_url"]):
                    raise RuntimeError(
                        "Reel audio is outside the supported media hosts."
                    )
                media[-1]["audio_url"] = item["audio_url"]
    if not caption and not media:
        raise RuntimeError(
            "No accessible post content found. The post may be unavailable or the page layout changed."
        )
    if not media:
        warnings.append(
            "No supported media URL found; only text metadata was retrieved."
        )
    return {
        "id": f"instagram:{shortcode}",
        "platform": "instagram",
        "url": url,
        "type": "reel" if route == "reel" else "post",
        "author": snapshot.get("author"),
        "caption": caption,
        "caption_source": caption_source,
        "published_at": snapshot.get("published_at"),
        "media": media,
        "warnings": list(dict.fromkeys(warnings)),
    }


def _number(value) -> float:
    if not isinstance(value, (int, float)):
        return 0
    try:
        number = float(value)
        return number if math.isfinite(number) else 0
    except OverflowError:
        return 0


def _best_video(versions: list[dict]) -> dict | None:
    versions = [
        item
        for item in versions
        if isinstance(item, dict) and isinstance(item.get("url"), str)
    ]
    if not versions:
        return None
    versions.sort(
        key=lambda item: _number(item.get("width")) * _number(item.get("height"))
    )
    modest = [
        item
        for item in versions
        if _number(item.get("width")) <= 720 and _number(item.get("height")) <= 1280
    ]
    return modest[-1] if modest else versions[0]


def _dash_sources(manifest: str) -> tuple[list[dict], list[dict], float | None]:
    if not manifest or len(manifest) > 2_000_000:
        return [], [], None
    if "<!DOCTYPE" in manifest.upper() or "<!ENTITY" in manifest.upper():
        raise ValueError("Unsupported video manifest declarations.")
    try:
        root = ElementTree.fromstring(manifest)
    except ElementTree.ParseError:
        return [], [], None
    tag = lambda element: element.tag.rsplit("}", 1)[-1]
    if tag(root) != "MPD":
        return [], [], None
    if any(tag(element) == "ContentProtection" for element in root.iter()):
        raise ValueError("Protected video playback is not supported.")
    if root.get("type", "static") != "static":
        raise ValueError("Live video playback is not supported.")
    periods = [element for element in root if tag(element) == "Period"]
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
    videos, audios = [], []
    for adaptation in periods[0]:
        if tag(adaptation) != "AdaptationSet":
            continue
        if any(
            tag(element) in {"SegmentTemplate", "SegmentList"}
            for element in adaptation.iter()
        ):
            continue
        for representation in adaptation:
            if tag(representation) != "Representation":
                continue
            mime = representation.get("mimeType", adaptation.get("mimeType", ""))
            base = next(
                (
                    element.text
                    for element in representation
                    if tag(element) == "BaseURL"
                ),
                None,
            )
            if not base:
                continue
            item: dict = {"url": base.strip()}
            for name in ("width", "height", "bandwidth"):
                value = representation.get(name, adaptation.get(name, "0"))
                item[name] = int(value) if value.isdigit() else 0
            if mime == "video/mp4":
                videos.append(item)
            elif mime == "audio/mp4":
                audios.append(item)
    return videos, audios, duration


def extract_reel(documents: list[str], shortcode: str) -> dict | None:
    remaining = 200_000
    for document in documents:
        if len(document) > 8_000_000 or shortcode not in document:
            continue
        try:
            stack = [json.loads(document)]
        except (ValueError, RecursionError):
            continue
        while stack and remaining:
            remaining -= 1
            record = stack.pop()
            if isinstance(record, list):
                stack.extend(item for item in record if isinstance(item, (dict, list)))
                continue
            if not isinstance(record, dict):
                continue
            if record.get("code") != shortcode and record.get("shortcode") != shortcode:
                stack.extend(
                    value
                    for value in record.values()
                    if isinstance(value, (dict, list))
                )
                continue
            dash_info = record.get("dash_info") or {}
            manifest = (
                record.get("video_dash_manifest")
                or (
                    dash_info.get("video_dash_manifest")
                    if isinstance(dash_info, dict)
                    else ""
                )
                or ""
            )
            videos, audios, duration = _dash_sources(
                manifest if isinstance(manifest, str) else ""
            )
            versions = record.get("video_versions") or []
            versions = versions if isinstance(versions, list) else []
            if isinstance(record.get("video_url"), str):
                versions = [*versions, {"url": record["video_url"]}]
            progressive = _best_video(
                [
                    item
                    for item in versions
                    if isinstance(item, dict) and media_url_allowed(item.get("url", ""))
                ]
            )
            selected = progressive or _best_video(
                [item for item in videos if media_url_allowed(item["url"])]
            )
            if selected is None:
                continue
            media: dict = {
                "kind": "video",
                "url": selected["url"],
                "source": "page_data",
            }
            if duration and math.isfinite(duration) and duration > 0:
                media["duration"] = duration
            if audios:
                audio = max(audios, key=lambda item: item["bandwidth"])
                if not media_url_allowed(audio["url"]):
                    raise ValueError("Reel audio is outside the supported media hosts.")
                media["audio_url"] = audio["url"]
            caption = record.get("caption")
            caption = caption.get("text", "") if isinstance(caption, dict) else caption
            user = record.get("user") or record.get("owner") or {}
            details = {
                "media": [media],
                "caption": caption if isinstance(caption, str) else "",
                "author": user.get("username") if isinstance(user, dict) else None,
            }
            taken_at = _number(record.get("taken_at"))
            if taken_at > 0:
                try:
                    details["published_at"] = datetime.fromtimestamp(
                        taken_at, timezone.utc
                    ).isoformat()
                except (ValueError, OverflowError, OSError):
                    pass
            return details
    return None


async def _check_access(page) -> None:
    parsed = urlsplit(page.url)
    if parsed.hostname not in {"www.instagram.com", "instagram.com"}:
        raise RuntimeError(
            "Instagram redirected outside the supported website. Stopped."
        )
    if any(part in parsed.path for part in LOGIN_BLOCKED_PATHS):
        raise RuntimeError(
            "Login or an account challenge is required. Run 'python server.py login' locally."
        )
    login = page.locator('input[name="username"], input[type="password"]')
    if await login.count() and await login.first.is_visible():
        raise RuntimeError(
            "Instagram requires login. Run 'python server.py login' locally."
        )
    text = (await page.locator("body").inner_text(timeout=10000)).lower()
    for marker in (
        "sorry, this page isn't available",
        "this account is private",
        "try again later",
        "we restrict certain activity",
        "automated behavior",
        "confirm it's you",
        "too many requests",
        "page isn't available right now",
    ):
        if marker in text:
            raise RuntimeError(
                "Instagram reports unavailable content or an access restriction. "
                "Stopped without retrying; check the site manually."
            )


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
        try:
            await page.locator("article, main").first.wait_for(timeout=10000)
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
            pass  # Fall back to standard metadata when no post media becomes ready.
        await _check_access(page)
        snapshot = await page.evaluate(EXTRACT_PAGE)
        if route == "reel":
            try:
                details = extract_reel(
                    await page.locator(
                        'script[type="application/json"]'
                    ).all_text_contents(),
                    shortcode,
                )
            except ValueError as error:
                raise RuntimeError(str(error)) from None
            if details:
                # Exact-shortcode page data avoids selecting preloaded recommendations.
                snapshot["media"] = details["media"]
                for field in ("caption", "author", "published_at"):
                    if details.get(field):
                        snapshot[field] = details[field]
                if details.get("caption"):
                    snapshot["caption_source"] = "page_data"
        warnings = []
        # Only advance a carousel inside the post, never the page's next-post control.
        for _ in range(19):
            if route == "reel":
                break
            next_button = page.locator(
                'article button:has(svg[aria-label="Next"]), '
                'article [role="button"]:has(svg[aria-label="Next"]), '
                'article button[aria-label="Next"]'
            )
            if (
                not await next_button.count()
                or not await next_button.first.is_visible()
            ):
                break
            await next_button.first.click(timeout=5000)
            await asyncio.sleep(1)
            await _check_access(page)
            slide = await page.evaluate(EXTRACT_PAGE)
            before = {item.get("url") for item in snapshot["media"]}
            new_items = [
                item for item in slide["media"] if item.get("url") not in before
            ]
            if not new_items:
                warnings.append(
                    "Carousel did not expose another slide; returned the items loaded so far."
                )
                break
            snapshot["media"].extend(new_items)
        else:
            warnings.append("Carousel inspection is limited to 20 slides.")
        await _check_access(page)
        result = build_content(snapshot, canonical, shortcode, route)
        result["warnings"].extend(warnings)
        return result
