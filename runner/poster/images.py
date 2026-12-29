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


DIAGRAM_WIDTH = 1200
DIAGRAM_MAX_HEIGHT = 1800
DIAGRAM_MARGIN = 70
DIAGRAM_INNER = DIAGRAM_WIDTH - 2 * DIAGRAM_MARGIN
DIAGRAM_GAP = 26
CARD_PADDING = 28
SMALLEST_FONT = 22
LINE_HEIGHT = 1.32
DIAGRAM_FONTS = (
    {"text": "arial.ttf", "bold": "arialbd.ttf", "code": "consola.ttf"} if os.name == "nt" else
    {"text": "DejaVuSans.ttf", "bold": "DejaVuSans-Bold.ttf", "code": "DejaVuSansMono.ttf"})
DIAGRAM_THEMES = (
    {"back": "#102636", "title": "#FFFFFF", "card": "#F4F8F9", "ink": "#102636", "soft": "#284659",
     "accent": "#6CE3BB", "on_accent": "#102636", "line": "#5E8296"},
    {"back": "#F7F2E8", "title": "#2A2622", "card": "#FFFFFF", "ink": "#2A2622", "soft": "#5C554C",
     "accent": "#C8452B", "on_accent": "#FFFFFF", "line": "#B9AE9D"},
    {"back": "#E6EEFB", "title": "#14213D", "card": "#FFFFFF", "ink": "#14213D", "soft": "#43516E",
     "accent": "#2456C7", "on_accent": "#FFFFFF", "line": "#9FB2D6"},
    {"back": "#2A1E3F", "title": "#FFFFFF", "card": "#F7F3FC", "ink": "#2A1E3F", "soft": "#584A72",
     "accent": "#FFC15E", "on_accent": "#2A1E3F", "line": "#7E6BA0"},
    {"back": "#FFFFFF", "title": "#17301F", "card": "#EAF4EC", "ink": "#17301F", "soft": "#3F5B48",
     "accent": "#1F7A45", "on_accent": "#FFFFFF", "line": "#A7C6B0"},
)
CODE_BACK, CODE_INK, CODE_DIM, CODE_MARK = "#111A22", "#E6EDF3", "#7D8B99", "#2B3F50"


