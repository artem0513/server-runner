"""Find a real image or render a new diagram for a post.

Search candidates come from Wikimedia Commons and
Openverse (Creative Commons catalogs) and are downloaded as-is, then only
re-encoded/resized. API answers are throttled and retried because both
services return JSON errors under burst load.
"""

import hashlib
import html
import json
import os
import re
import time
import urllib.parse
from pathlib import Path

import requests
from PIL import Image

USER_AGENT = os.environ.get(
    "POSTER_USER_AGENT",
    "LinkedInPoster/1.0 (self-hosted LinkedIn posting bot; https://github.com/)",
)
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
OPENVERSE_API = "https://api.openverse.org/v1/images/"
MIN_WIDTH = 600
MIN_HEIGHT = 300
MAX_ASPECT = 2.6
MIN_ASPECT = 0.75
_THROTTLE_SECONDS = 3.0       # Wikimedia asks for slow, polite clients
_DOWNLOAD_SECONDS = 3.0
_last_call = 0.0
_last_download = 0.0


class ImageError(RuntimeError):
    pass


def _throttle() -> None:
    global _last_call
    wait = _THROTTLE_SECONDS - (time.monotonic() - _last_call)
    if wait > 0:
        time.sleep(wait)
    _last_call = time.monotonic()


def _get_json(url: str, params: dict | None = None, attempts: int = 3) -> dict:
    for attempt in range(attempts):
        _throttle()
        try:
            response = requests.get(url, params=params, headers={"User-Agent": USER_AGENT}, timeout=40)
            if response.status_code == 429:
                time.sleep(3 + attempt * 4)
                continue
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as error:
            if attempt == attempts - 1:
                raise ImageError(f"image catalog request failed: {error}") from None
            time.sleep(2 + attempt * 3)
    raise ImageError("image catalog request failed")


