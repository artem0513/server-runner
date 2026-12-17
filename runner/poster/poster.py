"""LinkedIn technical posting pipeline: topic -> text -> found image -> publish -> metrics.

Usage:
  poster.py collect
  poster.py publish [--dry-run] [--topic TEXT] [--format NAME] [--no-inspired]
  poster.py metrics
  poster.py insights
  poster.py status
"""

import argparse
import json
import os
import random
import re
import sys
import time
from datetime import datetime
import urllib.parse
from pathlib import Path

import requests

from runner.browser import cdp
from runner.browser import linkedin_page as page
from runner.browser import tidy_tabs
from runner.browser.diagnostics import Recorder
from runner.browser.lock import browser_lock
from runner.poster import content
from runner.poster import images
from runner.poster import policy
from runner.browser import linkedin_trends
from runner.browser import linkedin_ui
from runner.poster import inspire
from runner.poster.store import Store

CONFIG_DIR = Path(os.environ.get("POSTER_CONFIG", "/etc/server-runner"))
DATA_DIR = Path(os.environ.get("POSTER_DATA", "/var/lib/server-runner"))
STYLE_FILE = CONFIG_DIR / "style.md"
TOPICS_FILE = CONFIG_DIR / "topics.txt"
# Post search queries for popular posts to learn from, one per line; the built-ins are used without it.
TREND_QUERIES_FILE = CONFIG_DIR / "trend-queries.txt"
KEY_FILE = CONFIG_DIR / "deepseek-api-key"
DB_FILE = DATA_DIR / "posts.sqlite3"
IMAGE_DIR = DATA_DIR / "images"
# Image files of collected posts as JPEG: checked, then used again when clean.
INSPIRATION_MEDIA_DIR = DATA_DIR / "inspirations"
DRAFT_DIR = DATA_DIR / "drafts"
DIAGNOSTICS_DIR = DATA_DIR / "diagnostics"


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def key_file() -> Path | None:
    """systemd hands the key over as a credential; fall back to the config file."""
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if credential_dir:
        candidate = Path(credential_dir) / "deepseek-api-key"
        if candidate.exists():
            return candidate
    return KEY_FILE if KEY_FILE.exists() else None


def load_style() -> str:
    try:
        return STYLE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def load_topics() -> list[tuple[str, str, str]]:
    """Lines look like: format | topic | image query. The query is optional."""
    try:
        raw = TOPICS_FILE.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        raise SystemExit(f"topic file is missing: {TOPICS_FILE}")
    topics = []
    for line in raw:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        fmt = parts[0] if parts else "mini_lesson"
        topic = parts[1] if len(parts) > 1 else parts[0]
        image_query = parts[2] if len(parts) > 2 else ""
        if fmt not in content.FORMATS:
            fmt, topic = "mini_lesson", line
        topics.append((fmt, topic, image_query))
    if not topics:
        raise SystemExit("topic file has no entries")
    return topics


# Every post needs a strong text and an approved image; when a topic gets neither, the run writes
# about another topic, up to this many topics or this long (one topic takes about three minutes).
TOPIC_ATTEMPTS = 15
TOPIC_SEARCH_SECONDS = 90 * 60
# How long a written post waits for the browser. An invitation run that started meanwhile holds it
# for up to 30 invitations with pauses of up to ten minutes; a late post beats paying for it twice.
PUBLISH_LOCK_WAIT_SECONDS = 5 * 3600
# Share of posts turned into a question with options A-D, so the feed varies.
CHOICE_SHARE = 0.25

