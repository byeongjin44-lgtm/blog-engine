"""Topic queue: hand-written topics (sites/<id>/topics.toml) first, then topics the engine
proposes itself when the queue runs low (state/topics/<id>.json, committed by the workflows)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from engine import calculator, state
from engine.config import Site, Topic
from engine.llm import Transport, structured_call
from engine.sitecontent import SiteContent

REFILL_BELOW = 7   # propose new topics when fewer than this many are left
REFILL_COUNT = 10  # how many to ask for

# --- Topic rules (2026-11-30, after Search Console showed "crawled - not indexed" for size-only posts) ---
# 1. No size-only topics: a title or keyword about one specific size ("paint for a 14x16 room",
#    "how many square feet is 24x24", "foam for 400 sq ft") is skipped. Each calculator page already has a
#    table of common sizes; a post must answer a different question. Topics still keep their calculator
#    inputs (the worked example), they just must not be *about* the size.
# 2. No duplicates: a topic whose title or keyword is SIMILAR_AT or more similar to a live post, a removed
#    (301-redirected) post or the engine's own pending/published drafts is skipped.
# Skipped topics are never deleted; they are logged and listed in state/skipped/<site>.json.

# Two numbers joined by x / × / "by", each with an optional unit: 12x12, 12 x 12, 12' x 16', 10 ft by 20 ft.
_UNIT = r"(?:\s*-?\s*(?:ft|foot|feet|in|inch|inches)\b\.?|\s*['\"′″])?"
_NUM = r"\d+(?:\.\d+)?"
_SIZE_RE = re.compile(
    rf"(?<![\w.])(?P<size>{_NUM}{_UNIT}\s*(?:x|×|by)\s*{_NUM}{_UNIT}(?:\s*(?:x|×|by)\s*{_NUM}{_UNIT})?)(?!\w)(?P<next>(?:\s+[a-z]+){{0,2}})", re.I)
# Also catches three-part sizes (10x10x4 slab, 12x12x8 room).
# A size followed (within two words) by one of these names a product (12x24 tile, 2x6 deck boards, 4x8 foam
# sheet), not a project area.
PRODUCT_WORDS = frozenset(
    "tile tiles board boards decking lumber sheet sheets panel panels paver pavers plank planks block blocks "
    "stud studs joist joists post posts timber timbers batt batts roll rolls brick bricks".split())
# An area: 400 sq ft, 1,000 square feet.
_AREA_RE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?\s*(?:sq\.?\s*ft|sqft|square[\s-]+(?:feet|foot))\b", re.I)


def size_in(text: str) -> str | None:
    """The project size a title/keyword is about (e.g. '14x16', '400 sq ft'), or None."""
    for m in _SIZE_RE.finditer(text):
        if not set(m.group("next").lower().split()) & PRODUCT_WORDS:
            return m.group("size").strip()
    m = _AREA_RE.search(text)
    return m.group(0) if m else None


def size_only_reason(title: str, keyword: str = "") -> str | None:
    for label, text in (("title", title), ("keyword", keyword)):
        size = size_in(text)
        if size:
            return f"size-only topic ({label} is about '{size}')"
    return None


# Duplicate check: words after dropping case, numbers and filler words; similarity = shared words / all words
# (Jaccard overlap).
STOPWORDS = frozenset(
    "a an the and or of for to in on at by with without from into is are be my your you i do does did can "
    "how what why when which much many need needed it its this that vs versus about use using explained explain "
    "guide other example examples".split())
SIMILAR_AT = 0.7  # locked by tests: closest real distinct posts score 0.5 or less, "every 5 minutes" rewrites 0.75+


def title_words(text: str) -> set[str]:
    words = set()
    for tok in re.split(r"[^a-z0-9]+", text.lower()):
        if len(tok) < 2 or tok in STOPWORDS or any(c.isdigit() for c in tok):
            continue
        if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
            tok = tok[:-1]  # bags -> bag, minutes -> minute
        words.add(tok)
    return words


def similarity(a: str, b: str) -> float:
    wa, wb = title_words(a), title_words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def similar_to(texts: list[str], known: list[str]) -> str | None:
    """The first known title that one of `texts` duplicates, or None."""
    for text in texts:
        for k in known:
            if similarity(text, k) >= SIMILAR_AT:
                return k
    return None


def _auto_path(site_id: str, state_dir: Path) -> Path:
    d = state_dir / "topics"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{site_id}.json"


def load_auto(site_id: str, state_dir: Path = state.STATE_DIR) -> list[dict]:
    path = _auto_path(site_id, state_dir)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def save_auto(site_id: str, topics: list[dict], state_dir: Path = state.STATE_DIR) -> None:
    _auto_path(site_id, state_dir).write_text(json.dumps(topics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def all_topics(site: Site, state_dir: Path = state.STATE_DIR) -> list[Topic]:
    auto = [Topic(title=t["title"], keyword=t["keyword"], related_tool=t.get("related_tool"), notes=t.get("notes", ""),
                  calculations=tuple(t.get("calculations", [])))
            for t in load_auto(site.id, state_dir)]
    return list(site.topics) + auto


def known_texts(site: Site, state_dir: Path = state.STATE_DIR, content: SiteContent | None = None) -> list[str]:
    """Everything a new topic must not duplicate: the engine's pending/published drafts (topic and post titles,
    keywords) plus, when the site checkout could be read, the site's live posts and removed (redirected) slugs."""
    texts: list[str] = []
    for d in state.all_drafts(state_dir):
        if d["site"] == site.id and d["status"] in ("pending", "published"):
            texts += [d["topic"]["title"], d["topic"].get("keyword", ""), d["post"].get("title", "")]
    if content is not None:
        texts += content.known_texts()
    return list(dict.fromkeys(t for t in texts if t))


