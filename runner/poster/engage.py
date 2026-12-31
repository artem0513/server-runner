"""Reply to comments under the owner's posts, and like or comment on other people's feed posts.

Three phases keep the shared browser free for the other jobs:
1. look, under the browser lock: comments under the owner's recent posts, and feed posts with
   their own address (taken from the menu's copy-link item, so each post has a stable id);
2. decide, without the lock: the model writes texts, a separate check rejects generic ones;
3. act, each action under a short lock on the post's own page; pauses happen outside the lock.

Limits per day keep the account looking like a person. Every comment or post is handled once:
its id is recorded when acted on, skipped, or sent without confirmation (it may have gone out).
With --dry-run the browser goes up to the send button and nothing is recorded.
"""

import contextlib
import itertools
import json
import random
import sys
import time

from runner.browser import cdp, linkedin_engage, tidy_tabs
from runner.browser.diagnostics import Recorder
from runner.browser.lock import browser_lock
from runner.poster import content, plain
from runner.poster.store import EngagementLog, Store
from runner.scout.candidates import ANSWERS, answer_language
from runner.scout.invite_store import InviteStore

MAX_MESSAGES_PER_DAY = 10
INVITED_DAYS = 90
COURTESY_TEXTS = set(ANSWERS["courtesy"].values())
TEXT_KINDS = ("reply", "comment", "message")
MAX_REPLIES_PER_DAY = 5
MAX_COMMENTS_PER_DAY = 3
MAX_LIKES_PER_DAY = 10
# A step whose browser broke before anything was sent is tried this many times in the same run;
# attach() replaces a crashed tab, so the next attempt usually works.
STEP_ATTEMPTS = 2
# Own posts younger than this get their new comments answered.
OWN_POST_DAYS = 14
# How many of the newest own posts are opened to read the owner's name before giving up.
OWNER_NAME_POSTS = 3
# Feed posts looked at per run; each costs a page visit and a model call.
FEED_ITEMS = 12
# Pause between actions, seconds, outside the browser lock: people do not act every few seconds.
ACTION_PAUSE_SECONDS = (40, 160)
# Engagement is the least urgent job: it gives up after this wait for the browser.
ENGAGE_LOCK_WAIT_SECONDS = 1800
# Recorded for a text that may have been sent although the page did not show it in time.
UNCONFIRMED = "unconfirmed"


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def pause(enabled: bool) -> None:
    if enabled:
        time.sleep(random.uniform(*ACTION_PAUSE_SECONDS))


@contextlib.contextmanager
def Browser():  # noqa: N802 - used like a class: `with Browser() as session`
    """One locked browser visit: lock, tidy tabs, attach; release everything on exit."""
    with browser_lock(timeout=ENGAGE_LOCK_WAIT_SECONDS):
        tidy_tabs.main([])
        session = cdp.attach()
        try:
            yield session
        finally:
            try:
                session.close()
            except Exception as error:  # noqa: BLE001 - a dead socket must not keep the lock
                log(f"closing the browser session failed: {error}")


def look(store: Store, engaged: EngagementLog) -> tuple[str, list[dict], list[dict]]:
    """Phase 1, under the lock: the owner's name, new comments to consider, feed posts with ids."""
    comments, posts = [], []
    own_posts = [post for post in store.posts_to_measure(OWN_POST_DAYS) if post.get("linkedin_url")]
    with Browser() as session:
        # A post the owner deleted no longer shows its author: the next own post is tried.
        owner = ""
        for url in [post["linkedin_url"] for post in own_posts[:OWNER_NAME_POSTS]] or [""]:
            owner = linkedin_engage.owner_name(session, url)
            if owner:
                break
        if not owner:
            # Without the owner's name their own posts and comments cannot be told apart: do nothing.
            raise linkedin_engage.EngageError("could not read the owner's name")
        for post in own_posts:
            _, found = linkedin_engage.read_comments(session, post["linkedin_url"])
            for item in found:
                if item["reply"] or not item["author"] or item["author"] == owner or engaged.seen(item["urn"]):
                    continue
                comments.append(dict(item, post_url=post["linkedin_url"], post_text=post["text"]))
        # All links first, while the feed is still the one that was read: reopening the feed reorders it.
        linked = []
        for item in linkedin_engage.feed_items(session, FEED_ITEMS):
            if item["promoted"] or item["liked"] or item["author"] == owner:
                continue
            try:
                linked.append((item, linkedin_engage.post_link(session, item["author"],
                                                               linkedin_engage.head_of(item["text"]))))
            except linkedin_engage.EngageError as error:
                log(f"skipped a post by {item['author']}: {error}")
        for item, link in linked:
            try:
                url, key = linkedin_engage.open_post(session, link)
            except linkedin_engage.EngageError as error:
                log(f"skipped a post by {item['author']}: {error}")
                continue
            # Two feed items (a repost and its original) can lead to one post: act on it once.
            if not engaged.seen(key) and key not in {post["key"] for post in posts}:
                posts.append(dict(item, url=url, key=key))
    return owner, comments, posts