class Sheet:
    def __init__(self, theme: dict):
        from PIL import ImageDraw
        self.theme = theme
        self.picture = Image.new("RGB", (DIAGRAM_WIDTH, DIAGRAM_MAX_HEIGHT), theme["back"])
        self.draw = ImageDraw.Draw(self.picture)

    def wrap(self, text: str, width: int, size: int, style: str = "text", most: int = 3):
        from PIL import ImageFont
        while size >= SMALLEST_FONT:
            font = ImageFont.truetype(DIAGRAM_FONTS[style], size)
            lines = []
            for word in text.split():
                longer = f"{lines[-1]} {word}" if lines else word
                if lines and self.draw.textlength(longer, font=font) <= width:
                    lines[-1] = longer
                else:
                    lines.append(word)
            if len(lines) <= most and all(self.draw.textlength(line, font=font) <= width for line in lines):
                return lines, font, round(size * LINE_HEIGHT)
            size -= 1
        raise ImageError("diagram text does not fit")

    def write(self, x: int, y: int, text: str, width: int, size: int, color: str, style: str = "text",
              most: int = 3, center: bool = False) -> int:
        lines, font, step = self.wrap(text, width, size, style, most)
        for line in lines:
            self.draw.text((x + width // 2 if center else x, y + step // 2), line, font=font, fill=color,
                           anchor="mm" if center else "lm")
            y += step
        return y

    def height(self, text: str, width: int, size: int, style: str = "text", most: int = 3) -> int:
        lines, _, step = self.wrap(text, width, size, style, most)
        return len(lines) * step

    def box(self, x: int, y: int, width: int, height: int, color: str) -> None:
        self.draw.rounded_rectangle((x, y, x + width, y + height), 18, fill=color)

    def title_in(self, x: int, y: int, width: int, height: int, text: str, size: int, color: str, most: int = 1) -> None:
        top = y + (height - self.height(text, width, size, "bold", most)) // 2
        self.write(x, top, text, width, size, color, "bold", most, True)

    def arrow(self, start: int, end: int, y: int, color: str) -> None:
        back = 20 if end < start else -20
        self.draw.line((start, y, end + back, y), fill=color, width=6)
        self.draw.polygon([(end, y), (end + back, y - 13), (end + back, y + 13)], fill=color)


def _draw_steps(sheet: Sheet, plan: dict, y: int) -> int:
    theme, center, radius, x = sheet.theme, DIAGRAM_MARGIN + 34, 34, DIAGRAM_MARGIN + 104
    width = DIAGRAM_WIDTH - DIAGRAM_MARGIN - x
    previous = None
    for number, step in enumerate(plan["steps"], 1):
        middle = y + radius
        if previous:
            sheet.draw.line((center, previous + radius + 8, center, middle - radius - 8), fill=theme["line"], width=5)
        sheet.draw.ellipse((center - radius, middle - radius, center + radius, middle + radius), fill=theme["accent"])
        sheet.title_in(center - radius, middle - radius, 2 * radius, 2 * radius, str(number), 36, theme["on_accent"])
        below = sheet.write(x, y + 6, step["label"], width, 42, theme["title"], "bold", 2)
        y = sheet.write(x, below + 4, step["detail"], width, 33, theme["title"]) + 40
        previous = middle
    return y - 40


def _draw_compare(sheet: Sheet, plan: dict, y: int) -> int:
    theme, width = sheet.theme, (DIAGRAM_INNER - DIAGRAM_GAP) // 2
    columns = ((DIAGRAM_MARGIN, "left", theme["accent"], theme["on_accent"]),
               (DIAGRAM_MARGIN + width + DIAGRAM_GAP, "right", theme["line"], theme["title"]))
    inner = width - 2 * CARD_PADDING
    head = max(sheet.height(plan[side], inner, 38, "bold", 2) for _, side, _, _ in columns) + 32
    for x, side, fill, ink in columns:
        sheet.box(x, y, width, head, fill)
        sheet.title_in(x + CARD_PADDING, y, inner, head, plan[side], 38, ink, 2)
    y += head + DIAGRAM_GAP
    for row in plan["rows"]:
        y = sheet.write(DIAGRAM_MARGIN, y, row["aspect"], DIAGRAM_INNER, 29, theme["title"], "bold", 1, True) + 10
        tall = max(sheet.height(row[side], inner, 32, most=4) for _, side, _, _ in columns) + 2 * 20
        for x, side, _, _ in columns:
            sheet.box(x, y, width, tall, theme["card"])
            sheet.write(x + CARD_PADDING, y + 20, row[side], inner, 32, theme["ink"], most=4)
        y += tall + DIAGRAM_GAP
    return y - DIAGRAM_GAP


def _draw_branch(sheet: Sheet, plan: dict, y: int) -> int:
    theme, count = sheet.theme, len(plan["outcomes"])
    room = DIAGRAM_INNER - 2 * CARD_PADDING
    asked = sheet.height(plan["question"], room, 40, "bold") + 2 * CARD_PADDING
    sheet.box(DIAGRAM_MARGIN, y, DIAGRAM_INNER, asked, theme["accent"])
    sheet.title_in(DIAGRAM_MARGIN + CARD_PADDING, y, room, asked, plan["question"], 40, theme["on_accent"], 3)
    y += asked
    width = (DIAGRAM_INNER - (count - 1) * DIAGRAM_GAP) // count
    inner, pill, answer = width - 2 * CARD_PADDING, y + 44, 62
    tall = max(sheet.height(outcome["label"], inner, 36, "bold") + sheet.height(outcome["detail"], inner, 31, most=8)
               for outcome in plan["outcomes"]) + 12 + 2 * CARD_PADDING
    for index, outcome in enumerate(plan["outcomes"]):
        x = DIAGRAM_MARGIN + index * (width + DIAGRAM_GAP)
        sheet.draw.line((x + width // 2, y, x + width // 2, pill + answer + 34), fill=theme["line"], width=5)
        sheet.draw.rounded_rectangle((x + 20, pill, x + width - 20, pill + answer), answer // 2, fill=theme["back"],
                                     outline=theme["line"], width=4)
        sheet.title_in(x + 40, pill, width - 80, answer, outcome["answer"], 32, theme["title"])
        sheet.box(x, pill + answer + 34, width, tall, theme["card"])
        below = sheet.write(x + CARD_PADDING, pill + answer + 34 + CARD_PADDING, outcome["label"], inner, 36,
                            theme["ink"], "bold")
        sheet.write(x + CARD_PADDING, below + 12, outcome["detail"], inner, 31, theme["soft"], most=8)
    return pill + answer + 34 + tall


def _draw_code(sheet: Sheet, plan: dict, y: int) -> int:
    from PIL import ImageFont
    theme, numbers = sheet.theme, 62
    longest = max(plan["lines"], key=len)
    size, room = 36, DIAGRAM_INNER - 2 * CARD_PADDING - numbers
    while sheet.draw.textlength(longest, font=ImageFont.truetype(DIAGRAM_FONTS["code"], size)) > room:
        size -= 1
        if size < SMALLEST_FONT:
            raise ImageError("diagram text does not fit")
    font, step = ImageFont.truetype(DIAGRAM_FONTS["code"], size), round(size * 1.6)
    head = 64
    sheet.box(DIAGRAM_MARGIN, y, DIAGRAM_INNER, head + len(plan["lines"]) * step + CARD_PADDING, CODE_BACK)
    sheet.write(DIAGRAM_MARGIN + CARD_PADDING, y + 14, plan["file"], DIAGRAM_INNER - 2 * CARD_PADDING, 27, CODE_DIM, "code", 1)
    y += head
    for number, line in enumerate(plan["lines"], 1):
        if number in plan["marked"]:
            sheet.draw.rectangle((DIAGRAM_MARGIN, y, DIAGRAM_MARGIN + DIAGRAM_INNER, y + step), fill=CODE_MARK)
            sheet.draw.rectangle((DIAGRAM_MARGIN, y, DIAGRAM_MARGIN + 10, y + step), fill=theme["accent"])
        middle = y + step // 2
        sheet.draw.text((DIAGRAM_MARGIN + CARD_PADDING, middle), str(number), font=font, fill=CODE_DIM, anchor="lm")
        sheet.draw.text((DIAGRAM_MARGIN + CARD_PADDING + numbers, middle), line, font=font, fill=CODE_INK, anchor="lm")
        y += step
    y += CARD_PADDING + 36
    bottom = sheet.write(DIAGRAM_MARGIN + 36, y, plan["note"], DIAGRAM_INNER - 36, 36, theme["title"], most=4)
    sheet.draw.rectangle((DIAGRAM_MARGIN, y + 4, DIAGRAM_MARGIN + 10, bottom - 4), fill=theme["accent"])
    return bottom


def _draw_exchange(sheet: Sheet, plan: dict, y: int) -> int:
    theme, count = sheet.theme, len(plan["actors"])
    width, head = (DIAGRAM_INNER - 2 * DIAGRAM_GAP) // 3, 78
    apart = (DIAGRAM_INNER - width) // (count - 1)
    middles = [DIAGRAM_MARGIN + width // 2 + index * apart for index in range(count)]
    rows = []
    below = y + head + 40
    for message in plan["messages"]:
        start, end = middles[message["from"] - 1], middles[message["to"] - 1]
        room = abs(end - start) - 48
        tall = sheet.height(message["text"], room, 31)
        rows.append((start, end, room, below, tall, message["text"]))
        below += tall + 56
    for middle, name in zip(middles, plan["actors"]):
        sheet.draw.line((middle, y + head, middle, below), fill=theme["line"], width=4)
        sheet.box(middle - width // 2, y, width, head, theme["accent"])
        sheet.title_in(middle - width // 2 + 14, y, width - 28, head, name, 36, theme["on_accent"])
    for start, end, room, top, tall, text in rows:
        left = min(start, end) + 24
        sheet.draw.rectangle((left, top, left + room, top + tall), fill=theme["back"])
        sheet.write(left, top, text, room, 31, theme["title"], center=True)
        sheet.arrow(start, end, top + tall + 14, theme["accent"])
    return below


DIAGRAM_LAYOUTS = {"steps": _draw_steps, "compare": _draw_compare, "branch": _draw_branch, "code": _draw_code,
                   "exchange": _draw_exchange}


def render_diagram(plan: dict, workdir: Path, theme: int = 0) -> Path:
    workdir.mkdir(parents=True, exist_ok=True)
    sheet = Sheet(DIAGRAM_THEMES[theme % len(DIAGRAM_THEMES)])
    y = sheet.write(DIAGRAM_MARGIN, 58, plan["tag"].upper(), DIAGRAM_INNER, 28, sheet.theme["accent"], "bold", 1)
    y = sheet.write(DIAGRAM_MARGIN, y + 12, plan["title"], DIAGRAM_INNER, 56, sheet.theme["title"], "bold", 2)
    bottom = DIAGRAM_LAYOUTS[plan["kind"]](sheet, plan, y + 44) + DIAGRAM_MARGIN
    if bottom > DIAGRAM_MAX_HEIGHT:
        raise ImageError("diagram text does not fit")
    path = workdir / f"diagram-{time.time_ns()}.jpg"
    sheet.picture.crop((0, 0, DIAGRAM_WIDTH, bottom)).save(path, "JPEG", quality=94, optimize=True)
    path.chmod(0o644)
    return path


def describe(candidate: dict) -> str:
    return json.dumps({k: candidate.get(k) for k in ("title", "page_url", "license", "artist", "source")},
                      ensure_ascii=False)
