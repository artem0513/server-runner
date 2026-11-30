"""Reply to comments under the owner's posts, and like or comment on other people's feed posts.

Limits per day keep the account looking like a person: a few replies and comments, some likes.
Every comment or post is handled once (its URN or fingerprint is recorded, also when skipped).
With --dry-run the browser goes up to the send button and nothing is recorded.
"""

import json
import random
import sys
import time

from runner.browser import cdp, linkedin_engage, tidy_tabs
from runner.browser.diagnostics import Recorder
from runner.browser.lock import browser_lock
from runner.poster import content
from runner.poster.store import EngagementLog, Store

MAX_REPLIES_PER_DAY = 5
MAX_COMMENTS_PER_DAY = 3
MAX_LIKES_PER_DAY = 10
# Own posts younger than this get their new comments answered.
OWN_POST_DAYS = 14
# Feed posts looked at per run; each costs a model call.
FEED_ITEMS = 12
# Pause between actions, seconds: people do not reply to five comments in five seconds.
ACTION_PAUSE_SECONDS = (40, 160)
# Engagement is the least urgent job: it gives up after this wait for the browser.
ENGAGE_LOCK_WAIT_SECONDS = 1800


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def pause(enabled: bool) -> None:
    if enabled:
        time.sleep(random.uniform(*ACTION_PAUSE_SECONDS))


def answer_comments(session, store: Store, engaged: EngagementLog, api_key: str, style: str,
                    dry_run: bool, recorder: Recorder, pauses: bool) -> list[dict]:
    done = []
    left = MAX_REPLIES_PER_DAY - engaged.count_today("reply")
    for post in store.posts_to_measure(OWN_POST_DAYS):
        if left <= 0 or not post.get("linkedin_url"):
            continue
        owner, comments = linkedin_engage.read_comments(session, post["linkedin_url"])
        for item in comments:
            if left <= 0:
                break
            if item["reply"] or not item["author"] or item["author"] == owner or engaged.seen(item["urn"]):
                continue
            decision = content.decide_reply(api_key, style, post["text"], item["author"], item["text"])
            text = decision["text"]
            if decision["action"] != "reply" or not content.check_engage_text(api_key, item["text"], text):
                if not dry_run:
                    engaged.record(item["urn"], "skip", item["author"])
                done.append({"kind": "skip", "author": item["author"]})
                continue
            try:
                ok = linkedin_engage.reply(session, item["urn"], text, dry_run=dry_run)
            except linkedin_engage.EngageError as error:
                log(f"reply to {item['author']} failed: {error}")
                recorder.capture(session, "reply-failed")
                continue
            done.append({"kind": "reply", "author": item["author"], "text": text, "sent": ok and not dry_run})
            if ok and not dry_run:
                engaged.record(item["urn"], "reply", item["author"], text)
                left -= 1
                pause(pauses)
            elif not ok:
                recorder.capture(session, "reply-unconfirmed")
    return done


def engage_feed(session, engaged: EngagementLog, api_key: str, style: str, owner: str,
                dry_run: bool, recorder: Recorder, pauses: bool) -> list[dict]:
    done = []
    comments_left = MAX_COMMENTS_PER_DAY - engaged.count_today("comment")
    likes_left = MAX_LIKES_PER_DAY - engaged.count_today("like")
    for item in linkedin_engage.feed_items(session, FEED_ITEMS):
        if comments_left <= 0 and likes_left <= 0:
            break
        if item["promoted"] or item["liked"] or item["author"] == owner or engaged.seen(item["key"]):
            continue
        decision = content.decide_post(api_key, style, item["author"], item["text"])
        head = linkedin_engage.head_of(item["text"])
        action, text = decision["action"], decision["text"]
        if action == "comment" and (comments_left <= 0 or not item["commentable"]
                                    or not content.check_engage_text(api_key, item["text"], text)):
            action = "like"  # nothing worth saying, or no comments left today: a like says enough
        if action == "like" and likes_left <= 0:
            action = "skip"
        try:
            if action == "comment":
                try:
                    ok = linkedin_engage.comment(session, item["author"], head, text, dry_run=dry_run)
                    if not ok:
                        recorder.capture(session, "comment-unconfirmed")
                except linkedin_engage.EngageError:
                    # Saved while still on the post page, before going back to the feed.
                    recorder.capture(session, "comment-failed")
                    linkedin_engage.back_to_feed(session)
                    raise
                linkedin_engage.back_to_feed(session)
                if ok and not dry_run:
                    comments_left -= 1
            elif action == "like":
                ok = linkedin_engage.like(session, item["author"], head, dry_run=dry_run)
                if ok and not dry_run:
                    likes_left -= 1
            else:
                ok = True
        except linkedin_engage.EngageError as error:
            log(f"{action} on {item['author']} failed: {error}")
            if action != "comment":
                recorder.capture(session, f"{action}-failed")
            continue
        done.append({"kind": action, "author": item["author"], "text": text if action == "comment" else "",
                     "sent": ok and not dry_run and action != "skip"})
        if not dry_run and ok:
            engaged.record(item["key"], action, item["author"], text if action == "comment" else "")
            if action != "skip":
                pause(pauses)
        elif not ok and action != "comment":
            recorder.capture(session, f"{action}-unconfirmed")
    return done


def run(args, *, store: Store, api_key: str, style: str, diagnostics_dir) -> dict:
    engaged = EngagementLog(store)
    recorder = Recorder("engage", diagnostics_dir)
    pauses = not args.dry_run
    with browser_lock(timeout=ENGAGE_LOCK_WAIT_SECONDS):
        tidy_tabs.main([])
        session = cdp.attach()
        try:
            replies = answer_comments(session, store, engaged, api_key, style, args.dry_run, recorder, pauses)
            owner = ""
            own = [post for post in store.posts_to_measure(OWN_POST_DAYS) if post.get("linkedin_url")]
            if own:
                owner, _ = linkedin_engage.read_comments(session, own[0]["linkedin_url"])
            feed = engage_feed(session, engaged, api_key, style, owner, args.dry_run, recorder, pauses)
        finally:
            session.close()
    result = {"status": "dry_run" if args.dry_run else "ok", "replies": replies, "feed": feed}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result