# --- Popular posts as patterns (runner/poster/inspire.py) ---------------------------------------
# Searches in several languages: the posts are only patterns, the new post is always in English.
TREND_QUERIES = (
    "developer humor", "programmer life", "software engineer interview", "remote work developer",
    "AI replacing developers", "office life IT", "tech job interview", "coding meme",
    "програміст", "співбесіда розробник", "айтішник", "مبرمج",
)
# A post counts as popular from this many reactions or comments.
MIN_TREND_REACTIONS = 150
MIN_TREND_COMMENTS = 30
# New popular posts kept per collection run, and judged by the model after it.
TREND_LIMIT = 30
# The collection is the least urgent browser job: it gives up after this wait for the browser.
COLLECT_LOCK_WAIT_SECONDS = 1800
# Collected posts a publish run tries before it falls back to the topic list.
INSPIRATION_ATTEMPTS = 6
# Allowed collected posts read to choose those attempts from.
INSPIRATION_POOL = 50


def vary_format(fmt: str, forced_format: str | None, rng=random) -> str:
    """Keep a forced format; otherwise turn about CHOICE_SHARE of the posts into a choice question."""
    if forced_format:
        return forced_format
    return "choice" if rng.random() < CHOICE_SHARE else fmt


def choose_topic(store: Store, topics: list[tuple[str, str]], forced: str | None, forced_format: str | None):
    recent = store.recent(30)
    published = {post["topic"].casefold() for post in recent}
    used = published | store.recent_topic_failures()
    ranked = store.ranked(20)
    format_scores: dict[str, list[int]] = {}
    for post in ranked:
        format_scores.setdefault(post["format"], []).append(post["score"])
    averages = {fmt: (sum(vals) / len(vals)) for fmt, vals in format_scores.items()}

    pool = [item for item in topics if item[1].casefold() not in used]
    if forced:
        matches = [item for item in pool if forced.casefold() in item[1].casefold()]
        if not matches:
            matches = [(forced_format or "mini_lesson", forced, "")]
        pool = matches
    if not pool:
        # Out of fresh topics: a topic whose image failed lately beats repeating a recent post.
        pool = [item for item in topics if item[1].casefold() not in published] or topics
    if forced_format:
        pool = [item for item in pool if item[0] == forced_format] or pool

    weights = []
    for fmt, _, _ in pool:
        weights.append(1.0 + min(averages.get(fmt, 0.0), 40.0) / 10.0)
    return random.choices(pool, weights=weights, k=1)[0]


def trend_queries() -> list[str]:
    try:
        lines = TREND_QUERIES_FILE.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return list(TREND_QUERIES)
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")] or list(TREND_QUERIES)


def collect(args) -> None:
    """Find popular posts (browser, under the lock), then judge each against the topic rules (model, without)."""
    store = Store(DB_FILE)
    api_key = content.read_api_key(key_file())
    with browser_lock(timeout=COLLECT_LOCK_WAIT_SECONDS):
        tidy_tabs.main([])
        session = cdp.attach()
        try:
            found = linkedin_trends.collect(
                session, linkedin_trends.source_urls(trend_queries()), min_reactions=MIN_TREND_REACTIONS,
                min_comments=MIN_TREND_COMMENTS, known=store.inspiration_keys(), limit=TREND_LIMIT, log=log)
        except (cdp.BrowserError, linkedin_trends.TrendError):
            Recorder("collect", DIAGNOSTICS_DIR).capture(session, "collect-failed")
            raise
        finally:
            try:
                session.navigate(page.FEED_URL)
            except Exception:  # noqa: BLE001 - leaving the page tidy must not hide the result
                pass
            session.close()
    for item in found:
        item["media_path"] = save_post_image(item)
    added = store.add_inspirations(found)
    judged = {"allowed": 0, "blocked": 0}
    for item in store.inspirations("new", inspire.MAX_AGE_DAYS, limit=TREND_LIMIT * 2):
        try:
            verdict = inspire.analyze(api_key, item)
        except content.APIError:
            raise
        except content.LLMError as error:
            log(f"could not judge the post by {item['author']}: {error}")
            continue
        store.judge_inspiration(item["key"], verdict["allowed"], verdict["reason"], verdict["analysis"],
                                verdict.get("content_key", ""))
        judged["allowed" if verdict["allowed"] else "blocked"] += 1
        log(f"{'allowed' if verdict['allowed'] else 'blocked'}: {item['author']} "
            f"({item['reactions']}/{item['comments']}, {item['media']}): {verdict['reason']}")
    print(json.dumps({"status": "collected", "found": len(found), "new": added, **judged}, indent=2))


