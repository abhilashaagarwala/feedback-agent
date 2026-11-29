"""End-to-end run: plan -> collect -> label -> report."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from .config import Settings
from .llm import LLM
from .models import FeedbackItem, Label, Plan, SourceReport, looks_unlabelled
from .report import assemble, coverage_markdown, number_relevant, number_relevant_split, segment_table, write_evidence_csv
from .sources import REGISTRY
from .sources.imports import Imports
from .sources.web import WebSearch

Log = Callable[[str], None]


@dataclass
class RunOptions:
    sources: list[str]
    since: date | None = None
    per_query: int = 25
    max_items: int = 400
    imports_dir: str = "imports"
    web_searches: int = 5
    rank: bool = False
    min_scale: str = "any"
    split_scale: bool = False
    out_dir: str = "runs"
    extra: dict = field(default_factory=dict)


def make_source(name: str, settings: Settings, opts: RunOptions, llm: LLM | None):
    cls = REGISTRY[name]
    if cls is Imports:
        return Imports(settings, folder=opts.imports_dir)
    if issubclass(cls, WebSearch):
        src = cls(settings, llm_client=llm.client if llm else None, max_searches=opts.web_searches)
        if opts.split_scale and hasattr(src, "by_size"):
            src.by_size = True  # extra searches for customers of each stated size
        return src
    return cls(settings)


def _text_key(it: FeedbackItem) -> str:
    words = re.findall(r"[a-z0-9]+", f"{it.title} {it.text}".lower())
    return " ".join(words[:60]) if len(words) >= 12 else ""


def dedupe(items: list[FeedbackItem]) -> list[FeedbackItem]:
    """Drop repeats: the same URL, or the same text at a different URL (cross-posts,
    reposts, the same review syndicated to two pages)."""
    best: dict[str, FeedbackItem] = {}
    for it in items:
        key = it.url.rstrip("/") or it.id
        if key not in best or len(it.text) > len(best[key].text):
            best[key] = it
    seen: dict[str, FeedbackItem] = {}
    out: list[FeedbackItem] = []
    for it in best.values():
        tk = _text_key(it)
        if tk and tk in seen:
            continue
        if tk:
            seen[tk] = it
        out.append(it)
    return out


def round_robin(items: list[FeedbackItem], cap: int) -> list[FeedbackItem]:
    """Cap the item count while keeping every source represented."""
    if len(items) <= cap:
        return items
    by_source: dict[str, list[FeedbackItem]] = {}
    for it in items:
        by_source.setdefault(it.source, []).append(it)
    out: list[FeedbackItem] = []
    queues = list(by_source.values())
    while len(out) < cap and any(queues):
        for q in queues:
            if q and len(out) < cap:
                out.append(q.pop(0))
    return out


def new_run_dir(base: str, company: str) -> Path:
    slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-") or "run"
    path = Path(base) / f"{datetime.now():%Y%m%d-%H%M%S}-{slug}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def collect(plan: Plan, settings: Settings, opts: RunOptions, llm: LLM | None, log: Log) -> tuple[list[FeedbackItem], list[SourceReport]]:
    items: list[FeedbackItem] = []
    reports: list[SourceReport] = []
    for name in opts.sources:
        source = make_source(name, settings, opts, llm)
        log(f"· {source.label}: collecting…")
        found, rep = source.collect(plan, opts.since, opts.per_query)
        log(f"  {rep.status}: {rep.collected} item(s){(' — ' + rep.note) if rep.note else ''}")
        for it in found:
            it.extra.setdefault("collector", source.name)
        items.extend(found)
        reports.append(rep)
    return dedupe(items), reports


def run(
    settings: Settings,
    opts: RunOptions,
    company: str,
    scope: str,
    options: list[str] | None = None,
    audience: str = "",
    context_file: str | None = None,
    plan: Plan | None = None,
    llm: LLM | None = None,
    log: Log = print,
) -> Path:
    llm = llm or LLM(settings)
    if (opts.min_scale not in ("", "any") or opts.split_scale) and "enterprise" not in opts.sources:
        # Most public posts don't state company size; add the large-company search.
        opts = replace(opts, sources=[*opts.sources, "enterprise"])
        log(f"Adding the large-company source because {'--split-scale' if opts.split_scale else '--min-scale'} is set.")
    run_dir = new_run_dir(opts.out_dir, company)

    if plan is None:
        log("Planning searches…")
        plan = llm.plan(company, scope, options, audience, context_file)
    (run_dir / "plan.json").write_text(json.dumps(plan.to_dict(), indent=2), encoding="utf-8")
    log(f"  {len(plan.themes)} theme(s), {len(plan.all_queries())} queries")

    log("Collecting feedback…")
    items, reports = collect(plan, settings, opts, llm, log)
    _write_jsonl(run_dir / "items.jsonl", [i.to_dict() for i in items])
    (run_dir / "coverage.json").write_text(json.dumps([asdict(r) for r in reports], indent=2), encoding="utf-8")

    selected = round_robin(items, opts.max_items)
    log(f"Selected {len(selected)} of {len(items)} item(s) for labelling.")
    try:
        labels = relabel(run_dir, plan, selected, llm, log)
    except Exception as exc:
        raise RunInterrupted(run_dir, exc, labelled=False) from exc

    try:
        # Always write the full report; add the split and/or filtered versions if asked.
        base = replace(opts, min_scale="any", split_scale=False)
        last = write_report(run_dir, plan, selected, labels, reports, base, llm, log)
        if opts.split_scale:
            last = write_report(run_dir, plan, selected, labels, reports, replace(base, split_scale=True), llm, log)
        if opts.min_scale not in ("", "any"):
            last = write_report(run_dir, plan, selected, labels, reports, replace(base, min_scale=opts.min_scale), llm, log)
        return last
    except Exception as exc:
        raise RunInterrupted(run_dir, exc, labelled=True) from exc


class RunInterrupted(Exception):
    """A run stopped part-way (e.g. API credit ran out); progress is saved in run_dir."""

    def __init__(self, run_dir: Path, cause: Exception, labelled: bool):
        super().__init__(str(cause))
        self.run_dir = run_dir
        self.cause = cause
        self.labelled = labelled  # True if labels.jsonl is complete


def relabel(run_dir: Path, plan: Plan, items: list[FeedbackItem], llm: LLM, log: Log = print,
            only_missing: bool = False) -> list[Label]:
    """Label items with Claude and save labels.jsonl in the run folder.

    Progress is saved after every batch in labels.partial.jsonl. If a previous
    attempt stopped part-way, items it already labelled are not sent again.
    With only_missing, existing labels in labels.jsonl are kept and only items
    Claude never labelled are sent.
    """
    partial = run_dir / "labels.partial.jsonl"
    fields = set(Label.__dataclass_fields__)
    done = {}
    sources = [partial] + ([run_dir / "labels.jsonl"] if only_missing else [])
    for path in sources:
        for d in _read_jsonl(path):
            lab = Label(**{k: v for k, v in d.items() if k in fields})
            if not looks_unlabelled(lab):
                done.setdefault(lab.id, lab)
    todo = [it for it in items if it.id not in done]
    if done:
        log(f"Resuming: {len(done)} item(s) already labelled, {len(todo)} to go.")
    else:
        log(f"Labelling {len(todo)} item(s)…")

    def save(batch: list[Label]) -> None:
        with partial.open("a", encoding="utf-8") as fh:
            for lab in batch:
                fh.write(json.dumps(asdict(lab), ensure_ascii=False) + "\n")
        for lab in batch:
            done[lab.id] = lab

    if todo:
        llm.label(plan, todo, progress=lambda d, t: log(f"  {d}/{t}"), on_batch=save)
    labels = [done.get(it.id, Label(id=it.id, relevant=False, labelled=False)) for it in items]
    _write_jsonl(run_dir / "labels.jsonl", [asdict(l) for l in labels])
    partial.unlink(missing_ok=True)
    missing = sum(not l.labelled for l in labels)
    if missing:
        log(f"{missing} item(s) came back without a label after 3 tries. Retry just those with:\n"
            f"  feedback-scout report {run_dir} --relabel-missing")
    return labels


def write_report(run_dir: Path, plan: Plan, items, labels, reports, opts: RunOptions, llm: LLM, log: Log = print) -> Path:
    segments_md = ""
    if opts.split_scale:
        numbered = number_relevant_split(items, labels, plan)
        segments_md = segment_table(items, labels, plan)
        suffix = "-by-size"
    else:
        numbered = number_relevant(items, labels, plan, min_scale=opts.min_scale)
        suffix = "" if opts.min_scale in ("", "any") else f"-{opts.min_scale}"
    relevant_by_source: dict[str, int] = {}
    for _, it, _ in numbered:
        key = it.extra.get("collector", it.source)
        relevant_by_source[key] = relevant_by_source.get(key, 0) + 1
    cov = coverage_markdown(reports, relevant_by_source)
    if not numbered:
        body = (
            "_No relevant feedback was found. Check the coverage table: sources may be skipped or the queries too narrow._"
            if not suffix else
            f"_No relevant feedback from {opts.min_scale}-scale customers was found. Most public posts don't state company size; "
            "try --min-scale mid, or rerun without --min-scale._"
        )
    else:
        log(f"Writing report from {len(numbered)} relevant item(s)…")
        body = llm.write_report(plan, numbered, cov, opts.rank, segments_md)
    report_path = run_dir / f"report{suffix}.md"
    report_path.write_text(assemble(plan, body, cov, numbered, opts.since, opts.min_scale, segments_md), encoding="utf-8")
    write_evidence_csv(run_dir / f"evidence{suffix}.csv", numbered)
    log(f"Done: {report_path}")
    return report_path


def load_run(run_dir: Path) -> tuple[Plan, list[FeedbackItem], list[Label], list[SourceReport]]:
    plan = Plan.from_dict(json.loads((run_dir / "plan.json").read_text(encoding="utf-8")))
    items = [FeedbackItem.from_dict(d) for d in _read_jsonl(run_dir / "items.jsonl")]
    fields = set(Label.__dataclass_fields__)
    labels = [Label(**{k: v for k, v in d.items() if k in fields}) for d in _read_jsonl(run_dir / "labels.jsonl")]
    reports = [SourceReport(**d) for d in json.loads((run_dir / "coverage.json").read_text(encoding="utf-8"))]
    return plan, items, labels, reports


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
