"""Reddit-format JSONL files you downloaded yourself (read by the imports source).

Recognises the post and comment objects used by Reddit data dumps (for
example Arctic Shift's downloads): posts have ``title``/``selftext``, comments
have ``body``/``link_id``, and both have ``subreddit`` and ``created_utc``.
Files may be ``.jsonl``, ``.json``, ``.zst`` or ``.gz``.

A subreddit dump is mostly unrelated chatter, so items are filtered before
labelling:
- dropped if deleted/removed, empty, very short, or outside --since;
- kept if they mention the company, are in a subreddit named after it
  (e.g. r/snowflake), or are comments on a post that was kept;
- dropped if posted by the company's own staff: a flair naming the company
  (e.g. "Databricks", "Databricks MVP"), an emoji-only flair in the company's
  own subreddit (r/snowflake uses ❄️ for employees), or "I work for/at <company>";
- ranked by how many theme keywords they match, then by Reddit score, and
  capped at MAX_ITEMS, shared evenly across subreddits, so labelling cost stays
  bounded and one big subreddit doesn't crowd out the rest.

Posts and comments that archives restored after deletion (flagged in "_meta":
was_deleted_later / was_initially_deleted / removal_type) are kept, and marked
with extra["deleted_by_author_or_mod"] = True. Usernames are never stored. The "who" field holds the subreddit and the
user's flair, which sometimes states role or company size.
"""

from __future__ import annotations

import gzip
import io
import json
import math
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator

from ..models import FeedbackItem, Plan

MAX_ITEMS = 800
MIN_COMMENT_CHARS = 60
REMOVED = {"[deleted]", "[removed]", "[ Removed by Reddit ]", ""}
STOPWORDS = {
    "with", "from", "that", "this", "what", "when", "your", "have", "about", "into", "than", "they",
    "their", "there", "which", "would", "could", "should", "does", "doing", "using", "much", "more",
    "most", "very", "best", "issue", "issues", "problem", "problems", "help", "vs", "versus",
}


def open_lines(path: Path) -> Iterator[str]:
    """Yield text lines from a plain, gzip or zstandard file, streaming."""
    suffixes = [s.lower() for s in path.suffixes]
    if suffixes and suffixes[-1] == ".zst":
        try:
            import zstandard
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise RuntimeError("reading .zst files needs the zstandard package: pip install zstandard") from exc
        with path.open("rb") as fh:
            reader = zstandard.ZstdDecompressor(max_window_size=2**31).stream_reader(fh)
            yield from io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
    elif suffixes and suffixes[-1] == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            yield from fh
    else:
        with path.open(encoding="utf-8", errors="replace") as fh:
            yield from fh


def iter_objects(path: Path) -> Iterator[dict]:
    """Objects from a JSON array file or a JSON-lines file (any compression)."""
    lines = open_lines(path)
    first = next((line for line in lines if line.strip()), "")
    if first.lstrip().startswith("["):
        data = json.loads(first + "".join(lines))
        yield from (o for o in data if isinstance(o, dict))
        return
    whole = _loads(first)
    if whole is None and first.lstrip().startswith("{"):
        # A pretty-printed JSON object spread over many lines.
        rest = "".join(lines)
        try:
            whole = json.loads(first + rest)
        except json.JSONDecodeError:
            return
        if isinstance(whole, dict):
            yield from _expand(whole)
        return
    if whole is not None:
        yield from _expand(whole)
    for line in lines:
        obj = _loads(line)
        if obj is not None:
            yield from _expand(obj)


def _expand(obj: dict) -> Iterator[dict]:
    """API responses saved to a file look like {"data": [...]}: yield their items."""
    data = obj.get("data")
    if isinstance(data, list) and not is_reddit(obj):
        yield from (o for o in data if isinstance(o, dict))
    else:
        yield obj


def _loads(line: str) -> dict | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def is_reddit(obj: dict) -> bool:
    return "subreddit" in obj and "created_utc" in obj and ("body" in obj or "title" in obj)


