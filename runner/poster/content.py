"""Post text generation and the learning loop on the DeepSeek API."""

import base64
import json
import os
import re
from pathlib import Path

import requests

API_BASE = "https://api.deepseek.com"
MODEL = "deepseek-flash"
TIMEOUT = 240

FORMATS = (
    "diagram",     # explains how something works, with a diagram
    "story",       # production incident / debugging tale
    "hot_take",    # an opinion that invites disagreement
    "mini_lesson", # one concrete technique with a code-level detail
    "riddle",      # interview puzzle, asks the audience for the answer
)

RULES = """\
You write short technical LinkedIn posts for the account owner. The voice notes in the
prompt define who they are, what they build and how they sound; follow them over your
own taste, and never invent a persona that the notes do not describe.

Hard rules:
- English only.
- 450-850 characters total. Short paragraphs separated by a blank line. No walls of text.
- First line is a hook: a claim, a number, a mistake, or a question. No "In today's world".
- One concrete idea per post. Name the technology, the failure mode and the trade-off.
- No links, no emoji, no "game-changer", no "delve", no listicle numbering, no hashtags
  inside the body. At most two hashtags at the very end.
- If the format is riddle: describe a real interview puzzle, give exactly one hint,
  ask readers to answer in the comments.
- No formulas, no notation chains, no pseudo-math lines. Nothing like
  "Q x K^T -> scale by sqrt(d) -> softmax". Nobody reads them on LinkedIn. Explain the
  mechanism in plain sentences instead; if an idea only survives as an equation, drop it.
- Concrete questions about code are welcome ("what does this line actually do?"), but
  ask them in words, not as a code dump.
- Every post ends with a genuine question to the audience.
- Never invent benchmarks, clients, or personal metrics. Experience can be described
  in general terms ("I have seen", "in my experience"), never with fake numbers.
Return a JSON object only."""

POST_SCHEMA = """\
{"topic_title": "short topic name",
 "format": "diagram|story|hot_take|mini_lesson|riddle",
 "text": "the post, with \\n\\n between paragraphs",
 "image_query": "3-6 English words for finding a REAL diagram or photo on Wikimedia Commons",
 "image_queries": ["two or three alternative English search phrases"]}"""

VISION_PROMPT = """You are checking an image for a technical LinkedIn post about: {topic}.

The image must genuinely illustrate that topic: a diagram, schema, photo of the relevant
technology, or a picture of the concrete subject the post talks about. Reject anything from
a different domain even when it looks technical: an airline reservation diagram does not
illustrate microservices, a city map does not illustrate a network, a portrait does not
illustrate a riddle. Reject logos, memes, decorative art, and screenshots with unreadable text.
When in doubt, answer false.

Answer with JSON only: {{"relevant": true|false, "what": "max 12 words describing the image",
"why": "max 20 words explaining the verdict"}}"""


class LLMError(RuntimeError):
    pass


def read_api_key(key_file: Path | None) -> str:
    value = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if value:
        return value
    if key_file:
        try:
            value = Path(key_file).read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
    if not value:
        raise LLMError("no DeepSeek API key: pass a key file or set DEEPSEEK_API_KEY")
    return value


def _post(api_key: str, payload: dict) -> dict:
    response = requests.post(
        f"{API_BASE}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload, timeout=TIMEOUT,
    )
    if response.status_code != 200:
        raise LLMError(f"DeepSeek HTTP {response.status_code}: {response.text[:300]}")
    return response.json()


def _content(answer: dict) -> str:
    choices = answer.get("choices") or []
    if not choices:
        raise LLMError("DeepSeek returned no choices")
    message = choices[0].get("message") or {}
    text = (message.get("content") or "").strip()
    if not text:
        raise LLMError("DeepSeek returned an empty message")
    return text


