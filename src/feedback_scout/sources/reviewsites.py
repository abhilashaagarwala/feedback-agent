"""Review sites (G2, Gartner Peer Insights, TrustRadius, Capterra, PeerSpot)
at summary level, via the Claude API's web search tool restricted to those
domains.

These sites offer no public API for readers and restrict automated collection,
so feedback-scout never scrapes them. Instead, Claude's web search (run by
Anthropic) finds their public pages, and Claude paraphrases what those pages
show: ratings, review counts, and the published like/dislike themes. For
individual reviews, add your own copies with the imports source.
"""

from __future__ import annotations

from datetime import date
from urllib.parse import urlparse

from ..models import FeedbackItem, Plan, SourceReport, Theme
from .base import within
from .web import WEB_SEARCH_TOOL, WebSearch, parse_web_items

REVIEW_DOMAINS = {
    "g2.com": "g2",
    "gartner.com": "gartner",
    "trustradius.com": "trustradius",
    "capterra.com": "capterra",
    "peerspot.com": "peerspot",
}

OVERALL_PROMPT = """Search these review sites for {company}: G2, Gartner Peer Insights,
TrustRadius, Capterra and PeerSpot. For each site that has {company} reviews,
report what its public pages show:
- the overall rating and number of reviews,
- the published "what users like" and "what users dislike" themes, with the
  review counts the site shows for each theme,
- individual review excerpts that are visible, ONE ENTRY PER REVIEWER, with
  that reviewer's details exactly as the site shows them (role, industry,
  company size, revenue band, segment). Gartner shows revenue bands such as
  "10B+ USD"; PeerSpot and TrustRadius show employee counts. Include critical
  and mixed reviews from larger companies where you can find them.
{since_line}
Reply with ONLY a JSON array (no prose), at most {limit} entries. One entry per
distinct point (a rating, a like theme, a dislike theme, a repeated complaint):
{{"url": "...", "title": "page title", "date": "YYYY-MM-DD if shown, else empty",
  "who": "site name; for one review, that reviewer's role, industry, company size and revenue band exactly as shown (e.g. 'Gartner: Data Engineer, Banking, 10B+ USD'); for a site-wide theme, just the site name",
  "feedback": "faithful paraphrase including any counts, e.g. 'G2 dislike theme: expensive due to unoptimized queries (53 reviews)'"}}
Use only URLs that appeared in your search results. Don't quote long passages."""

THEME_PROMPT = """Search G2, Gartner Peer Insights, TrustRadius, Capterra and PeerSpot for
what {company} reviewers say about this topic:

Topic: {theme}
What it covers: {description}
Example phrasings: {queries}
{since_line}
Report the sites' published like/dislike themes that relate to the topic
(with their review counts), and individual review excerpts on the topic, ONE
ENTRY PER REVIEWER, with that reviewer's role, industry, company size and
revenue band exactly as the site shows them.

Reply with ONLY a JSON array (no prose), at most {limit} entries:
{{"url": "...", "title": "...", "date": "YYYY-MM-DD or empty",
  "who": "site name; for one review, that reviewer's role, industry, company size and revenue band exactly as shown",
  "feedback": "faithful paraphrase including any counts"}}
Use only URLs that appeared in your search results. Don't quote long passages."""


SIZED_THEME_PROMPT = """Search G2, Gartner Peer Insights, TrustRadius, Capterra and PeerSpot for
individual reviews of {company} on this topic, written by {size_desc}.

Topic: {theme}
What it covers: {description}
{since_line}
Only include reviews where the site shows the reviewer's company size or revenue
band. Prefer critical and mixed reviews. ONE ENTRY PER REVIEWER.

Reply with ONLY a JSON array (no prose), at most {limit} entries:
{{"url": "...", "title": "...", "date": "YYYY-MM-DD or empty",
  "who": "site name, then the reviewer's role, industry, company size and revenue band exactly as shown (e.g. 'G2: Data Engineer, Mid-Market (51-1000 emp.)')",
  "feedback": "faithful paraphrase of what this reviewer said on the topic"}}
Use only URLs that appeared in your search results. Don't quote long passages."""

SIZE_GROUPS = {
    "large": "reviewers at LARGE organisations: Gartner revenue bands 1B-3B USD, 3B-10B USD, "
             "10B-30B USD or 30B+ USD, or 10,001+ employees on PeerSpot or TrustRadius",
    "smaller": "reviewers at MID-SIZE and SMALL organisations: Gartner revenue bands under 50M USD or "
               "50M-1B USD, G2 'Small-Business' or 'Mid-Market' reviewers, or under 10,000 employees on "
               "Capterra, PeerSpot or TrustRadius",
}


class ReviewSites(WebSearch):
    name = "reviewsites"
    label = "Review sites (G2, Gartner, TrustRadius, Capterra, PeerSpot) via web search"
    by_size = False  # set by --split-scale: per theme, one search for large and one for smaller reviewers

    def status(self, plan: Plan | None = None) -> tuple[bool, str]:
        ok, why = super().status(plan)
        if not ok:
            return ok, why
        extra = "; plus per-theme searches for large and smaller reviewers" if self.by_size else ""
        return True, f"summary level only; up to {self.max_searches} searches per call{extra} (billed by Anthropic)"

    def _tool(self) -> dict:
        return {**WEB_SEARCH_TOOL, "max_uses": self.max_searches, "allowed_domains": list(REVIEW_DOMAINS)}

    def collect(self, plan: Plan, since: date | None, limit: int) -> tuple[list[FeedbackItem], SourceReport]:
        report = SourceReport(name=self.name)
        ready, why = self.status(plan)
        if not ready:
            report.status, report.note = "skipped", why
            return [], report
        since_line = f"Prefer reviews and summaries from {since.isoformat()} or later.\n" if since else ""
        calls: list[tuple[str, str]] = [
            ("", OVERALL_PROMPT.format(company=plan.company, since_line=since_line, limit=min(limit, 25)))
        ]
        for theme in plan.themes:
            calls.append((theme.name, self._theme_prompt(plan, theme, since_line, limit)))
        if self.by_size:
            for theme in plan.themes:
                for group, desc in SIZE_GROUPS.items():
                    calls.append((theme.name, SIZED_THEME_PROMPT.format(
                        company=plan.company, size_desc=desc, theme=theme.name,
                        description=theme.description or theme.name, since_line=since_line, limit=min(limit, 15),
                    )))

        items: list[FeedbackItem] = []
        for theme_name, prompt in calls:
            try:
                text, urls = self._run_search(prompt, self._tool())
                found = parse_web_items(text, urls, self.name)
            except Exception as exc:
                report.errors.append(f"{theme_name or 'overall'}: {exc}")
                continue
            finally:
                report.queries_run += 1
            for item in found:
                item.source = site_label(item.url)
                item.theme_hint = theme_name
                item.extra["paraphrased_by"] = "claude-web-search (review-site summary)"
            items.extend(found)

        items = [i for i in items if within(i, since)]
        report.collected = len(items)
        report.status = "error" if report.errors and not items else "ok"
        report.note = report.errors[0] if report.status == "error" else why
        return items, report

    @staticmethod
    def _theme_prompt(plan: Plan, theme: Theme, since_line: str, limit: int) -> str:
        return THEME_PROMPT.format(
            company=plan.company,
            theme=theme.name,
            description=theme.description or theme.name,
            queries="; ".join(theme.queries[:6]),
            since_line=since_line,
            limit=min(limit, 15),
        )


def site_label(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for domain, label in REVIEW_DOMAINS.items():
        if host == domain or host.endswith("." + domain):
            return label
    return "reviewsite"
