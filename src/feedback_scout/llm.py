"""The three Claude steps: plan the search, label each item, write the report."""

from __future__ import annotations

import base64
import json
from pathlib import Path

from .config import Settings
from .models import SEGMENT_NAMES, FeedbackItem, Label, Plan, Theme, segment
from .text import truncate

PLAN_TOOL = {
    "name": "record_plan",
    "description": "Record the search plan for this feedback research run.",
    "input_schema": {
        "type": "object",
        "properties": {
            "themes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "queries": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["name", "description", "queries"],
                },
            },
            "subreddits": {"type": "array", "items": {"type": "string"}},
            "github_orgs": {"type": "array", "items": {"type": "string"}},
            "github_repos": {"type": "array", "items": {"type": "string"}},
            "audience": {"type": "string"},
            "notes": {"type": "string"},
        },
        "required": ["themes", "subreddits", "github_orgs", "github_repos", "audience", "notes"],
    },
}

LABEL_TOOL = {
    "name": "record_labels",
    "description": "Record one label per feedback item.",
    "input_schema": {
        "type": "object",
        "properties": {
            "labels": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "relevant": {"type": "boolean"},
                        "theme": {"type": "string"},
                        "about_company": {"type": "string", "enum": ["yes", "no", "unclear"]},
                        "pain": {"type": "string"},
                        "severity": {"type": "integer", "minimum": 0, "maximum": 3},
                        "sentiment": {"type": "string", "enum": ["negative", "mixed", "neutral", "positive"]},
                        "scale": {"type": "string", "enum": ["enterprise", "mid", "small", "unknown"]},
                        "scale_evidence": {"type": "string"},
                    },
                    "required": ["id", "relevant", "theme", "about_company", "pain", "severity", "sentiment", "scale", "scale_evidence"],
                },
            }
        },
        "required": ["labels"],
    },
}

PLAN_SYSTEM = """You plan customer-feedback research. Turn the user's scope into
themes and short search queries written the way customers talk, not the way
marketing does ("snowflake bill too high", not "cost optimization solution").

Rules:
- If the user listed options or themes, use exactly those as the themes, in order.
  Otherwise derive 3-6 themes from the scope.
- 4-6 queries per theme, 2-6 words each. Most should include the company or
  product name so general sources (Hacker News, Reddit, Stack Overflow) find it.
- Suggest subreddits where this company's customers talk (without "r/"), the
  company's GitHub org(s) and the most relevant public repos ("owner/repo").
  Leave a list empty rather than guess wildly.
- audience: who the feedback should come from. notes: anything the analyst
  should keep in mind (e.g. constraints in the attached context)."""

LABEL_SYSTEM = """You label public feedback items for a customer research report.
For every item return one label:
- relevant: does it say something about the experience of using {company}
  (or a direct alternative) that bears on one of the themes? Job posts, ads,
  spam and off-topic mentions are not relevant. Neither are posts by people
  who work for {company} (e.g. "I work for {company}"), nor product
  announcements, tutorials or promotions by vendors, partners or consultants,
  unless they report a specific customer's problem.
- theme: the best matching theme name from the list, exactly as written, or "other".
- about_company: "yes" if the person is talking about {company} itself,
  "no" if about the category or a competitor, "unclear" otherwise.
- pain: one sentence paraphrasing the specific problem, wish or praise. Do not
  quote more than a few words. Empty if not relevant.
- severity: 0 none or praise, 1 annoyance, 2 costs real time or money,
  3 blocker, data/trust problem, or a reason to leave.
- sentiment: negative | mixed | neutral | positive.
- scale: the size of the customer organisation, ONLY from what the item states
  in its "who", "title" or "text" fields. Never guess from tone, style or topic.
  "enterprise": company revenue of $1B+ (e.g. Gartner bands "1B-10B USD",
  "10B+ USD", "30B+ USD"), 10,000+ employees (e.g. "10,001+ employees"), a named
  Fortune 500 / Global 2000 company, or stated spend on {company} of about
  $500k+ a year (e.g. "$50k a month", "seven-figure contract").
  "mid": revenue $50M-$1B, 1,000-10,000 employees, or stated spend $50k-$500k a
  year. Note: G2's "Enterprise (>1000 emp.)" segment alone means "mid", not
  "enterprise". "small": under 1,000 employees or small stated spend.
  "unknown": nothing stated (most forum posts and GitHub issues). Vague words
  with no figure, band or named company ("a large enterprise", "a big bank",
  "at scale") are "unknown". A named company counts as "enterprise" from its
  name alone only if it is widely known to be Fortune 500 / Global 2000;
  otherwise its size must be stated in the item. Do not use your own estimate
  of a company's revenue or headcount.
  Spend: convert to a yearly figure before deciding ($50k/month = $600k/year,
  so enterprise; $8k/year = small). Revenue bands: use the band's LOWER bound
  ($50M-1B is mid; $1B-3B, $3B-10B, $10B-30B and 30B+ are enterprise).
  Employee bands: 1,001-5,000 and 5,001-10,000 are mid; 10,001+ is enterprise.
  If an item summarises several reviewers of different sizes, use the size of
  the reviewer the specific point is attributed to; if it isn't attributable
  to one reviewer, use "unknown".
- scale_evidence: the exact stated fact you used (e.g. "Gartner: 10B+ USD,
  Banking", "says bill is $80k/month"), or empty when scale is unknown.
Label every id you are given, and only those ids."""