def save_post_image(item: dict) -> str:
    """Save the image file of a collected image post as a JPEG; "" when there is none or it fails.

    Only LinkedIn's own media host is fetched: the address comes from the page.
    """
    url = item.get("media_url") or ""
    try:
        parts = urllib.parse.urlsplit(url)
        host_ok = (parts.scheme == "https" and parts.hostname == page.MEDIA_HOST and parts.port is None
                   and "@" not in parts.netloc and "\\" not in url)
    except ValueError:
        host_ok = False
    if not host_ok:
        return ""
    name = item["key"].split(":")[-1]
    raw = INSPIRATION_MEDIA_DIR / f"{name}.download"
    saved = INSPIRATION_MEDIA_DIR / f"{name}.jpg"
    try:
        images.download({"url": url}, raw)
        return str(images.normalize(raw, saved))
    except (images.ImageError, OSError, requests.RequestException) as error:
        log(f"could not save the image of the post by {item.get('author', '')}: {error}")
        saved.unlink(missing_ok=True)
        return ""
    finally:
        raw.unlink(missing_ok=True)


def illustrate(api_key, post, idea):
    plan = content.diagram_plan(api_key, post["text"], idea)
    labels = [plan["title"], *(" / ".join(step) for step in plan["steps"])]
    description = ". ".join(label.rstrip(".") for label in labels)
    path = images.render_diagram(plan, IMAGE_DIR)
    try:
        relevant, _ = content.vision_check(api_key, path, post["text"])
        if not relevant:
            raise images.ImageError("diagram rejected by vision check")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return {"title": plan["title"], "path": str(path), "relevance": description, "source": "Original diagram",
            "license": "original"}


def original_or_poll(api_key, post, idea=""):
    try:
        picked = illustrate(api_key, post, idea)
    except content.APIError:
        raise
    except (content.LLMError, images.ImageError, OSError) as error:
        log(f"no suitable diagram: {error}; preparing a poll")
        try:
            poll = content.make_poll(api_key, post["text"])
        except content.APIError:
            raise
        except content.LLMError as error:
            log(f"no suitable poll: {error}")
            return None
        post.update(format="poll", text=poll["intro"], poll=poll)
        return post, {"title": "LinkedIn poll", "path": None}, ""
    post.update(image_path=picked["path"], image_title=picked["title"], image_license=picked["license"])
    return post, picked, image_alt_text(picked)