def classify(site: Site, state_dir: Path = state.STATE_DIR, content: SiteContent | None = None
             ) -> tuple[list[Topic], list[tuple[Topic, str]]]:
    """(topics that may be drafted, in queue order; [(topic, reason)] skipped by the topic rules above).
    Used and recently failed topics are in neither list."""
    used = state.used_topics(site.id, state_dir) | state.recently_failed_topics(site.id, state_dir=state_dir)
    known = known_texts(site, state_dir, content)
    ok: list[Topic] = []
    skipped: list[tuple[Topic, str]] = []
    for t in all_topics(site, state_dir):
        if t.title in used:
            continue
        reason = size_only_reason(t.title, t.keyword)
        if reason is None:
            dup = similar_to([t.title, t.keyword], known)
            reason = f"duplicate of '{dup}'" if dup else None
        if reason:
            skipped.append((t, reason))
        else:
            ok.append(t)
    return ok, skipped


def remaining(site: Site, state_dir: Path = state.STATE_DIR, content: SiteContent | None = None) -> list[Topic]:
    return classify(site, state_dir, content)[0]


def log_skipped(site: Site, skipped: list[tuple[Topic, str]], state_dir: Path = state.STATE_DIR) -> None:
    """Print skipped topics to the workflow log and keep the current list in state/skipped/<site>.json."""
    for t, reason in skipped:
        print(f"::notice title=[{site.name}] 주제 건너뜀::{t.title} — {reason}"[:1500].replace("\n", " "))
    state.save_skipped_topics(site.id, [{"title": t.title, "reason": r} for t, r in skipped], state_dir)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def propose(site: Site, known: list[str], transport: Transport | None = None, count: int = REFILL_COUNT) -> list[dict]:
    """Ask Claude for new search-driven topics that don't repeat `known` titles/keywords."""
    schema = {
        "type": "object",
        "required": ["topics"],
        "properties": {
            "topics": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["title", "keyword", "related_tool", "notes", "title_ko"],
                    "properties": {
                        "title": {"type": "string", "description": "Working title of the post"},
                        "keyword": {"type": "string", "description": "The exact phrase people type into Google"},
                        "related_tool": {"type": "string", "enum": [t.slug for t in site.tools]},
                        "notes": {"type": "string", "description": "What the post must cover and common mistakes to address"},
                        "title_ko": {"type": "string", "description": "Korean translation of the title"},
                    },
                },
            }
        },
    }
    tools = "\n".join(f"- {t.slug}: {t.name} — {t.description}" for t in site.tools)
    field_list: list[dict] = []
    calc_rules = ""
    if site.calculator:
        field_list = calculator.fields(site)
        item = schema["properties"]["topics"]["items"]
        item["required"].append("calculations")
        item["properties"]["calculations"] = {
            "type": "array",
            "description": "1-2 calculator runs giving the post's worked example (the numbers the post will use)",
            "items": {
                "type": "object",
                "required": ["calculator", "inputs"],
                "properties": {
                    "calculator": {"type": "string", "enum": [t.slug for t in site.tools]},
                    "inputs": {
                        "type": "array",
                        "description": "Only the inputs that differ from the defaults",
                        "items": {
                            "type": "object",
                            "required": ["key", "value"],
                            "properties": {"key": {"type": "string"}, "value": {"type": "string"}},
                        },
                    },
                },
            },
        }
        calc_rules = (
            "\n\nEvery topic is a material-quantity question with its own search intent (e.g. one coat vs two coats, "
            "a wallpaper pattern repeat, a diagonal flooring layout, reaching a target R-value, bags vs bulk). "
            "Never make a topic about a room or area size: no dimensions such as 12x12 or 400 sq ft in the title or "
            "keyword, and no topic that is an existing one with a different size; each calculator page already has a "
            "table of common sizes. Still give 1-2 calculator runs with realistic inputs for a typical scenario (the "
            "post's worked example); the engine computes the numbers with the site's code. Only material quantities: never electrical, "
            "structural or load questions, gas, roofing, plumbing installation, hazardous materials or building codes.\n"
            "Calculator input fields (key, label, default, options):\n" + json.dumps(field_list, ensure_ascii=False)
        )
    prompt = f"""Propose {count} new blog post topics for {site.name} ({site.url}), a site for {site.audience}.

Every topic must be tied to one of these tools (the post links to it):
{tools}

Choose questions real people search for often and that a short, accurate guide can answer better than
existing pages: specific how-tos, error messages, "X vs Y", common mistakes and patterns.
Every topic must answer a different search question from every other topic, new or existing. Never propose a
variant that only changes a number (a size, an interval such as "every 10 minutes" vs "every 5 minutes", a count
or a version) or rewords an existing title: one post already covers that whole family.
Avoid topics that need current news, version-specific claims or statistics. Spread topics across tools.{calc_rules}

Do not repeat, closely paraphrase or make a number variant of any of these existing or removed topics:
{chr(10).join(f"- {k}" for k in known)}"""
    result = structured_call(
        model=site.reviewer_model,
        system=f"You are an SEO-minded editor planning the content calendar of {site.name}, a site about {site.niche}.",
        prompt=prompt,
        schema=schema,
        max_tokens=8000,  # thinking counts toward max_tokens (Claude 5.x); writing runs at low effort
        transport=transport,
    )
    seen = {_norm(k) for k in known}
    similar_pool = list(known)
    fresh: list[dict] = []
    for topic in result.get("topics", []):
        if site.tool(topic.get("related_tool")) is None:
            continue
        keys = {_norm(topic["title"]), _norm(topic["keyword"])}
        if keys & seen:
            continue
        reason = size_only_reason(topic["title"], topic["keyword"])
        if reason is None:
            dup = similar_to([topic["title"], topic["keyword"]], similar_pool)
            reason = f"duplicate of '{dup}'" if dup else None
        if reason:
            print(f"::notice title=[{site.name}] 제안 주제 버림::{topic['title']} — {reason}"[:1500].replace("\n", " "))
            continue
        if site.calculator:
            topic = _with_valid_calculations(site, topic)
            if topic is None:
                continue
        seen |= keys
        similar_pool += [topic["title"], topic["keyword"]]
        fresh.append({**topic, "added": state.now_iso()})
    return fresh