def looks_like_reddit_file(path: Path) -> bool:
    for obj in iter_objects(path):
        return is_reddit(obj)
    return False


def _created(obj: dict) -> date | None:
    try:
        return datetime.fromtimestamp(float(obj.get("created_utc")), tz=timezone.utc).date()
    except (TypeError, ValueError, OSError):
        return None


def _keywords(plan: Plan) -> list[str]:
    company = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", plan.company)}
    words: set[str] = set()
    for t in plan.themes:
        for text in [t.name, *t.queries]:
            for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]+", text.lower()):
                if len(w) >= 4 and w not in STOPWORDS and w not in company:
                    words.add(w)
    return sorted(words)


class RedditDumpReader:
    """Read and filter Reddit-format files for one plan."""

    def __init__(self, plan: Plan, since: date | None = None, max_items: int = MAX_ITEMS):
        self.plan = plan
        self.since = since
        self.max_items = max_items
        name = re.escape(plan.company.strip())
        self.company_re = re.compile(rf"(?<![A-Za-z0-9]){name}(?![A-Za-z0-9])", re.IGNORECASE)
        self.company_slug = re.sub(r"[^a-z0-9]", "", plan.company.lower())
        self.keywords = _keywords(plan)
        self.stats = {"read": 0, "kept": 0, "staff": 0}
        # "I work for X", "I'm working at X", "I'm a solutions engineer at X" (not "I'm at X Summit").
        self.staff_re = re.compile(
            rf"\bI\s*(?:'m|am)?\s*(?:work|working|worked)\s+(?:at|for)\s+{name}\b(?!\s+(?:summit|build|events?)\b)|"
            rf"\bI\s*(?:'m|am)\s+an?\s+(?!(?:\w+\s+){{0,2}}(?:customer|user|client|admin|newbie)\b)(?:\w+\s+){{0,3}}at\s+{name}\b"
            rf"(?!\s+(?:summit|build|events?)\b)",
            re.IGNORECASE,
        )

    def _in_company_sub(self, obj: dict) -> bool:
        sub = re.sub(r"[^a-z0-9]", "", str(obj.get("subreddit", "")).lower())
        return bool(self.company_slug) and self.company_slug in sub

    @staticmethod
    def _deleted(obj: dict) -> bool:
        meta = obj.get("_meta") or {}
        return bool(isinstance(meta, dict) and (meta.get("was_deleted_later") or meta.get("was_initially_deleted")
                                                or meta.get("removal_type")))

    def _staff(self, obj: dict, text: str) -> bool:
        """Posted by the company's own staff (or its official advocates)."""
        flair = str(obj.get("author_flair_text") or "").strip()
        if flair:
            if self.company_re.search(flair):
                return True
            if self._in_company_sub(obj) and not re.search(r"[A-Za-z0-9]", flair):
                return True  # emoji-only flair in the company's own subreddit, e.g. ❄️ in r/snowflake
        return bool(self.staff_re.search(text[:600]))

    def _too_old(self, obj: dict) -> bool:
        created = _created(obj)
        return bool(self.since and created and created < self.since)

    def read(self, paths: list[Path]) -> list[FeedbackItem]:
        """Two passes: posts first (to know which threads matter), then comments."""
        posts: dict[str, dict] = {}  # post id -> post object, for every post seen
        kept_posts: set[str] = set()
        candidates: list[tuple[float, FeedbackItem]] = []

        for path in paths:
            for obj in iter_objects(path):
                if not is_reddit(obj) or "body" in obj:
                    continue
                self.stats["read"] += 1
                pid = str(obj.get("id", ""))
                posts[pid] = {"title": obj.get("title", ""), "subreddit": obj.get("subreddit", "")}
                if self._too_old(obj):
                    continue
                title = str(obj.get("title") or "").strip()
                body = str(obj.get("selftext") or "").strip()
                if body in REMOVED:
                    body = ""
                text = f"{title}\n\n{body}".strip()
                if not title or obj.get("removed_by_category"):
                    continue
                if not (self.company_re.search(text) or self._in_company_sub(obj)):
                    continue
                kept_posts.add(pid)  # its thread still counts, even if the post itself is staff
                if self._staff(obj, text):
                    self.stats["staff"] += 1
                    continue
                candidates.append((self._rank(text, obj), self._post_item(obj, text)))

        for path in paths:
            for obj in iter_objects(path):
                if not is_reddit(obj) or "body" not in obj:
                    continue
                self.stats["read"] += 1
                if self._too_old(obj):
                    continue
                body = str(obj.get("body") or "").strip()
                if body in REMOVED or len(body) < MIN_COMMENT_CHARS:
                    continue
                link = str(obj.get("link_id", "")).removeprefix("t3_")
                if not (self.company_re.search(body) or self._in_company_sub(obj) or link in kept_posts):
                    continue
                if self._staff(obj, body):
                    self.stats["staff"] += 1
                    continue
                post = posts.get(link, {})
                candidates.append((self._rank(body, obj), self._comment_item(obj, body, link, post)))

        candidates.sort(key=lambda pair: pair[0], reverse=True)
        by_sub: dict[str, list[FeedbackItem]] = {}
        for _, it in candidates:
            by_sub.setdefault(str(it.extra.get("subreddit", "")).lower(), []).append(it)
        queues = list(by_sub.values())
        items: list[FeedbackItem] = []
        while len(items) < self.max_items and any(queues):
            for q in queues:  # best-first from each subreddit in turn
                if q and len(items) < self.max_items:
                    items.append(q.pop(0))
        self.stats["kept"] = len(items)
        self.stats["matched"] = len(candidates)
        return items

    def _rank(self, text: str, obj: dict) -> float:
        low = text.lower()
        hits = sum(1 for k in self.keywords if k in low)
        mentions = 1 if self.company_re.search(text) else 0
        try:
            score = max(int(obj.get("score") or 0), 0)
        except (TypeError, ValueError):
            score = 0
        return hits * 2 + mentions + math.log1p(score) / 3

    @staticmethod
    def _who(obj: dict) -> str:
        who = f"Reddit r/{obj.get('subreddit', '')}"
        flair = str(obj.get("author_flair_text") or "").strip()
        return f"{who}; user flair: {flair}" if flair else who

    @staticmethod
    def _score(obj: dict) -> int | None:
        try:
            return int(obj.get("score"))
        except (TypeError, ValueError):
            return None

    def _post_item(self, obj: dict, text: str) -> FeedbackItem:
        pid = str(obj.get("id", ""))
        permalink = str(obj.get("permalink") or "")
        url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else f"https://www.reddit.com/comments/{pid}/"
        created = _created(obj)
        item = FeedbackItem(
            source="reddit",
            url=url,
            title=str(obj.get("title") or ""),
            text=text,
            author=self._who(obj),
            created_at=created.isoformat() if created else "",
            score=self._score(obj),
            extra={"subreddit": obj.get("subreddit", ""), "kind": "post", "num_comments": obj.get("num_comments")},
        )
        return self._mark(item, obj)

    def _comment_item(self, obj: dict, body: str, link: str, post: dict) -> FeedbackItem:
        cid = str(obj.get("id", ""))
        permalink = str(obj.get("permalink") or "")
        url = (f"https://www.reddit.com{permalink}" if permalink.startswith("/")
               else f"https://www.reddit.com/comments/{link}/_/{cid}/")
        created = _created(obj)
        title = f"Comment on: {post['title']}" if post.get("title") else "Reddit comment"
        item = FeedbackItem(
            source="reddit",
            url=url,
            title=title,
            text=body,
            author=self._who(obj),
            created_at=created.isoformat() if created else "",
            score=self._score(obj),
            extra={"subreddit": obj.get("subreddit", ""), "kind": "comment"},
        )
        return self._mark(item, obj)

    def _mark(self, item: FeedbackItem, obj: dict) -> FeedbackItem:
        if self._deleted(obj):
            item.extra["deleted_by_author_or_mod"] = True
        return item