def from_inspirations(api_key: str, style: str, store: Store, recent: list[dict], deadline: float,
                      dry_run: bool = False):
    """A popular post reworked as the owner's own: (post, picked, alt), or None when none worked.

    A dry run marks nothing used or failed: the same posts stay available for the real run. A post
    judged again under newer rules keeps its new verdict either way.
    """
    def failed(key: str, reason: str) -> None:
        if not dry_run:
            store.mark_inspiration(key, "failed", reason)

    allowed = []
    for item in store.inspirations("allowed", inspire.MAX_AGE_DAYS, limit=INSPIRATION_POOL):
        if inspire.needs_judging(item):
            # Allowed under older rules: judged again, and left out when the current rules forbid it.
            try:
                verdict = inspire.analyze(api_key, item)
            except content.APIError:
                raise
            except content.LLMError as error:
                log(f"could not judge the post by {item['author']} again: {error}")
                continue
            store.judge_inspiration(item["key"], verdict["allowed"], verdict["reason"], verdict["analysis"],
                                    verdict.get("content_key", ""))
            if not verdict["allowed"]:
                log(f"blocked under the current rules: {item['author']}: {verdict['reason']}")
                continue
            item["analysis"] = verdict["analysis"]
        allowed.append(item)
    # A post whose own image can go with it needs no image search, the step most others fail at,
    # so those go first; within each kind the most popular post goes first.
    allowed.sort(key=lambda item: not inspire.image_reusable(item))
    for item in allowed[:INSPIRATION_ATTEMPTS]:
        if time.monotonic() >= deadline:
            return None
        reused = inspire.image_reusable(item)
        analysis = item["analysis"]
        marked = inspire.needs_diagram(item)
        mode = "its image" if reused else "original diagram" if marked else "image search"
        log(f"adapting the post by {item['author']} ({item['reactions']}/{item['comments']}, {item['media']}, "
            f"{mode}): {analysis.get('idea', '')}")
        try:
            draft = inspire.write(api_key, style, item, recent)
        except content.APIError:
            raise
        except content.LLMError as error:
            log(f"no good text: {error}")
            failed(item["key"], str(error))
            continue
        log(f"text: {len(draft['text'])} chars, critic: {draft['critic'].get('scores')}")
        post = {"topic": draft["topic"], "format": "adapted", "text": draft["text"], "inspiration": item["key"]}
        if reused:
            # The original's image, checked for topic and author marks; the source post is kept for the record.
            picked = {"title": "image of the original post", "path": item["media_path"],
                      "relevance": item["analysis"].get("media_what", ""), "page_url": item["link"]}
            post.update(image_path=picked["path"], image_title=picked["title"], image_page=item["link"],
                        image_credit="", image_license="")
            return post, picked, image_alt_text(picked)

        if marked:
            result = original_or_poll(api_key, post, analysis.get("media_what", ""))
            if result:
                return result
            failed(item["key"], "no suitable diagram or poll")
            continue

        def vision(path, subject, _title=draft["topic"]):
            return content.vision_check(api_key, path, f"{_title}. {subject}")

        try:
            found = images.find_image(draft["topic"], draft["image_queries"], IMAGE_DIR, vision)
        except images.ImageError as error:
            log(f"no usable image: {error}")
            result = original_or_poll(api_key, post)
            if result:
                return result
            failed(item["key"], f"no image: {error}")
            continue
        post.update(image_path=found["path"], image_title=found["title"], image_page=found.get("page_url", ""),
                    image_credit=found.get("credit", ""), image_license=found.get("license", ""))
        return post, found, image_alt_text(found)
    return None


# A post that did go out can take a while to show on the activity page; only a look-up this long
# after the press may conclude that it did not go out.
SETTLE_AFTER_SECONDS = 20 * 60


def _age_seconds(stamp: str) -> float:
    try:
        return time.time() - datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        return float("inf")


def settle_unconfirmed(store: Store) -> None:
    """Look up posts whose Post press was not confirmed: published ones are marked so, the rest failed.

    A run that failed around the Post press is retried by systemd; this keeps the retry from
    publishing a second post when the first one did go out. A post is taken as not published only
    when a look-up SETTLE_AFTER_SECONDS after the press does not find it; a younger one stops the run
    so systemd looks again later. Other errors propagate the same way.
    """
    pending = store.unconfirmed()
    if not pending:
        return
    tidy_tabs.main([])
    session = cdp.attach()
    try:
        known = store.known_urls()
        for post in pending:
            try:
                url = linkedin_ui.latest_post_url(session, post["text"])
                if url in known:
                    raise linkedin_ui.PostNotFound(f"the matching card is an older post: {url}")
            except linkedin_ui.PostNotFound:
                if _age_seconds(post["created_at"]) < SETTLE_AFTER_SECONDS:
                    raise linkedin_ui.PublishError(
                        f"post {post['id']} is not on the activity page yet; looking again on the next try")
                store.mark_failed(post["id"])
                log(f"post {post['id']} was not published after all; a new one may go out")
                continue
            store.mark_published(post["id"], url)
            log(f"post {post['id']} was published although the page did not confirm it: {url}")
    finally:
        session.close()


