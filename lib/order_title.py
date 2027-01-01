"""A title is one action: it starts with the verb that says what gets done, and names one result."""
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


GOOD_TITLE = "Ensure every deploy can log into its server"
_ACTIONS = frozenset("""
abort accept access account achieve acknowledge act activate adapt add address adjust adopt advance advertise aim alert
align allow amend analyse analyze animate announce annotate answer anticipate apply appoint approve archive arrange ask
assemble assert assess assign attach attempt attend audit authenticate authorize automate average avoid award back
backfill backport bake balance ban base batch begin benchmark bind blend block blur boil book boost boot borrow bound
branch brand break brief brighten bring broadcast browse buffer build bump bundle burn buy bypass cache calculate
calibrate call cancel cap caption capture carry cast catch categorize center centralize centre certify chain change
charge chart chase check choose claim clarify classify clean clear click clip clone close cluster coach coalesce code
collapse collect color colour combine come commission commit communicate compact compare compensate compile complete
compose compress compute conceal condense configure confirm conform connect conserve consider consolidate construct
contact contain continue control convert convince cook cool coordinate copy correct count cover craft crawl create credit
crop cross curate customize cut darken deactivate deal debounce debug decide declare declutter decode decouple decrease
dedupe deduplicate deepen default defend defer define delay delegate delete deliver demo demonstrate demote denoise
deny deploy deprecate derive describe design detach detect determine develop diagnose diff differentiate digitize dim
direct disable disallow discard disclose disconnect discover discuss dismiss dispatch display distinguish distribute
ditch divide do dock document double download downgrade draft drain draw dress drive drop duck dump duplicate earn ease
edit educate elevate eliminate embed emit empty emulate enable encode encourage encrypt end enforce engage enhance
enlarge enqueue enrich ensure enter equalize erase escalate escape establish estimate evaluate even examine exclude
execute exempt expand expect expire explain explore export expose express extend extract fade fail favor feature feed
fetch file fill filter finalize find finish fit fix flag flatten flip flush focus fold follow forbid force forecast
forget fork form format forward frame free freeze fund fuse gate gather generate get give go grab grade grant graph
group grow guarantee guard guide halt halve handle hang harden harmonize hash have head hear heat help hide highlight
hint hire hold honor honour hook host humanize hunt identify ignore illustrate implement import improve include increase
index infer inform inherit initialize inject insert inspect install instruct instrument integrate intercept interleave
interpolate interview introduce invent invert investigate invite invoice invoke isolate issue iterate join judge jump
justify keep kill know label land launch lay lead learn leave lengthen let level leverage lift light lighten limit line
link list listen load localize locate lock log look loop lose lower magnify mail maintain make manage map mark mask
master match maximize mean measure memoize merge migrate mimic minify minimize mirror mix mock model modernize modify
monitor mount move multiply mute name narrow negotiate nest normalize note notify number obey observe obtain offer
offload omit open operate optimize order organize orient outline output overhaul overlap overlay override overwrite own
pace pack package pad paginate paint pair pan parallelize park parse pass paste patch pause pay perfect perform permit
persist personalize pick pilot pin pipe pitch place plan play plot plug point polish poll pool populate port pose
position post postpone practice precompute predict prefer prefetch prefix prepare present preserve press prevent preview
price print prioritize probe process produce profile program project promote prompt propagate propose protect prototype
prove provide prune publish pull punch purchase purge push put qualify quantify quarantine query question queue quiet
quit quote raise randomize rank rate reach react read realign rebalance rebase rebuild recalculate receive recognize
recommend reconcile reconnect record recover recreate recruit recycle redact redesign redirect reduce refactor refer
refine reflect refresh refund refuse register regress regroup reject relate relax release relieve reload relocate rely
remember remind remove rename render renew reorder reorganize repair repeat replace reply report represent reproduce
request require rescue research reserve reset reshape resize resolve respect respond restart restore restrict
restructure resume retain retire retouch retrieve retry return reuse reveal reverse revert review revise revive revoke
reward rewrite ride roll rotate round route run sample sandbox sanitize save say scale scan schedule score scrape scroll
seal search secure see seed select sell send separate serialize serve set settle shape share sharpen shave shed shift
ship shorten shoot show shrink shut sign signal silence simplify simulate sing single sit size skip sleep slice slim
slow smooth snap snapshot soften solve sort sound source space spawn specify speed spell spend split spot spread stabilise
stabilize stack stage stagger standardize start state stay steady steer step stop store straighten stream strengthen
stress stretch strip structure study style submit subscribe substitute subtract suggest summarize supply support suppress
surface survey suspend swap sweep swipe switch sync synchronize synthesize systematize tackle tag tail take talk tame
tap target teach tell terminate test thank throttle throw tidy tie tighten time toggle tolerate tone track train
transcode transcribe transfer transform translate transmit transpose trap treat triage trigger trim triple troubleshoot
trust try tune turn type uncover undo unify uninstall unite unpack update upgrade upload urge use validate vary vectorize
verify view visit visualize vote wait wake walk warm warn wash watch weigh weight welcome widen win wipe wire withdraw
work wrap write zip zoom
append bid bracket canonicalize chat confine enrol enroll floor generalize license penalize poach reference reimburse scope
seek soak solicit watermark
""".split())
_PREFIX_RE = re.compile(r"(?:auto|co|cross|de|double|hot|pre|re|un)-?(?=[a-z]{3})|(?:a/b)-")
# Words an action may open with before its verb. "Hourly sync" and "Early mix" are things, not actions.
_ADVERB_RE = re.compile(r"(?:never|always|only|also|do not|don['\u2019]t|(?!hourly|daily|weekly|monthly|nightly|early)[a-z]+ly)\s+", re.I)
# Names of ours that open with a word that is also a verb.
_NAME_RE = re.compile(r"mix ci\b", re.I)
# The title up to its first aside, colon or comma: what follows is no part of the opening clause.
_CLAUSE_RE = re.compile(r"[^:;(,]*")
_TAKES_CLAUSE = frozenset("check confirm ensure expect guarantee have help know let make prove say see show tell verify".split())
_STOPS_SUBJECT = frozenset("""a an the its his her their my your our this that these those every each all any no one which who
what how why when where whether if so until while as because""".split())
_STATE = frozenset("is isn't are aren't was were has have had does doesn't do don't can can't cannot will won't may must never always".split())


