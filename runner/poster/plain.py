"""Plain, human writing for every text the bot writes: the rules for the model and a local check.

Adapted from the STE80 humanizer method (MIT licence, see README): remove the habits readers
recognise as machine writing, then keep one idea per sentence in short, active sentences.
"""

import re

RULES = """\
Write like a careful engineer, not like an AI assistant:
- State the point directly. No "not X but Y" or "it's not just X, it's Y" contrasts, no staged
  run-ups ("Here's the thing", "Let's dive in"), no one-line closers that repeat the point
  ("That's the real win."), no arguing with an objection nobody made.
- One idea per sentence, mostly short sentences, active voice with a named actor, simple tenses.
- Plain words: use, help, start, show, important, not leverage, utilize, facilitate, commence,
  showcase, crucial, pivotal, robust, seamless, delve, landscape, tapestry, testament, meticulous,
  intricate, groundbreaking, world-class, game-changer. No "at its core" or "to be clear".
- No em or en dashes anywhere, also not in number ranges (write "3 to 5"). Use a period, comma,
  colon or parentheses. No semicolons.
- No lists of three adjectives or three parallel examples unless the meaning has exactly three parts.
- No inflated significance ("a pivotal moment", "the future looks bright") and no borrowed authority
  ("experts say"). Keep the concrete fact and stop there.
- No chatbot leftovers ("Great question", "I hope this helps", "Let me know").
"""

# Text the check rejects: punctuation, stock words and staged phrases from the rules above.
_DASHES = ("—", "–", " -- ")
# Models write both straight and curly apostrophes.
_Q = "['\u2019]?"
_WORDS = re.compile(
    r"\b(delve[sd]?|delving|leverag(?:e|es|ed|ing)|robust|seamless(?:ly)?|crucial|pivotal|showcas(?:e|es|ed|ing)|"
    r"tapestry|testament|meticulous(?:ly)?|intricate|utiliz(?:e|es|ed|ing)|game[- ]changer|groundbreaking|"
    r"world[- ]class)\b", re.IGNORECASE)
_PHRASES = re.compile(
    r"\bnot (?:just|only|merely) [^.!?]{1,80}?,? but\b|"
    rf"\b(?:it{_Q}s|it is|this is|that is) not [^.!?]{{1,60}}?, (?:but|it{_Q}s|it is)\b|"
    r"\bnot because [^.!?]{1,60}?, but because\b|"
    rf"\bisn{_Q}t about [^.!?]{{1,60}}?[.,] it{_Q}s about\b|"
    rf"here{_Q}s the thing|let that sink in|let{_Q}s dive|at its core|the real question is|"
    rf"i hope this helps|great question|to be clear,|in today{_Q}s (?:fast[- ]paced )?world",
    re.IGNORECASE)


def tell(text: str) -> str:
    """The first machine-writing habit found in the text, or "" when there is none."""
    if any(dash in text for dash in _DASHES):
        return "an em or en dash"
    if ";" in text:
        return "a semicolon"
    found = _WORDS.search(text) or _PHRASES.search(text)
    if found:
        return f"the stock phrase {found.group(0)!r}"
    return ""