def publish(args) -> None:
    store = Store(DB_FILE)
    if not args.dry_run:
        if store.unconfirmed():
            with browser_lock(timeout=PUBLISH_LOCK_WAIT_SECONDS):
                settle_unconfirmed(store)
        if store.published_on(time.strftime("%Y-%m-%d")):
            # One post a day: a retry after a run that did publish must not add a second one.
            log("a post already went out today; nothing more to publish")
            return
    api_key = content.read_api_key(key_file())
    style = load_style()
    recent = store.recent(10)
    deadline = time.monotonic() + TOPIC_SEARCH_SECONDS

    chosen = None
    if not (args.topic or args.format or getattr(args, "no_inspired", False)):
        chosen = from_inspirations(api_key, style, store, recent, deadline, dry_run=args.dry_run)
    if chosen is None:
        chosen = from_topics(args, api_key, style, store, recent, deadline)
    post, picked, alt = chosen
    review_text = post["text"]
    if "poll" in post:
        review_text = "\n".join([review_text, post["poll"]["question"], *post["poll"]["options"]])
    elif picked.get("license") == "original":
        review_text += "\n" + alt
    verdict = policy.judge(api_key, "post", review_text, post["topic"])
    if not verdict["allow"]:
        log(f"post skipped by policy: {verdict['category']} ({verdict['reason']})")
        return
    # Writing and image search above run without the lock; only the browser part holds it,
    # so invitations are not kept waiting while the model drafts and judges.
    with browser_lock(timeout=PUBLISH_LOCK_WAIT_SECONDS):
        publish_in_browser(args, store, post, picked, alt)


def from_topics(args, api_key: str, style: str, store: Store, recent: list[dict], deadline: float):
    """A post on a topic from topics.txt with a found image: (post, picked, alt)."""
    topics = load_topics()
    top = store.ranked(3)
    insight = store.latest_insight()
    draft = picked = None
    tried: set[str] = set()
    for attempt in range(TOPIC_ATTEMPTS):
        if time.monotonic() >= deadline:
            log(f"stopped after {attempt} topics: the search took {TOPIC_SEARCH_SECONDS // 60} minutes")
            break
        # A topic that failed in this run (text or image) is not picked again in the same run.
        fresh = [item for item in topics if item[1] not in tried]
        if not fresh:
            log(f"every one of the {len(topics)} topics was tried in this run")
            break
        fmt, topic, image_query = choose_topic(store, fresh, args.topic if attempt == 0 else None, args.format)
        tried.add(topic)
        fmt = vary_format(fmt, args.format)
        log(f"[{attempt + 1}/{TOPIC_ATTEMPTS}] topic: {topic} [{fmt}]")
        try:
            candidate = content.generate(api_key, style, topic, fmt, recent, top, insight)
        except content.APIError:
            # An outage is not a weak text: stop the run with that error instead of trying more topics.
            raise
        except content.LLMError as error:
            log(f"no good text: {error}")
            continue
        log(f"text: {len(candidate['text'])} chars, critic: {candidate.get('critic', {}).get('scores')}, "
            f"image queries: {candidate['image_queries']}")

        def vision(path, subject, _draft=candidate, _topic=topic):
            return content.vision_check(api_key, path, f"{_draft.get('topic_title') or _topic}. {subject}")

        queries = ([image_query] if image_query else []) + candidate["image_queries"]
        try:
            found = images.find_image(candidate.get("topic_title") or topic, queries, IMAGE_DIR, vision)
        except images.ImageError as error:
            log(f"no usable image: {error}")
            result = original_or_poll(api_key, {"topic": topic, "format": candidate["format"],
                                                "text": candidate["text"].strip()})
            if result:
                return result
            store.record_topic_failure(topic)
            continue
        draft, picked = candidate, found
        break
    if not draft or not picked:
        raise SystemExit("no suitable illustrated post or poll")

    log(f"image: {picked['title']} ({picked['source']}, {picked['license']}) match={picked.get('relevance')}")

    text = draft["text"].strip()
    post = {
        "topic": draft["topic"].split(" | ")[0].strip(), "format": draft["format"], "text": text,
        "image_path": picked["path"], "image_title": picked["title"],
        "image_page": picked.get("page_url", ""), "image_credit": picked.get("credit", ""),
        "image_license": picked.get("license", ""),
    }
    return post, picked, image_alt_text(picked)