def _json_block(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise LLMError(f"no JSON object in answer: {text[:200]}")
    try:
        return json.loads(text[start:end + 1])
    except ValueError as error:
        raise LLMError(f"invalid JSON from model: {error}") from None


_FORMULA_TOKENS = ("->", "=>", "^T", "√", "∑", "≈", "×", "softmax(", "sqrt(", "log(", "O(n", "σ(")


def looks_like_formula(line: str) -> bool:
    """A short line that is mostly symbols is a formula, and formulas do not belong in a post."""
    line = line.strip()
    if not line or len(line.split()) > 12:
        return False
    if not any(token in line for token in _FORMULA_TOKENS):
        return False
    letters = sum(character.isalpha() for character in line)
    return letters / max(1, len(line)) < 0.62


def strip_formulas(text: str) -> str:
    kept = [line for line in text.splitlines() if not looks_like_formula(line)]
    cleaned = "\n".join(kept)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def generate(api_key: str, style: str, topic: str, fmt: str, recent: list[dict],
             top: list[dict], insight: str) -> dict:
    history = "\n".join(
        f"- [{post['format']}] {post['topic']}: {post.get('metrics', {}).get('reactions', 0)} reactions, "
        f"{post.get('metrics', {}).get('comments', 0)} comments. Opening: {post['text'][:90]!r}"
        for post in recent[:8]
    ) or "- none yet, this is one of the first posts"
    winners = "\n\n".join(
        f"({post.get('metrics', {}).get('reactions', 0)} reactions, {post.get('metrics', {}).get('comments', 0)} comments)\n{post['text']}"
        for post in top[:3]
    ) or "No performance data yet."
    prompt = f"""Write today's post.

Style notes from the author (follow them over your own taste):
{style}

Requested topic: {topic}
Requested format: {fmt}

What the account published lately (do not repeat these openings or topics):
{history}

Best performing posts so far:
{winners}

Learned pattern from the analytics of this account:
{insight or "No conclusions yet."}

Return exactly this JSON shape:
{POST_SCHEMA}"""
    answer = _post(api_key, {
        "model": MODEL,
        "messages": [{"role": "system", "content": RULES}, {"role": "user", "content": prompt}],
        "max_tokens": 2500,
        "response_format": {"type": "json_object"},
    })
    data = _json_block(_content(answer))
    text = strip_formulas((data.get("text") or "").strip())
    if len(text) < 300:
        raise LLMError(f"generated post is too short: {len(text)} chars")
    if len(text) > 1400:
        raise LLMError(f"generated post is too long: {len(text)} chars")
    queries = [q for q in (data.get("image_queries") or []) if isinstance(q, str) and q.strip()]
    if data.get("image_query"):
        queries.insert(0, data["image_query"])
    if not queries:
        raise LLMError("model returned no image queries")
    data["image_queries"] = queries[:4]
    data["format"] = fmt
    data["topic"] = topic
    return data


def vision_check(api_key: str, image_path: Path, topic: str) -> tuple[bool, str]:
    payload = base64.b64encode(Path(image_path).read_bytes()).decode()
    answer = _post(api_key, {
        "model": MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": VISION_PROMPT.format(topic=topic)},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{payload}"}},
            ],
        }],
        "max_tokens": 1200,
        "response_format": {"type": "json_object"},
    })
    try:
        verdict = _json_block(_content(answer))
    except LLMError:
        return False, "no verdict"
    return bool(verdict.get("relevant")), str(verdict.get("what", ""))[:120]


def learn(api_key: str, posts: list[dict]) -> str:
    """Turn the measured posts into a short, actionable pattern note."""
    if len(posts) < 3:
        return ""
    rows = "\n\n".join(
        f"FORMAT: {post['format']} | TOPIC: {post['topic']}\n"
        f"REACTIONS: {post['metrics'].get('reactions', 0)} | COMMENTS: {post['metrics'].get('comments', 0)}\n"
        f"TEXT:\n{post['text']}"
        for post in posts[:12]
    )
    prompt = f"""Here are the latest LinkedIn posts of this account with their measured engagement.

{rows}

Write at most 5 short bullet points about what actually earns reactions and comments here:
which formats, topics, openings and lengths work, and what falls flat. Be specific and
honest; if the data is too thin, say so in one sentence. Plain text, no preamble."""
    answer = _post(api_key, {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 900,
    })
    return _content(answer).strip()[:1500]