def _is_action(word: str) -> bool:
    word = re.sub(r"ise$", "ize", word.split("-test")[0]) if word not in _ACTIONS else word
    return word in _ACTIONS or bool((m := _PREFIX_RE.match(word)) and word[m.end():] in _ACTIONS)


def _states_a_fact(verb: str, rest: list[str]) -> bool:
    """"Test runs are faster": the opening word is a noun, because a sentence with a verb of its own follows it."""
    if verb in _TAKES_CLAUSE:
        return False
    for i, word in enumerate(rest[:4]):
        if word in _STOPS_SUBJECT:
            return False
        after = rest[i + 1] if i + 1 < len(rest) else ""
        if word in _STATE or (word == "no" and after == "longer"):
            return True
        if i and word.endswith("s") and (word[:-1] in _ACTIONS or word[:-2] in _ACTIONS) and (after in _STOPS_SUBJECT or after.isdigit()):
            return True
    return False


def not_an_action(title: str) -> str:
    """Why TITLE does not start with the verb of what gets done, or ""."""
    text = title.strip().lower().replace("\u2019", "'")
    words = re.findall(r"[^\s,:;()]+", text)
    if words and not _is_action(words[0]) and (adverb := _ADVERB_RE.match(text)):   # "apply" ends in "ly" too
        text = text[adverb.end():]
        words = re.findall(r"[^\s,:;()]+", text)
    first = words[0] if words else ""
    lead = re.match(r"[^\s,:;()]+:?", text)
    if first and _is_action(first) and not (lead and lead.group().endswith(":")) \
            and not _NAME_RE.match(text) and not _states_a_fact(first, _CLAUSE_RE.match(text).group().split()[1:]):
        return ""
    return (f"a title is an action: start it with the verb that says what gets done, as in \"{GOOD_TITLE}\". "
            f"\"{title.strip()[:60]}\" names a thing or a state")


def title_error(title: str) -> str:
    """What to change in TITLE before the board takes it, or ""."""
    if joint := joins_two_results(title):
        return (f"this title joins two results at \"{joint}\". Split it: one `board order add` for each result, "
                "all with the same --from-post. If it is one result, name only that result")
    return not_an_action(title)