REPORT_SYSTEM = """You write evidence reports from public customer feedback.
You are given labelled items, each with a number like [12]. Rules:
- Every claim about what customers say must cite item numbers, e.g. [3][17].
  Never cite a number you weren't given. Never invent feedback.
- Paraphrase. Quote at most a few words from any one item.
- Say when evidence is thin, old, from one source, or about the category
  rather than {company} itself. Volume of posts is not prevalence; don't
  turn counts into market percentages.
- Write in plain, specific language. No filler, no marketing tone.
- Output GitHub-flavoured Markdown only. Do not add a Sources list; it is
  appended automatically."""


SPLIT_STRUCTURE = """Write this report split by customer size. Each item has a segment:
"Enterprise", "Mid-size and small" or "Size not stated". Use ONLY that field for
size; never guess a segment from tone or topic. When a segment has only one or two
items on a point, say so and don't generalise from them.
Structure:
1. Summary: 4-6 bullets. Lead with what enterprise customers say, then mid-size and
   small customers, then how the two differ. Mention what the size-not-stated items
   (mostly developers on GitHub and Hacker News) add only where it matters.
2. One section per theme (in the order given), each with these sub-headings:
   - **Enterprise customers**: main pain points, ordered by how often and how
     severely they come up, with citations; what they wish existed.
   - **Mid-size and small customers**: the same.
   - **Size not stated**: 2-4 bullets on the main points, with citations.
   - **Where they differ**: 1-3 bullets comparing the groups, or say the evidence
     is too thin to compare.
   - **Positive feedback**, if any, noting which group said it.
   - **Evidence gaps**: including which group is missing or thin.
3. Differences across themes: what matters more to enterprise customers vs smaller
   ones, and where they agree.
"""

SPLIT_RANK = """4. Ranking: a table with one row per theme and columns: enterprise pain (high /
   medium / low / not enough evidence), mid-size and small pain (same scale), and a
   one-line takeaway. Then rank the themes for enterprise customers and, separately,
   for smaller customers, with one line of reasoning each.
"""


def _json_object(text: str) -> dict | None:
    """Pull the first JSON object out of a text reply (handles ```json fences)."""
    if not text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _label_dicts(data) -> list[dict]:
    """Normalise the labels the model returned.

    Models sometimes send `labels` as a JSON string, or as a list of JSON
    strings, instead of a list of objects. Anything unreadable is dropped.
    """
    labels = data.get("labels", []) if isinstance(data, dict) else data
    if isinstance(labels, str):
        try:
            labels = json.loads(labels)
        except json.JSONDecodeError:
            parsed = _json_object(labels)
            labels = parsed.get("labels", []) if parsed else []
    if isinstance(labels, dict):
        labels = labels.get("labels", [labels])
    out = []
    for raw in labels if isinstance(labels, list) else []:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                continue
        if isinstance(raw, dict):
            out.append(raw)
    return out