def publish_in_browser(args, store: Store, post: dict, picked: dict, alt: str) -> None:
    # Under the lock: one tab left and the browser answering, however long the wait for the lock was.
    tidy_tabs.main([])
    session = cdp.attach()
    try:
        # The draft row is written only once the browser is ours: a busy lock or a browser that cannot
        # be attached leaves no row behind, so the topic is not counted as used.
        if not args.dry_run and store.published_on(time.strftime("%Y-%m-%d")):
            # Checked again under the lock: a run started by hand may have published meanwhile.
            log("a post already went out today; nothing more to publish")
            return
        if not args.dry_run and store.unconfirmed():
            # A run started by hand left a post unconfirmed while this one waited: look it up first.
            raise linkedin_ui.PublishError("a post became unconfirmed meanwhile; the next try looks it up first")
        post_id = store.save_draft(post)
        if not args.dry_run:
            # Marked before the press: if the job dies around it, the next try looks the post up first.
            store.mark_unconfirmed(post_id)
        text = post["text"]
        attachment = {"poll": post["poll"]} if "poll" in post else {}
        try:
            if args.dry_run:
                linkedin_ui.prepare(session, text, picked["path"], alt, **attachment)
                url = ""
            else:
                url = linkedin_ui.publish(session, text, picked["path"], alt, **attachment)
        except linkedin_ui.PublishUnconfirmed:
            Recorder("publish", DIAGNOSTICS_DIR).capture(session, "publish-unconfirmed")
            store.mark_unconfirmed(post_id)
            if post.get("inspiration"):
                # The post may be out: its source is never used again, whatever the look-up finds.
                store.mark_inspiration(post["inspiration"], "used")
            raise
        except Exception as error:
            Recorder("publish", DIAGNOSTICS_DIR).capture(session, "publish-failed")
            store.mark_failed(post_id)
            if post.get("inspiration") and not args.dry_run:
                store.mark_inspiration(post["inspiration"], "failed", f"publishing: {error}")
            raise
        if args.dry_run:
            DRAFT_DIR.mkdir(parents=True, exist_ok=True)
            shot = DRAFT_DIR / f"draft-{int(time.time())}.png"
            session.screenshot(str(shot))
            session.navigate(page.FEED_URL)
            print(json.dumps({"status": "dry_run", "post_id": post_id, "screenshot": str(shot),
                              "text": text, "image": picked["title"], "alt": alt, **attachment,
                              "image_page": picked.get("page_url", "")}, ensure_ascii=False, indent=2))
            return
        # From here the post is on LinkedIn: it stays published even if its URL is not found yet.
        store.mark_published(post_id, url)
        if post.get("inspiration"):
            store.mark_inspiration(post["inspiration"], "used")
        if not url:
            try:
                url = linkedin_ui.latest_post_url(session, text)
                store.set_url(post_id, url)
            except Exception as error:  # noqa: BLE001 - metrics will look for it again
                log(f"published, URL not found yet: {error}")
        print(json.dumps({"status": "published", "post_id": post_id, "url": url,
                          "text": text, "image": picked["title"], **attachment}, ensure_ascii=False, indent=2))
    finally:
        session.close()


