"""Assemble the Markdown report and the evidence CSV."""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

from .models import SEGMENT_NAMES, SEGMENTS, FeedbackItem, Label, Plan, SourceReport, meets_scale, segment
from .sources import REGISTRY


def coverage_markdown(reports: list[SourceReport], relevant_by_source: dict[str, int] | None = None) -> str:
    relevant_by_source = relevant_by_source or {}
    rows = ["| Source | Status | Collected | Relevant | Note |", "| --- | --- | --- | --- | --- |"]
    for r in reports:
        label = REGISTRY[r.name].label if r.name in REGISTRY else r.name
        note = (r.note or "").replace("|", "/")
        if r.errors and r.status == "ok":
            note = (note + f"; {len(r.errors)} query error(s)").strip("; ")
        rows.append(f"| {label} | {r.status} | {r.collected} | {relevant_by_source.get(r.name, 0)} | {note} |")
    return "\n".join(rows)


def number_relevant(
    items: list[FeedbackItem], labels: list[Label], plan: Plan, per_theme: int = 60, min_scale: str = "any"
) -> list[tuple[int, FeedbackItem, Label]]:
    """Pick the relevant items (at or above min_scale), strongest first within each theme, and number them."""
    by_id = {l.id: l for l in labels}
    order = [t.name for t in plan.themes] + ["other"]
    buckets: dict[str, list[tuple[FeedbackItem, Label]]] = {name: [] for name in order}
    for it in items:
        lab = by_id.get(it.id)
        if not lab or not lab.relevant or not meets_scale(lab, min_scale):
            continue
        theme = lab.theme if lab.theme in buckets else "other"
        buckets[theme].append((it, lab))
    out: list[tuple[int, FeedbackItem, Label]] = []
    n = 1
    for theme in order:
        ranked = sorted(
            buckets[theme],
            key=lambda pair: (pair[1].severity, pair[1].about_company == "yes", pair[0].created_at),
            reverse=True,
        )
        for it, lab in ranked[:per_theme]:
            out.append((n, it, lab))
            n += 1
    return out


def _strongest(pairs):
    return sorted(pairs, key=lambda p: (p[1].severity, p[1].about_company == "yes", p[0].created_at), reverse=True)


def number_relevant_split(
    items: list[FeedbackItem], labels: list[Label], plan: Plan, sized_per_theme: int = 40, unstated_per_theme: int = 25
) -> list[tuple[int, FeedbackItem, Label]]:
    """Like number_relevant, but keeps items with a stated customer size ahead
    of the rest, so the few sized items aren't crowded out by GitHub/HN volume.
    Within each theme: enterprise, then mid/small, then size not stated."""
    by_id = {l.id: l for l in labels}
    order = [t.name for t in plan.themes] + ["other"]
    buckets = {name: {seg: [] for seg in SEGMENTS} for name in order}
    for it in items:
        lab = by_id.get(it.id)
        if not lab or not lab.relevant:
            continue
        theme = lab.theme if lab.theme in buckets else "other"
        buckets[theme][segment(lab)].append((it, lab))
    caps = {"enterprise": sized_per_theme, "smaller": sized_per_theme, "unstated": unstated_per_theme}
    out, n = [], 1
    for theme in order:
        for seg in SEGMENTS:
            for it, lab in _strongest(buckets[theme][seg])[: caps[seg]]:
                out.append((n, it, lab))
                n += 1
    return out


def segment_table(items: list[FeedbackItem], labels: list[Label], plan: Plan) -> str:
    """Counts of relevant items per theme and customer-size group (all relevant
    items, before any cap), with average severity. Computed, not written by the model."""
    wanted = {it.id for it in items}
    order = [t.name for t in plan.themes] + ["other"]
    cells: dict[str, dict[str, list[int]]] = {t: {seg: [] for seg in SEGMENTS} for t in order}
    for lab in labels:
        if lab.id not in wanted or not lab.relevant:
            continue
        theme = lab.theme if lab.theme in cells else "other"
        cells[theme][segment(lab)].append(lab.severity)

    def cell(sev: list[int]) -> str:
        return f"{len(sev)} (avg severity {sum(sev) / len(sev):.1f})" if sev else "0"

    head = "| Theme | " + " | ".join(SEGMENT_NAMES[s] for s in SEGMENTS) + " |"
    rows = [head, "| --- |" + " --- |" * len(SEGMENTS)]
    totals = {seg: [] for seg in SEGMENTS}
    for theme in order:
        if theme == "other" and not any(cells[theme].values()):
            continue
        rows.append(f"| {theme} | " + " | ".join(cell(cells[theme][s]) for s in SEGMENTS) + " |")
        for s in SEGMENTS:
            totals[s] += cells[theme][s]
    rows.append("| **All themes** | " + " | ".join(f"**{cell(totals[s])}**" for s in SEGMENTS) + " |")
    note = ("Severity: 0 praise or none, 1 annoyance, 2 costs real time or money, 3 blocker or reason to leave. "
            "Counts are items found, not how common a problem is.")
    return "\n".join(rows) + "\n\n" + note


def sources_markdown(numbered: list[tuple[int, FeedbackItem, Label]]) -> str:
    lines = ["## Sources", ""]
    for n, it, _ in numbered:
        title = (it.title or it.text[:80]).replace("\n", " ").replace("[", "(").replace("]", ")")
        when = f", {it.created_at}" if it.created_at else ""
        link = f"[{title}]({it.url})" if it.url.startswith("http") else f"{title} ({it.url})"
        lines.append(f"{n}. {link} ({it.source}{when})")
    return "\n".join(lines)


def assemble(plan: Plan, body: str, coverage_md: str, numbered, since: date | None, min_scale: str = "any",
             segments_md: str = "") -> str:
    scale_line = (
        f"**Customers:** {min_scale} and larger only (by stated company size or spend; items with no stated size are excluded)  "
        if min_scale not in ("", "any", None) else ""
    )
    if segments_md:
        scale_line = ("**Customers:** split by stated size. Enterprise: $1B+ revenue, 10,000+ employees, a Fortune 500 / "
                      "Global 2000 company, or about $500k+ a year on " + plan.company + ". Mid-size and small: a stated "
                      "size below that. Size not stated: everything else (most forum posts and GitHub issues).  ")
    header = [
        f"# Customer feedback: {plan.company}",
        "",
        f"**Scope:** {plan.scope}  ",
        f"**Themes:** {', '.join(t.name for t in plan.themes)}  ",
        f"**Run date:** {date.today().isoformat()}"
        + (f" · feedback since {since.isoformat()}" if since else "")
        + ("  " if scale_line else ""),
        *([scale_line] if scale_line else []),
        "",
        "## Coverage",
        "",
        coverage_md,
        "",
        *(["## Feedback by customer size", "", segments_md, ""] if segments_md else []),
    ]
    return "\n".join(header) + "\n" + body.strip() + "\n\n" + sources_markdown(numbered) + "\n"


def write_evidence_csv(path: Path, numbered) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["n", "theme", "source", "date", "about_company", "customer_segment", "customer_scale", "scale_evidence",
                    "severity", "sentiment", "pain", "url", "title"])
        for n, it, lab in numbered:
            w.writerow([n, lab.theme, it.source, it.created_at, lab.about_company, SEGMENT_NAMES[segment(lab)],
                        lab.scale, lab.scale_evidence,
                        lab.severity, lab.sentiment, lab.pain, it.url, it.title])
