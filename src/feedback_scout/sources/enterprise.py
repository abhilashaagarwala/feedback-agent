"""First-hand accounts from large, named organisations, via the Claude API's
web search tool.

Used automatically with --min-scale mid/enterprise (or name it in --sources).
Most public feedback doesn't say how big the poster's company is, so this
source looks where large companies speak under their own name: engineering
blogs, conference talks, news and filings, and review-site reviews from $1B+
revenue / 10,000+ employee reviewers.
"""

from __future__ import annotations

import re
from datetime import date
from urllib.parse import urlparse

from ..models import FeedbackItem, Plan, SourceReport
from .base import within
from .reviewsites import REVIEW_DOMAINS, site_label
from .web import WEB_SEARCH_TOOL, WebSearch, parse_web_items

COMMON_RULES = """
Reply with ONLY a JSON array (no prose), at most {limit} entries, one per
organisation's account:
{{"url": "...", "title": "...", "date": "YYYY-MM-DD or empty",
  "who": "the organisation by name (or reviewer role) plus the size evidence exactly as stated, e.g. 'Instacart (public company, 10,000+ employees)', 'Gartner: Data Engineer, Banking, 10B+ USD', 'says it spends $2M a year'",
  "feedback": "faithful paraphrase of what they said about {company}: the problem, its cost or impact, and any workaround or move away; 1-3 sentences, no long quotes"}}
Rules:
- Only first-hand accounts from the organisation itself (its engineers, data
  leaders, filings or on-the-record interviews). Skip {company}'s own customer
  stories, partner or consultancy marketing, and generic listicles.
{size_rule}
- Use only URLs that appeared in your search results.
{since_line}"""

LARGE_RULE = """- Only organisations you can show are large from the page itself or a widely
  known fact (Fortune 500, Global 2000, 10,000+ employees, $1B+ revenue) or
  that state $500k+/year spend. Put that evidence in "who"."""

SMALLER_RULE = """- Only organisations under 10,000 employees whose size the page itself
  states (headcount, team size, revenue, funding stage, or their bill). Put
  that evidence in "who" exactly as stated."""

SMALLER_BLOGS_PROMPT = """Find blog posts, conference talks and detailed write-ups in which startups and
mid-size companies describe their own experience with {company} AND state their
size (headcount, data team size, revenue, funding stage) or their {company}
bill: cost and billing, performance, governance, reliability, migrations to or
away from it, and workarounds they had to build. Topics of interest: {themes}.
""" + COMMON_RULES

BLOGS_PROMPT = """Find engineering blog posts and conference talks (e.g. Snowflake Summit,
Data + AI Summit, re:Invent, QCon, Data Council) in which large, named
organisations describe their own experience with {company}: cost and billing,
performance, governance, reliability, migrations to or away from it, and
workarounds they had to build. Topics of interest: {themes}.
""" + COMMON_RULES

NEWS_PROMPT = """Find news articles, on-the-record interviews, earnings calls and public
filings in which large, named organisations discuss their {company} usage:
spend, cost cutting, renegotiation, consolidation, or moving workloads to or
away from {company}. Topics of interest: {themes}.
""" + COMMON_RULES

REVIEWS_PROMPT = """On G2, Gartner Peer Insights, TrustRadius, Capterra and PeerSpot, find
individual reviews of {company} written by reviewers at LARGE organisations:
Gartner revenue bands of 1B-10B USD, 10B-30B USD or 30B+ USD, or 10,001+
employees on PeerSpot / TrustRadius. Prefer critical and mixed reviews.
Topics of interest: {themes}. One entry per reviewer; in "who", give the site,
role, industry and size/revenue band exactly as shown.
""" + COMMON_RULES


def vendor_hosted(url: str, company: str) -> bool:
    """True for pages on the vendor's own domain (its events, customer stories,
    blog), which are marketing rather than first-hand customer feedback."""
    slug = re.sub(r"[^a-z0-9]", "", company.lower())
    host = (urlparse(url).hostname or "").lower()
    if not slug or not host:
        return False
    labels = host.split(".")
    return any(re.sub(r"[^a-z0-9]", "", part) == slug for part in labels[:-1])