def metrics(args) -> None:
    store = Store(DB_FILE)
    session = cdp.attach()
    recorder = Recorder("metrics", DIAGNOSTICS_DIR)
    updated = []
    try:
        for post in store.published_without_url(args.days):
            try:
                store.set_url(post["id"], linkedin_ui.latest_post_url(session, post["text"]))
            except Exception as error:  # noqa: BLE001 - try again on the next run
                log(f"URL of post {post['id']} still not found: {error}")
        for post in store.posts_to_measure(args.days):
            if not post.get("linkedin_url"):
                continue
            try:
                data = linkedin_ui.read_metrics(session, post["linkedin_url"])
            except Exception as error:  # noqa: BLE001 - one bad page must not stop the batch
                log(f"metrics failed for post {post['id']}: {error}")
                recorder.capture(session, "metrics-failed")
                continue
            store.add_metrics(post["id"], data["reactions"], data["comments"], data["reposts"])
            updated.append({"post_id": post["id"], **data})
    finally:
        session.close()
    print(json.dumps({"status": "ok", "measured": updated}, ensure_ascii=False, indent=2))


def insights(args) -> None:
    store = Store(DB_FILE)
    api_key = content.read_api_key(key_file())
    ranked = store.ranked(12)
    if len(ranked) < 3:
        print(json.dumps({"status": "skipped", "reason": "not enough measured posts"}, ensure_ascii=False))
        return
    note = content.learn(api_key, ranked)
    store.set_insight(note)
    print(json.dumps({"status": "ok", "insight": note}, ensure_ascii=False, indent=2))


def engage(args) -> None:
    from runner.poster import engage as engage_job

    engage_job.run(args, store=Store(DB_FILE), api_key=content.read_api_key(key_file()), style=load_style(),
                   diagnostics_dir=DIAGNOSTICS_DIR)


def status(args) -> None:
    store = Store(DB_FILE)
    rows = []
    for post in store.recent(10):
        metric = store.latest_metrics(post["id"])
        rows.append({
            "id": post["id"], "status": post["status"], "format": post["format"],
            "topic": post["topic"], "published_at": post["published_at"],
            "reactions": metric.get("reactions", 0), "comments": metric.get("comments", 0),
            "url": post.get("linkedin_url"),
        })
    print(json.dumps({"stats": store.stats(), "posts": rows,
                      "insight": store.latest_insight()}, ensure_ascii=False, indent=2))


def image_alt_text(picked: dict) -> str:
    """Alt text for the image. It carries the licence credit instead of the post body."""
    title = re.sub(r"^File:", "", str(picked.get("title", ""))).strip()
    title = re.sub(r"\.(jpe?g|png|webp|gif)$", "", title, flags=re.IGNORECASE).replace("_", " ")
    description = (picked.get("relevance") or "").strip() or title
    parts = [description]
    if picked.get("credit"):
        parts.append(picked["credit"])
    elif picked.get("source"):
        parts.append(f"Source: {picked['source']}")
    return ". ".join(part.rstrip(".") for part in parts if part)[:900]


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(prog="server_runner.py post", description="Technical LinkedIn posting pipeline")
    commands = parser.add_subparsers(dest="command", required=True)
    pub = commands.add_parser("publish", help="Write and publish one post")
    pub.add_argument("--dry-run", action="store_true", help="fill the composer but do not publish")
    pub.add_argument("--topic", help="force a topic (substring match)")
    pub.add_argument("--format", choices=content.FORMATS, help="force a post format")
    pub.add_argument("--no-inspired", action="store_true", help="write from topics.txt only")
    pub.set_defaults(func=publish)
    col = commands.add_parser("collect", help="Find popular posts and judge them for reworking as own posts")
    col.set_defaults(func=collect)
    met = commands.add_parser("metrics", help="Read reactions and comments for published posts")
    met.add_argument("--days", type=int, default=21)
    met.set_defaults(func=metrics)
    ins = commands.add_parser("insights", help="Rebuild the learned pattern note")
    ins.set_defaults(func=insights)
    eng = commands.add_parser("engage", help="Reply to comments on own posts, like or comment on feed posts")
    eng.add_argument("--dry-run", action="store_true", help="go up to the send button, send and record nothing")
    eng.set_defaults(func=engage)
    sta = commands.add_parser("status", help="Show the latest posts")
    sta.set_defaults(func=status)
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