def leave_unread(session: cdp.Session, name: str) -> None:
    try:
        marked = linkedin_engage.mark_unread(session, name)
    except (cdp.BrowserError, OSError) as error:
        log(f"the browser broke while a conversation was marked unread: {error}")
        marked = False
    if not marked:
        log(f"the conversation with {name} could not be marked unread")


def look_at_chats(invites: InviteStore, engaged: EngagementLog) -> list[dict]:
    notes = {}
    for name, note in invites.recent_notes(INVITED_DAYS):
        notes.setdefault(name, set()).add(" ".join(note.split()))
    chats = []
    if not notes:
        return chats
    with Browser() as session:
        for index, row in enumerate(linkedin_engage.chat_rows(session)):
            if row["own"] or row["name"] not in notes:
                continue
            try:
                chat = linkedin_engage.open_chat(session, index, row["name"])
            except linkedin_engage.EngageError as error:
                log(f"skipped the conversation with {row['name']}: {error}")
                continue
            finally:
                if row["unread"]:
                    leave_unread(session, row["name"])
            said = {message["text"] for message in chat["messages"] if message["own"]}
            last = chat["messages"][-1]
            if (said & notes[row["name"]] and said <= notes[row["name"]] | COURTESY_TEXTS
                    and not last["own"] and not engaged.seen(last["urn"])):
                chats.append(dict(chat, unread=row["unread"], thanked=bool(said & COURTESY_TEXTS)))
    return chats


def plan_chats(chats: list[dict], engaged: EngagementLog, api_key: str, resume: str) -> list[dict]:
    left = MAX_MESSAGES_PER_DAY - engaged.count_today("message")
    steps = []
    for chat in chats:
        if left <= 0:
            break
        try:
            kind = content.sort_chat(api_key, chat["messages"])
        except content.APIError:
            raise
        except content.LLMError as error:
            log(f"no usable answer for the conversation with {chat['name']}: {error}")
            continue
        step = {"kind": "skip", "target": chat["messages"][-1]["urn"], "author": chat["name"]}
        if kind != "stop" and not (kind == "courtesy" and chat["thanked"]):
            if kind == "vacancy" and not resume:
                kind = "other"
            received = itertools.takewhile(lambda message: not message["own"], reversed(chat["messages"]))
            language = answer_language(" ".join(message["text"] for message in received),
                                       " ".join(message["text"] for message in chat["messages"]))
            step.update(kind="message", url=chat["url"], text=ANSWERS[kind][language], unread=chat["unread"],
                        for_owner=kind != "courtesy", file=resume if kind == "vacancy" else "")
            left -= 1
        steps.append(step)
    return steps


def plan(comments: list[dict], posts: list[dict], engaged: EngagementLog, api_key: str, style: str) -> list[dict]:
    """Phase 2, no lock: what to do with each comment and post, within today's limits."""
    left = {"reply": MAX_REPLIES_PER_DAY - engaged.count_today("reply"),
            "comment": MAX_COMMENTS_PER_DAY - engaged.count_today("comment"),
            "like": MAX_LIKES_PER_DAY - engaged.count_today("like")}
    steps = []
    for item in comments:
        if left["reply"] <= 0:
            break
        try:
            decision = content.decide_reply(api_key, style, item["post_text"], item["author"], item["text"])
            habit = plain.tell(decision["text"]) if decision["action"] == "reply" else ""
            if habit:
                # A reply worth writing came out machine-like: not recorded, so the next run writes it again.
                raise content.LLMError(f"the reply reads as machine-written: {habit}")
            approved = decision["action"] == "reply" and content.check_engage_text(api_key, item["text"], decision["text"])
        except content.APIError:
            raise  # DeepSeek is down: stop the run, nothing is known about the texts
        except content.LLMError as error:
            log(f"no usable answer for the comment by {item['author']}: {error}")
            continue  # not recorded: tried again next run
        if approved:
            steps.append({"kind": "reply", "target": item["urn"], "author": item["author"], "url": item["post_url"],
                          "text": decision["text"]})
            left["reply"] -= 1
        else:
            steps.append({"kind": "skip", "target": item["urn"], "author": item["author"]})
    for item in posts:
        if left["comment"] <= 0 and left["like"] <= 0:
            break
        try:
            decision = content.decide_post(api_key, style, item["author"], item["text"])
            action, text = decision["action"], decision["text"]
            if action == "comment" and (left["comment"] <= 0
                                        or not content.check_engage_text(api_key, item["text"], text)):
                action = "like"  # nothing worth saying, or no comments left today: a like says enough
        except content.APIError:
            raise
        except content.LLMError as error:
            log(f"no usable answer for the post by {item['author']}: {error}")
            continue
        if action == "like" and left["like"] <= 0:
            action = "skip"
        if action in left:
            left[action] -= 1
        steps.append({"kind": action, "target": item["key"], "author": item["author"], "url": item["url"],
                      "text": text if action == "comment" else ""})
    return steps