def _to_label(raw: dict) -> Label:
    """Build a Label, coercing loosely typed fields."""
    fields = {k: raw[k] for k in Label.__dataclass_fields__ if k in raw}
    rel = fields.get("relevant", False)
    fields["relevant"] = rel if isinstance(rel, bool) else str(rel).strip().lower() in ("true", "yes", "1")
    try:
        fields["severity"] = int(fields.get("severity", 0))
    except (TypeError, ValueError):
        fields["severity"] = 0
    if fields.get("scale") not in ("enterprise", "mid", "small", "unknown"):
        fields["scale"] = "unknown"
    for key in ("theme", "about_company", "pain", "sentiment", "scale_evidence"):
        if key in fields and not isinstance(fields[key], str):
            fields[key] = str(fields[key])
    return Label(**fields)


class LLM:
    def __init__(self, settings: Settings, client=None):
        self.settings = settings
        self.model = settings.model
        if client is None:
            import anthropic

            if not settings.anthropic_api_key:
                raise RuntimeError("ANTHROPIC_API_KEY is not set (see .env.example)")
            client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
        self.client = client

    # --- helpers --------------------------------------------------------------

    def _forced_tool(self, system: str, content, tool: dict, max_tokens: int = 8000) -> dict:
        """Get structured output by asking the model to call `tool`.

        Uses tool_choice "auto" (some models reject forced tool choice) plus an
        explicit instruction, and falls back to parsing a JSON object from the
        text reply. Retries once if neither is present.
        """
        instruction = (
            f"\n\nRespond ONLY by calling the `{tool['name']}` tool exactly once with the complete result. "
            "Do not reply with prose."
        )
        last_text = ""
        for _ in range(2):
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=max_tokens,
                system=system + instruction,
                messages=[{"role": "user", "content": content}],
                tools=[tool],
                tool_choice={"type": "auto"},
            )
            for block in resp.content:
                if getattr(block, "type", "") == "tool_use" and getattr(block, "name", tool["name"]) == tool["name"]:
                    return dict(block.input)
            last_text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")
            parsed = _json_object(last_text)
            if parsed is not None:
                return parsed
        raise RuntimeError(f"model did not call {tool['name']}; reply began: {last_text[:200]!r}")

    @staticmethod
    def context_blocks(path: str | Path | None) -> list[dict]:
        """Attach a PDF or text file the user gave as extra context."""
        if not path:
            return []
        p = Path(path)
        if p.suffix.lower() == ".pdf":
            data = base64.standard_b64encode(p.read_bytes()).decode()
            return [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}]
        return [{"type": "text", "text": f"Attached context ({p.name}):\n\n{p.read_text(encoding='utf-8')}"}]

    # --- step 1: plan ---------------------------------------------------------

    def plan(
        self,
        company: str,
        scope: str,
        options: list[str] | None = None,
        audience: str = "",
        context_file: str | None = None,
    ) -> Plan:
        ask = [f"Company / product: {company}", f"Scope: {scope}"]
        if options:
            ask.append("Options to research (use these as the themes):\n" + "\n".join(f"- {o}" for o in options))
        if audience:
            ask.append(f"Audience: {audience}")
        content = self.context_blocks(context_file) + [{"type": "text", "text": "\n\n".join(ask)}]
        data = self._forced_tool(PLAN_SYSTEM, content, PLAN_TOOL)
        themes = [Theme(name=t["name"], description=t.get("description", ""), queries=t.get("queries", [])) for t in data.get("themes", [])]
        if options:
            # The user's option list is authoritative: keep their names and order,
            # reusing the model's queries by name match, then by position.
            by_name = {t.name.lower(): t for t in themes}
            fixed = []
            for idx, opt in enumerate(options):
                match = by_name.get(opt.lower()) or (themes[idx] if idx < len(themes) and len(themes) == len(options) else None)
                if match:
                    fixed.append(Theme(name=opt, description=match.description, queries=match.queries))
                else:
                    fixed.append(Theme(name=opt, description=opt, queries=[f"{company} {opt}"]))
            themes = fixed
        return Plan(
            company=company,
            scope=scope,
            themes=themes,
            subreddits=[s.removeprefix("r/") for s in data.get("subreddits", [])],
            github_orgs=data.get("github_orgs", []),
            github_repos=data.get("github_repos", []),
            audience=audience or data.get("audience", ""),
            notes=data.get("notes", ""),
        )

    # --- step 2: label --------------------------------------------------------

    def label(self, plan: Plan, items: list[FeedbackItem], batch_size: int = 20, progress=None, on_batch=None) -> list[Label]:
        """Label items in batches. on_batch(labels) is called after each batch, so callers can save progress."""
        theme_list = "\n".join(f"- {t.name}: {t.description}" for t in plan.themes)
        system = LABEL_SYSTEM.format(company=plan.company)
        labels: list[Label] = []
        for start in range(0, len(items), batch_size):
            batch = items[start : start + batch_size]
            got: dict[str, Label] = {}
            pending = list(batch)
            for _attempt in range(3):
                # Claude sometimes labels only part of a batch: resend just the missing items.
                wanted = {it.id for it in pending}
                try:
                    data = self._forced_tool(system, self._label_content(plan, theme_list, pending), LABEL_TOOL)
                except RuntimeError:
                    data = {}
                for raw in _label_dicts(data):
                    if raw.get("id") in wanted:
                        got[raw["id"]] = _to_label(raw)
                pending = [it for it in pending if it.id not in got]
                if not pending:
                    break
            batch_labels = [got.get(it.id, Label(id=it.id, relevant=False, labelled=False)) for it in batch]
            labels.extend(batch_labels)
            if on_batch:
                on_batch(batch_labels)
            if progress:
                progress(min(start + batch_size, len(items)), len(items))
        return labels

    @staticmethod
    def _label_content(plan: Plan, theme_list: str, items: list[FeedbackItem]) -> str:
        payload = [
            {
                "id": it.id,
                "source": it.source,
                "date": it.created_at,
                "title": truncate(it.title, 200),
                "who": truncate(it.author, 300),
                "text": truncate(it.text, 1500),
            }
            for it in items
        ]
        return (
            f"Company: {plan.company}\nScope: {plan.scope}\nThemes:\n{theme_list}\n\n"
            f"Items:\n{json.dumps(payload, ensure_ascii=False)}"
        )

    # --- step 3: report -------------------------------------------------------

    def write_report(self, plan: Plan, numbered: list[tuple[int, FeedbackItem, Label]], coverage_md: str, rank: bool,
                     segments_md: str = "") -> str:
        """Write the report body. With segments_md, write it split by customer size."""
        split = bool(segments_md)
        lines = []
        for n, it, lab in numbered:
            seg = f"segment={SEGMENT_NAMES[segment(lab)]} | " if split else ""
            lines.append(
                f"[{n}] {seg}theme={lab.theme} | source={it.source} | date={it.created_at or 'unknown'} | "
                f"about_company={lab.about_company} | severity={lab.severity} | sentiment={lab.sentiment} | "
                f"customer_scale={lab.scale}{(' (' + lab.scale_evidence + ')') if lab.scale_evidence else ''}\n"
                f"    pain: {lab.pain}\n    text: {truncate(it.text, 700)}"
            )
        themes = "\n".join(f"- {t.name}: {t.description}" for t in plan.themes)
        structure = (
            "Structure:\n"
            "1. Summary: 3-5 bullets on what customers say across all themes.\n"
            "2. One section per theme (in the order given), each with: the main pain points "
            "grouped and ordered by how often and how severely they come up, with citations; "
            "what customers wish existed; positive feedback if any; the job-to-be-done in one "
            "sentence ('When..., I want to..., so I can...'); and evidence gaps.\n"
            "3. Patterns across themes and notable disagreements between sources.\n"
        )
        if split:
            structure = SPLIT_STRUCTURE
        if rank and split:
            structure += SPLIT_RANK
        elif rank:
            structure += (
                "4. Comparison: a table with one row per theme: strength of evidence, severity, "
                "share about the company itself vs the category, and a one-line takeaway. "
                "Then rank the themes by customer pain, with reasoning.\n"
            )
        content = (
            f"Company: {plan.company}\nScope: {plan.scope}\nAudience: {plan.audience}\n"
            f"Analyst notes: {plan.notes}\nThemes:\n{themes}\n\n"
            f"Source coverage for this run:\n{coverage_md}\n\n"
            + (f"Relevant items by customer size (computed; already shown above your text, don't repeat it):\n{segments_md}\n\n" if split else "")
            + f"{structure}\n"
            f"Items:\n" + "\n".join(lines)
        )
        resp = self.client.messages.create(
            model=self.model,
            max_tokens=16000,
            system=REPORT_SYSTEM.format(company=plan.company),
            messages=[{"role": "user", "content": content}],
        )
        return "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text").strip()
