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
- Only organisations you can show are large from the page itself or a widely
  known fact (Fortune 500, Global 2000, public company, 10,000+ employees,
  $1B+ revenue) or that state $500k+/year spend. Put that evidence in "who".
- Use only URLs that appeared in your search results.
{since_line}"""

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
    default_enabled = False  # added automatically with --min-scale mid/enterprise
    searches_per_call = 4

    def status(self, plan: Plan | None = None) -> tuple[bool, str]:
        ok, why = super().status(plan)
        if not ok:
            return ok, why
        n = min(self.max_searches, self.searches_per_call)
        return True, f"3 targeted search calls, up to {n} searches each (billed by Anthropic)"

    def collect(self, plan: Plan, since: date | None, limit: int) -> tuple[list[FeedbackItem], SourceReport]:
        report = SourceReport(name=self.name)
        ready, why = self.status(plan)
        if not ready:
            report.status, report.note = "skipped", why
            return [], report
        n = min(self.max_searches, self.searches_per_call)
        fmt = {
            "company": plan.company,
            "themes": "; ".join(t.name for t in plan.themes) or plan.scope,
            "limit": min(limit, 15),
            "since_line": f"- Prefer material from {since.isoformat()} or later.\n" if since else "",
        }
        calls = [
            ("blogs and talks", BLOGS_PROMPT.format(**fmt), {**WEB_SEARCH_TOOL, "max_uses": n}),
            ("news and filings", NEWS_PROMPT.format(**fmt), {**WEB_SEARCH_TOOL, "max_uses": n}),
            ("large-company reviews", REVIEWS_PROMPT.format(**fmt),
             {**WEB_SEARCH_TOOL, "max_uses": n, "allowed_domains": list(REVIEW_DOMAINS)}),
        ]
        items: list[FeedbackItem] = []
        counts: list[str] = []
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
            counts.append(f"{kind} {len(found)}")
            for item in found:
                label = site_label(item.url)
                item.source = label if label != "reviewsite" else "enterprise"
                item.extra["kind"] = kind
                item.extra["paraphrased_by"] = "claude-web-search (large-company search)"
            items.extend(found)

        items = [i for i in items if within(i, since)]
        report.collected = len(items)
        report.status = "error" if report.errors and not items else "ok"
        detail = "; found: " + ", ".join(counts) if counts else ""
        if dropped:
            detail += f"; dropped {dropped} page(s) on {plan.company}'s own site"
        report.note = report.errors[0] if report.status == "error" else why + detail
        return items, report