def _parse_value(text: str):
    try:
        return float(text) if "." in text else int(text)
    except ValueError:
        return text


def _with_valid_calculations(site: Site, topic: dict) -> dict | None:
    """Keep a proposed topic only if it stays within the site's content rules and its calculator
    inputs run on the real calculator code."""
    from engine.formats import find_forbidden

    if find_forbidden(" ".join([topic["title"], topic["keyword"], topic.get("notes", "")])):
        return None
    calcs = [{"calculator": c["calculator"], "input": {i["key"]: _parse_value(i["value"]) for i in c.get("inputs", [])}}
             for c in topic.pop("calculations", [])]
    if not calcs or any(c["calculator"] != topic["related_tool"] for c in calcs):
        return None
    try:
        calculator.run(site, calcs)
    except calculator.CalculatorError:
        return None
    return {**topic, "calculations": calcs}


def refill_if_low(site: Site, state_dir: Path = state.STATE_DIR, transport: Transport | None = None,
                  content: SiteContent | None = None) -> list[dict]:
    """Returns the topics added (empty if the queue was long enough). Skipped topics don't count as left."""
    if len(remaining(site, state_dir, content)) >= REFILL_BELOW:
        return []
    known_topics = all_topics(site, state_dir)
    known = [t.title for t in known_topics] + [t.keyword for t in known_topics]
    known += [d["post"]["title"] for d in state.all_drafts(state_dir) if d["site"] == site.id]
    if content is not None:
        known += content.known_texts()
    known = list(dict.fromkeys(known))
    added = propose(site, known, transport)
    if added:
        save_auto(site.id, load_auto(site.id, state_dir) + added, state_dir)
    return added