def _clean(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


def _usable(width: int, height: int, mime: str) -> bool:
    if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        return False
    if width < MIN_WIDTH or height < MIN_HEIGHT:
        return False
    aspect = width / height if height else 0
    return MIN_ASPECT <= aspect <= MAX_ASPECT


def commons_candidates(query: str, limit: int = 8) -> list[dict]:
    data = _get_json(COMMONS_API, {
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": f"filetype:bitmap {query}", "gsrlimit": str(limit), "gsrnamespace": "6",
        "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata", "iiurlwidth": "1024",
    })
    pages = data.get("query", {}).get("pages", {})
    found = []
    for page in pages.values():
        info = (page.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata", {})
        if not _usable(info.get("width", 0), info.get("height", 0), info.get("mime", "")):
            continue
        title = page.get("title", "")
        if re.search(r"logo|icon|portrait|screenshot of a|laptop sticker|watermark|watermarked|stock photo|shutterstock|getty|istock|@[a-z0-9_]+|handle", title, re.IGNORECASE):
            continue
        thumb = info.get("thumburl") or ""
        url = thumb if "/thumb/" in thumb else (
            "https://commons.wikimedia.org/wiki/Special:FilePath/"
            + urllib.parse.quote(title.removeprefix("File:")) + "?width=1024"
        )
        found.append({
            "title": title,
            "url": url,
            "page_url": info.get("descriptionurl", ""),
            "width": info.get("width", 0),
            "height": info.get("height", 0),
            "license": _clean(meta.get("LicenseShortName", {}).get("value", "")) or "unknown",
            "artist": _clean(meta.get("Artist", {}).get("value", ""))[:120],
            "source": "Wikimedia Commons",
        })
    return found


def openverse_candidates(query: str, limit: int = 8) -> list[dict]:
    data = _get_json(OPENVERSE_API, {
        "q": query, "page_size": str(limit), "license": "cc0,pdm,by,by-sa", "mature": "false",
    })
    found = []
    for item in data.get("results", []):
        if not _usable(int(item.get("width") or 0), int(item.get("height") or 0), "image/jpeg"):
            continue
        found.append({
            "title": (item.get("title") or "").strip(),
            "url": item.get("url"),
            "page_url": item.get("foreign_landing_url", ""),
            "width": int(item.get("width") or 0),
            "height": int(item.get("height") or 0),
            "license": (item.get("license") or "").upper() + " " + (item.get("license_version") or ""),
            "artist": (item.get("creator") or "")[:120],
            "source": "Openverse",
        })
    return found


def download(candidate: dict, destination: Path) -> Path:
    global _last_download
    wait = _DOWNLOAD_SECONDS - (time.monotonic() - _last_download)
    if wait > 0:
        time.sleep(wait)
    _last_download = time.monotonic()
    for attempt in range(3):
        response = requests.get(candidate["url"], headers={"User-Agent": USER_AGENT}, timeout=60)
        if response.status_code == 429:
            time.sleep(15 + attempt * 15)
            continue
        response.raise_for_status()
        break
    else:
        raise ImageError("image host kept rate limiting us")
    if len(response.content) < 20_000:
        raise ImageError("downloaded file is too small")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(response.content)
    return destination


def normalize(source: Path, destination: Path, max_width: int = 1600) -> Path:
    """Re-encode to a clean JPEG so LinkedIn always accepts the upload."""
    try:
        with Image.open(source) as picture:
            picture = picture.convert("RGB")
            if picture.width > max_width:
                height = int(picture.height * max_width / picture.width)
                picture = picture.resize((max_width, height), Image.LANCZOS)
            destination.parent.mkdir(parents=True, exist_ok=True)
            picture.save(destination, "JPEG", quality=88, optimize=True)
    except Exception as error:
        raise ImageError(f"image conversion failed: {error}") from None
    if destination.stat().st_size < 10_000:
        raise ImageError("converted image is suspiciously small")
    return destination


def attribution(candidate: dict) -> str:
    """Short credit line; only licenses that require attribution need it in the post."""
    license_name = candidate.get("license", "")
    artist = candidate.get("artist") or ""
    needs_credit = bool(re.search(r"\bBY\b|by-sa", license_name, re.IGNORECASE)) and "PD" not in license_name.upper()
    if not needs_credit:
        return ""
    who = artist or candidate.get("source", "Wikimedia Commons")
    return f"Image: {who}, {license_name}".strip().rstrip(",")


# Wikimedia and Openverse mark translated copies of a diagram with a language suffix
# ("encapsulation-ar", "stack (ru)", "model_zh.svg"); posts are English, so those are skipped.
LANGUAGE_SUFFIX = re.compile(
    # A hyphen, underscore or parenthesis must come first: "Read it" or "Kubernetes in Go" stay English.
    r"(?:[-_]|\()(ar|fa|ur|he|ru|uk|be|bg|sr|mk|kk|zh|ja|ko|hi|bn|ta|th|el|ka|hy|de|fr|es|it|pt|pl|tr|nl|id|vi|cs|sv|ro|hu)\)?"
    r"(\.[a-z0-9]{2,4})?$", re.IGNORECASE)


def is_other_language(title: str) -> bool:
    return bool(LANGUAGE_SUFFIX.search(_clean(str(title or "")).strip()))


def find_image(topic: str, queries: list[str], workdir: Path, vision_check, max_checks: int = 10) -> dict:
    """Return the first candidate the vision model accepts as relevant.

    The search plan mixes the model's own phrases with literal topic variants,
    because catalogs index diagrams under the plain subject name far more often
    than under a descriptive phrase.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    plan: list[str] = []
    for query in list(queries) + [topic, f"{topic} diagram", f"{topic} architecture"]:
        query = (query or "").strip()
        if query and query.casefold() not in {item.casefold() for item in plan}:
            plan.append(query)

    seen: set[str] = set()
    checked = 0
    for query in plan[:5]:
        time.sleep(1.5)
        for finder in (commons_candidates, openverse_candidates):
            try:
                candidates = finder(query, limit=8)
            except ImageError:
                continue
            for candidate in candidates[:5]:
                key = candidate["url"]
                if key in seen:
                    continue
                seen.add(key)
                if is_other_language(candidate.get("title", "")):
                    continue
                digest = hashlib.sha1(key.encode()).hexdigest()[:16]
                raw = workdir / "candidates" / f"{digest}.bin"
                try:
                    download(candidate, raw)
                    normalized = normalize(raw, workdir / "candidates" / f"{digest}.jpg")
                except (ImageError, requests.RequestException, OSError):
                    continue
                if checked >= max_checks:
                    break
                checked += 1
                relevant, description = vision_check(normalized, topic)
                candidate["relevance"] = description
                if relevant:
                    final = workdir / f"post-{int(time.time())}-{digest}.jpg"
                    normalized.replace(final)
                    # The browser runs as another user and must be able to read the upload.
                    final.chmod(0o644)
                    for folder in (workdir, workdir / "candidates"):
                        try:
                            folder.chmod(0o755)
                        except OSError:
                            pass
                    candidate["path"] = str(final)
                    candidate["credit"] = attribution(candidate)
                    return candidate
            if checked >= max_checks:
                break
        if checked >= max_checks:
            break
    raise ImageError(f"no relevant image found for {topic!r}; checked {checked} candidates")


DIAGRAM_SIZE = (1200, 1000)
DIAGRAM_FONTS = ("arial.ttf", "arialbd.ttf") if os.name == "nt" else ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")


def render_diagram(plan: dict, workdir: Path) -> Path:
    from PIL import ImageDraw, ImageFont

    def label(x, y, text, width, size, color, bold=False):
        while size >= 23:
            font = ImageFont.truetype(DIAGRAM_FONTS[int(bold)], size)
            if draw.textlength(text, font=font) <= width:
                draw.text((x, y), text, font=font, fill=color, anchor="lm")
                return
            size -= 1
        raise ImageError("diagram text does not fit")

    workdir.mkdir(parents=True, exist_ok=True)
    picture = Image.new("RGB", DIAGRAM_SIZE, "#102636")
    draw = ImageDraw.Draw(picture)
    mint = "#6CE3BB"
    draw.rounded_rectangle((70, 61, 110, 75), 7, fill=mint)
    label(130, 68, "ENGINEERING NOTES", 550, 25, mint, True)
    label(68, 153, plan["title"], 1060, 62, "#FFFFFF", True)
    for index, (heading, detail) in enumerate(plan["steps"]):
        y = 245 + 238 * index
        if index:
            draw.line((149, y - 64, 149, y - 18), fill=mint, width=5)
            draw.polygon([(136, y - 25), (162, y - 25), (149, y - 9)], fill=mint)
        draw.rounded_rectangle((68, y, 1132, y + 174), 26, fill="#F4F8F9")
        draw.ellipse((101, y + 39, 197, y + 135), fill=mint)
        label(122, y + 87, f"{index + 1:02d}", 60, 36, "#102636", True)
        label(237, y + 56, heading, 855, 42, "#102636", True)
        label(237, y + 116, detail, 855, 32, "#284659")
    path = workdir / f"diagram-{time.time_ns()}.jpg"
    picture.save(path, "JPEG", quality=94, optimize=True)
    path.chmod(0o644)
    return path


def describe(candidate: dict) -> str:
    return json.dumps({k: candidate.get(k) for k in ("title", "page_url", "license", "artist", "source")},
                      ensure_ascii=False)