class EnterpriseVoices(WebSearch):
    name = "enterprise"
    label = "Large-company accounts (blogs, talks, news, $1B+ reviewers) via web search"
    default_enabled = False  # added automatically with --min-scale or --split-scale
    searches_per_call = 4
    by_size = False  # set by --split-scale: searches per theme, plus smaller companies that state their size

    def status(self, plan: Plan | None = None) -> tuple[bool, str]:
        ok, why = super().status(plan)
        if not ok:
            return ok, why
        n = min(self.max_searches, self.searches_per_call)
        if self.by_size:
            k = 3 * len(plan.themes) + 1 if plan else "3 per theme + 1"
            return True, f"{k} targeted search calls (large and smaller companies), up to {n} searches each (billed by Anthropic)"
        return True, f"3 targeted search calls, up to {n} searches each (billed by Anthropic)"

    def collect(self, plan: Plan, since: date | None, limit: int) -> tuple[list[FeedbackItem], SourceReport]:
        report = SourceReport(name=self.name)
        ready, why = self.status(plan)
        if not ready:
            report.status, report.note = "skipped", why
            return [], report
        n = min(self.max_searches, self.searches_per_call)
        base = {
            "company": plan.company,
            "limit": min(limit, 15),
            "since_line": f"- Prefer material from {since.isoformat()} or later.\n" if since else "",
        }
        all_themes = "; ".join(t.name for t in plan.themes) or plan.scope
        web = {**WEB_SEARCH_TOOL, "max_uses": n}
        reviews = {**WEB_SEARCH_TOOL, "max_uses": n, "allowed_domains": list(REVIEW_DOMAINS)}

        def fmt(prompt: str, themes: str, rule: str = LARGE_RULE) -> str:
            return prompt.format(**base, themes=themes, size_rule=rule)

        calls: list[tuple[str, str, dict]] = []
        if self.by_size and plan.themes:
            for t in plan.themes:
                topic = f"{t.name} ({t.description})" if t.description else t.name
                calls += [
                    (f"blogs and talks: {t.name}", fmt(BLOGS_PROMPT, topic), web),
                    (f"news and filings: {t.name}", fmt(NEWS_PROMPT, topic), web),
                    (f"smaller companies: {t.name}", fmt(SMALLER_BLOGS_PROMPT, topic, SMALLER_RULE), web),
                ]
            calls.append(("large-company reviews", fmt(REVIEWS_PROMPT, all_themes), reviews))
        else:
            calls = [
                ("blogs and talks", fmt(BLOGS_PROMPT, all_themes), web),
                ("news and filings", fmt(NEWS_PROMPT, all_themes), web),
                ("large-company reviews", fmt(REVIEWS_PROMPT, all_themes), reviews),
            ]
        items: list[FeedbackItem] = []
        counts: dict[str, int] = {}
        dropped = 0
        for kind, prompt, tool in calls:
            try:
                text, urls = self._run_search(prompt, tool)
                found = parse_web_items(text, urls, self.name)
            except Exception as exc:
                report.errors.append(f"{kind}: {exc}")
                continue
            finally:
                report.queries_run += 1
            kept = [i for i in found if not vendor_hosted(i.url, plan.company)]
            dropped += len(found) - len(kept)
            found = kept
            group, _, theme_name = kind.partition(": ")
            counts[group] = counts.get(group, 0) + len(found)
            for item in found:
                label = site_label(item.url)
                item.source = label if label != "reviewsite" else "enterprise"
                item.extra["kind"] = group
                if theme_name:
                    item.theme_hint = theme_name
                item.extra["paraphrased_by"] = "claude-web-search (large-company search)"
            items.extend(found)

        items = [i for i in items if within(i, since)]
        report.collected = len(items)
        report.status = "error" if report.errors and not items else "ok"
        detail = "; found: " + ", ".join(f"{k} {v}" for k, v in counts.items()) if counts else ""
        if dropped:
            detail += f"; dropped {dropped} page(s) on {plan.company}'s own site"
        report.note = report.errors[0] if report.status == "error" else why + detail
        return items, report
