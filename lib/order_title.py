"""One task, one result: finds the word that joins two results in a task's title."""
from __future__ import annotations

import re

_VERB = "(?:auto-)?(?:%s)" % "|".join("""
add allow audit badge build cap change check clean convert create cut deliver demo deploy design diagnose dismiss
document draw drop eliminate enable ensure extend find finish fix give implement improve install investigate keep let
make merge migrate mix move open park play port post prefer prevent publish put re-?mix re-?render rebuild recover
redesign reduce refactor remove rename render repair replace research restore rewrite run send set share ship show
speed split start stop switch sync teach test track tune turn update upgrade upload use verify wire write
""".split())
_SUBJECT = "(?:its?|the|an?|his|her|their|they|every|each|all|no|any|one|this|that|he|she|you|nothing)"
# Asides and quoted names say nothing about how many results there are.
_ASIDE_RE = re.compile(r"\([^()]*\)|\"[^\"]*\"|\u201c[^\u201d]*\u201d|`[^`]*`")
_JOIN_RE = re.compile(r"(,)?\s+(?:and then|and also|and|&|plus|then|also)\s+")


def joins_two_results(title: str) -> str:
    """The joint between two results in TITLE, or "".

    Two results are two whole sentences ("the mix is louder, and its reverb is shorter") or two things to do to
    different objects ("fix the menu and ship the app"). "Find and fix the click" and "on phone and desktop" are one.
    """
    text = _ASIDE_RE.sub("", title).strip()
    if m := re.search(r";\s+\S+", text):
        return m.group()
    for m in re.finditer(r"\s\+\s+(\S+)(\s+\S+)?(\s+\S+)?", text):
        if m.group(3) or re.match(_VERB + r"\b", m.group(1)):
            return m.group().strip()
    for m in _JOIN_RE.finditer(text):
        left, right = re.split(r":\s", text[:m.start()])[-1].strip(), text[m.end():]
        two_clauses = m.group(1) and "," not in left and re.match(_SUBJECT + r"\b", right)
        two_actions = (len(left.split()) > 1 and len(right.split()) > 1
                       and re.match(_VERB + r"\b", left, re.I) and re.match(_VERB + r"\b(?!-)", right))
        if two_clauses or two_actions:
            return f"{m.group().strip()} {right.split()[0]}"
    return ""