def act(steps: list[dict], engaged: EngagementLog, diagnostics_dir, dry_run: bool) -> list[dict]:
    """Phase 3: each action under its own short lock on the post's page; pauses outside the lock."""
    recorder = Recorder("engage", diagnostics_dir)
    done = []
    for step in steps:
        if step["kind"] == "skip":
            if not dry_run:
                engaged.record(step["target"], "skip", step["author"])
            done.append({"kind": "skip", "author": step["author"]})
            continue
        outcome = "broken"

        def pressed(step=step):
            # Recorded at the press: even if the job dies right after it, the text is never sent again.
            if not dry_run and step["kind"] in TEXT_KINDS:
                engaged.record(step["target"], step["kind"], step["author"], step["text"])
        for attempt in range(1, STEP_ATTEMPTS + 1):
            clicked = []
            try:
                with Browser() as session:
                    try:
                        if step["kind"] == "reply":
                            linkedin_engage.read_comments(session, step["url"])
                            ok = linkedin_engage.reply(session, step["target"], step["text"], dry_run=dry_run,
                                                       on_send=lambda: (pressed(), clicked.append(True)))
                        elif step["kind"] == "comment":
                            linkedin_engage.open_post(session, step["url"])
                            ok = linkedin_engage.comment_here(session, step["text"], dry_run=dry_run,
                                                              on_send=lambda: (pressed(), clicked.append(True)))
                        elif step["kind"] == "message":
                            ok = linkedin_engage.answer_chat(session, step["url"], step["target"], step["text"],
                                                             file=step["file"], dry_run=dry_run,
                                                             on_send=lambda: (pressed(), clicked.append(True)))
                        else:
                            linkedin_engage.open_post(session, step["url"])
                            ok = linkedin_engage.like_here(session, dry_run=dry_run)
                        if not ok:
                            recorder.capture(session, f"{step['kind']}-unconfirmed")
                    except linkedin_engage.EngageError:
                        recorder.capture(session, f"{step['kind']}-failed")
                        raise
                    finally:
                        if step["kind"] == "message" and (step["for_owner"] if clicked else step["unread"]):
                            leave_unread(session, step["author"])
            except linkedin_engage.EngageError as error:
                # Raised before anything was sent (no button, no editor): try again another day.
                log(f"{step['kind']} for {step['author']} failed: {error}")
                outcome = "failed"
                break
            except (cdp.BrowserError, OSError) as error:
                # The browser broke mid-step. Once the send button was clicked the text may be out: never resend it.
                log(f"{step['kind']} for {step['author']} broke off (attempt {attempt}): {error}")
                if clicked:
                    if not dry_run and step["kind"] in TEXT_KINDS:
                        engaged.record(step["target"], step["kind"], step["author"], step["text"])
                        engaged.record(step["target"] + "#" + UNCONFIRMED, UNCONFIRMED, step["author"], step["text"])
                    break
                # Before that click nothing left the page: the next attempt gets a working tab from attach().
                continue
            outcome = "done"
            break
        if outcome != "done":
            continue
        done.append({"kind": step["kind"], "author": step["author"], "text": step.get("text", ""),
                     "sent": ok and not dry_run})
        if dry_run:
            continue
        if ok:
            engaged.record(step["target"], step["kind"], step["author"], step.get("text", ""))
        elif step["kind"] in TEXT_KINDS:
            # The text may have gone out although the page did not show it: never send it twice.
            engaged.record(step["target"], step["kind"], step["author"], step["text"])
            engaged.record(step["target"] + "#" + UNCONFIRMED, UNCONFIRMED, step["author"], step["text"])
        pause(True)
    return done


def run(args, *, store: Store, invites: InviteStore, resume: str, api_key: str, style: str, diagnostics_dir) -> dict:
    engaged = EngagementLog(store)
    owner, comments, posts = look(store, engaged)
    try:
        chats = look_at_chats(invites, engaged)
    except (linkedin_engage.EngageError, cdp.BrowserError, OSError) as error:
        log(f"no conversations read: {error}")
        chats = []
    steps = plan_chats(chats, engaged, api_key, resume) + plan(comments, posts, engaged, api_key, style)
    done = act(steps, engaged, diagnostics_dir, args.dry_run)
    result = {"status": "dry_run" if args.dry_run else "ok", "owner": owner, "done": done}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result
