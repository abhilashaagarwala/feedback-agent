from __future__ import annotations

from datetime import date

from conftest import fake_client, text_response, tool_response
from feedback_scout.cli import build_parser
from feedback_scout.llm import LLM
from feedback_scout.models import FeedbackItem, Label
from feedback_scout.pipeline import RunOptions, dedupe, load_run, round_robin, run
from feedback_scout.report import number_relevant


def _item(source, url, text="t", created="2025-01-01"):
    return FeedbackItem(source=source, url=url, text=text, created_at=created)


def test_dedupe_keeps_longest_text():
    a = _item("hn", "https://x/1", "short")
    b = _item("hn", "https://x/1/", "much longer text")
    assert [i.text for i in dedupe([a, b])] == ["much longer text"]


def test_round_robin_keeps_every_source():
    items = [_item("hn", f"h{i}") for i in range(10)] + [_item("reddit", "r1")]
    capped = round_robin(items, 3)
    assert {i.source for i in capped} == {"hn", "reddit"}


def test_number_relevant_orders_by_theme_then_severity(plan):
    i1, i2, i3 = _item("hn", "u1"), _item("hn", "u2"), _item("hn", "u3")
    labels = [
        Label(id=i1.id, relevant=True, theme="Data quality", severity=1),
        Label(id=i2.id, relevant=True, theme="Query cost", severity=3),
        Label(id=i3.id, relevant=False),
    ]
    numbered = number_relevant([i1, i2, i3], labels, plan)
    assert [(n, it.url) for n, it, _ in numbered] == [(1, "u2"), (2, "u1")]


def test_plan_keeps_user_options(settings):
    client = fake_client(tool_response("record_plan", {
        "themes": [{"name": "Something else", "description": "", "queries": ["q"]}],
        "subreddits": ["r/snowflake"], "github_orgs": ["snowflakedb"], "github_repos": [], "audience": "", "notes": "",
    }))
    plan = LLM(settings, client=client).plan("Snowflake", "scope", ["Query cost", "Data quality"])
    assert [t.name for t in plan.themes] == ["Query cost", "Data quality"]
    assert plan.subreddits == ["snowflake"]


def test_full_run_offline(tmp_path, settings, plan):
    imports = tmp_path / "imports"
    imports.mkdir()
    (imports / "g2_snowflake.md").write_text("url: https://g2.example/1\ndate: 2025-02-01\nThe bill is unpredictable and we can't see per-query cost.\n", encoding="utf-8")

    client = fake_client(
        # labels for the one item (id computed below), then the report
        tool_response("record_labels", {"labels": []}),
        text_response("## Summary\n\n- Cost visibility is the main complaint [1]."),
    )
    llm = LLM(settings, client=client)
    item_id = FeedbackItem(source="g2", url="https://g2.example/1", text="The bill is unpredictable and we can't see per-query cost.", created_at="2025-02-01").id
    client.messages.responses[0].content[0].input["labels"] = [
        {"id": item_id, "relevant": True, "theme": "Query cost", "about_company": "yes", "pain": "No per-query cost visibility", "severity": 2, "sentiment": "negative"}
    ]

    opts = RunOptions(sources=["imports"], since=date(2024, 1, 1), imports_dir=str(imports), out_dir=str(tmp_path / "runs"))
    report_path = run(settings, opts, "Snowflake", "cost", plan=plan, llm=llm, log=lambda m: None)

    text = report_path.read_text(encoding="utf-8")
    assert "# Customer feedback: Snowflake" in text
    assert "| Your imports | ok | 1 | 1 |" in text
    assert "1. [The bill is unpredictable" in text and "https://g2.example/1" in text
    assert (report_path.parent / "evidence.csv").exists()

    plan2, items, labels, reports = load_run(report_path.parent)
    assert plan2.company == "Snowflake" and len(items) == 1 and labels[0].relevant


def test_cli_parses_run_args():
    args = build_parser().parse_args([
        "run", "--company", "Snowflake", "--scope", "x", "--option", "A", "--option", "B",
        "--sources", "hackernews,reddit", "--subreddit", "snowflake", "--rank",
    ])
    assert args.option == ["A", "B"] and args.rank and args.sources == "hackernews,reddit"


def test_structured_output_uses_auto_tool_choice(settings):
    client = fake_client(tool_response("record_plan", {
        "themes": [{"name": "Cost", "description": "", "queries": ["snowflake cost"]}],
        "subreddits": [], "github_orgs": [], "github_repos": [], "audience": "", "notes": "",
    }))
    LLM(settings, client=client).plan("Snowflake", "scope")
    assert client.messages.calls[0]["tool_choice"] == {"type": "auto"}


def test_structured_output_falls_back_to_json_text(settings):
    reply = 'Here it is:\n```json\n{"themes": [{"name": "Cost", "description": "", "queries": ["q"]}], ' \
            '"subreddits": [], "github_orgs": [], "github_repos": [], "audience": "", "notes": ""}\n```'
    client = fake_client(text_response(reply))
    plan = LLM(settings, client=client).plan("Snowflake", "scope")
    assert [t.name for t in plan.themes] == ["Cost"]


def test_structured_output_retries_then_fails(settings):
    import pytest

    client = fake_client(text_response("no json here"), text_response("still none"))
    with pytest.raises(RuntimeError, match="did not call"):
        LLM(settings, client=client).plan("Snowflake", "scope")
    assert len(client.messages.calls) == 2


def test_imports_is_opt_in():
    from feedback_scout.sources import DEFAULT_SOURCES

    assert "imports" not in DEFAULT_SOURCES and "stackoverflow" in DEFAULT_SOURCES
    assert "reviewsites" in DEFAULT_SOURCES


def test_min_scale_filter_and_csv_columns(tmp_path, plan):
    from feedback_scout.models import Label, meets_scale
    from feedback_scout.report import write_evidence_csv

    big, mid, unk = _item("gartner", "g1"), _item("g2", "g2"), _item("hn", "h1")
    labels = [
        Label(id=big.id, relevant=True, theme="Query cost", severity=2, scale="enterprise", scale_evidence="Gartner: 10B+ USD"),
        Label(id=mid.id, relevant=True, theme="Query cost", severity=3, scale="mid", scale_evidence="G2: Enterprise (>1000 emp.)"),
        Label(id=unk.id, relevant=True, theme="Query cost", severity=3),
    ]
    assert [it.url for _, it, _ in number_relevant([big, mid, unk], labels, plan, min_scale="enterprise")] == ["g1"]
    assert {it.url for _, it, _ in number_relevant([big, mid, unk], labels, plan, min_scale="mid")} == {"g1", "g2"}
    assert len(number_relevant([big, mid, unk], labels, plan)) == 3
    assert meets_scale(labels[2], "any") and not meets_scale(labels[2], "mid")

    out = tmp_path / "e.csv"
    write_evidence_csv(out, number_relevant([big], labels, plan))
    header, row = out.read_text().splitlines()[:2]
    assert "customer_scale,scale_evidence" in header and "Gartner: 10B+ USD" in row


def test_filtered_run_writes_both_reports(tmp_path, settings, plan):
    imports = tmp_path / "imports"
    imports.mkdir()
    (imports / "gartner_snowflake.md").write_text("url: https://gartner.example/1\ndate: 2025-02-01\nBanking, 10B+ USD. Bills are unpredictable.\n", encoding="utf-8")
    item_id = FeedbackItem(source="gartner", url="https://gartner.example/1", text="Banking, 10B+ USD. Bills are unpredictable.", created_at="2025-02-01").id
    client = fake_client(
        # the large-company source (added by min_scale) makes three search calls first
        text_response("[]"), text_response("[]"), text_response("[]"),
        tool_response("record_labels", {"labels": [{"id": item_id, "relevant": True, "theme": "Query cost", "about_company": "yes",
                                                     "pain": "Unpredictable bills", "severity": 2, "sentiment": "negative",
                                                     "scale": "enterprise", "scale_evidence": "Gartner: 10B+ USD"}]}),
        text_response("## Summary\n\n- full [1]"),
        text_response("## Summary\n\n- enterprise [1]"),
    )
    opts = RunOptions(sources=["imports"], since=date(2024, 1, 1), imports_dir=str(imports),
                      out_dir=str(tmp_path / "runs"), min_scale="enterprise")
    path = run(settings, opts, "Snowflake", "cost", plan=plan, llm=LLM(settings, client=client), log=lambda m: None)
    assert path.name == "report-enterprise.md"
    assert (path.parent / "report.md").exists() and (path.parent / "evidence-enterprise.csv").exists()
    assert "enterprise and larger only" in path.read_text()
    assert "customer_scale=enterprise (Gartner: 10B+ USD)" in client.messages.calls[5]["messages"][0]["content"]


def test_load_run_tolerates_old_labels(tmp_path, plan):
    import json
    from feedback_scout.pipeline import load_run

    (tmp_path / "plan.json").write_text(json.dumps(plan.to_dict()))
    (tmp_path / "items.jsonl").write_text("")
    (tmp_path / "labels.jsonl").write_text(json.dumps({"id": "x", "relevant": True, "theme": "Query cost"}) + "\n")
    (tmp_path / "coverage.json").write_text("[]")
    _, _, labels, _ = load_run(tmp_path)
    assert labels[0].scale == "unknown"


def test_labeller_sees_reviewer_details(settings, plan):
    item = FeedbackItem(source="gartner", url="https://gartner.example/r", text="Costs are hard to predict.",
                        author="Gartner: Data and Analytics Manager, Insurance, 10B-30B USD")
    client = fake_client(*[tool_response("record_labels", {"labels": []}) for _ in range(3)])
    LLM(settings, client=client).label(plan, [item])
    sent = client.messages.calls[0]["messages"][0]["content"]
    system = client.messages.calls[0]["system"]
    assert "10B-30B USD" in sent and '"who"' in sent
    assert "$50k/month = $600k/year" in system and "10,001+ is enterprise" in system


def test_label_handles_stringly_typed_output(settings, plan):
    import json as _json

    a, b, c = _item("hn", "u1"), _item("hn", "u2"), _item("hn", "u3")
    as_strings = [_json.dumps({"id": a.id, "relevant": "true", "theme": "Query cost", "about_company": "yes",
                               "pain": "p", "severity": "2", "sentiment": "negative", "scale": "huge", "scale_evidence": ""})]
    whole_string = _json.dumps([{"id": b.id, "relevant": True, "theme": "Query cost", "about_company": "yes",
                                 "pain": "p", "severity": 1, "sentiment": "negative", "scale": "mid", "scale_evidence": "x"}])
    client = fake_client(
        tool_response("record_labels", {"labels": as_strings}),
        tool_response("record_labels", {"labels": whole_string}),
        tool_response("record_labels", {"labels": ["not json", 42]}),
        tool_response("record_labels", {"labels": []}),
        tool_response("record_labels", {"labels": []}),
    )
    llm = LLM(settings, client=client)
    la = llm.label(plan, [a])[0]
    lb = llm.label(plan, [b])[0]
    lc = llm.label(plan, [c])[0]  # garbage, then empty retry: falls back to not relevant, no crash
    assert la.relevant is True and la.severity == 2 and la.scale == "unknown"
    assert lb.relevant is True and lb.scale == "mid"
    assert lc.relevant is False and lc.labelled is False
    assert len(client.messages.calls) == 5


def test_min_scale_adds_enterprise_source(tmp_path, settings, plan):
    logs = []
    client = fake_client()  # no LLM calls needed: enterprise source is skipped without a key in this settings copy
    from feedback_scout.config import Settings
    no_key = Settings()
    opts = RunOptions(sources=["imports"], imports_dir=str(tmp_path / "none"), out_dir=str(tmp_path / "runs"), min_scale="enterprise")
    run(no_key, opts, "Snowflake", "cost", plan=plan, llm=LLM(settings, client=client), log=logs.append)
    assert any("Adding the large-company source" in m for m in logs)
    assert any("Large-company accounts" in m for m in logs)


def _label_reply(items):
    return tool_response("record_labels", {"labels": [
        {"id": it.id, "relevant": True, "theme": "Query cost", "about_company": "yes", "pain": "p",
         "severity": 1, "sentiment": "negative", "scale": "unknown", "scale_evidence": ""} for it in items]})


def test_relabel_saves_progress_and_resumes(tmp_path, settings, plan):
    from feedback_scout.pipeline import relabel

    items = [_item("hn", f"u{i}") for i in range(30)]

    class OutOfCredit(Exception):
        pass

    class Flaky:
        def __init__(self):
            self.calls = 0

        def create(self, **kw):
            self.calls += 1
            if self.calls == 1:
                return _label_reply(items[:20])
            raise OutOfCredit("Your credit balance is too low")

    from types import SimpleNamespace
    flaky = SimpleNamespace(messages=Flaky())
    import pytest
    with pytest.raises(OutOfCredit):
        relabel(tmp_path, plan, items, LLM(settings, client=flaky), log=lambda m: None)
    assert len((tmp_path / "labels.partial.jsonl").read_text().splitlines()) == 20
    assert not (tmp_path / "labels.jsonl").exists()

    logs = []
    client = fake_client(_label_reply(items[20:]))
    labels = relabel(tmp_path, plan, items, LLM(settings, client=client), log=logs.append)
    assert len(client.messages.calls) == 1  # only the 10 unfinished items were sent
    sent = client.messages.calls[0]["messages"][0]["content"]
    assert items[0].id not in sent and items[25].id in sent
    assert all(l.relevant for l in labels) and len(labels) == 30
    assert (tmp_path / "labels.jsonl").exists() and not (tmp_path / "labels.partial.jsonl").exists()
    assert any("Resuming: 20" in m for m in logs)


def test_cli_prints_resume_command_when_credit_runs_out(tmp_path, monkeypatch, capsys, settings, plan):
    from feedback_scout import cli
    from feedback_scout.pipeline import RunInterrupted

    class Err(Exception):
        body = {"type": "error", "error": {"message": "Your credit balance is too low to access the Anthropic API."}}

    def boom(args):
        raise RunInterrupted(tmp_path / "runs" / "x", Err(), labelled=False)

    monkeypatch.setattr(cli, "cmd_run", boom)
    code = cli.main(["run", "--company", "Snowflake", "--scope", "s", "--min-scale", "enterprise"])
    err = capsys.readouterr().err
    assert code == 1
    assert "credit balance is too low" in err and "platform.claude.com/settings/billing" in err
    assert "--relabel --min-scale enterprise" in err


def test_split_report_groups_by_size(tmp_path, settings, plan):
    from feedback_scout.models import FeedbackItem, Label, SourceReport
    from feedback_scout.pipeline import RunOptions, write_report
    from feedback_scout.report import number_relevant_split, segment_table

    theme = plan.themes[0].name
    big = FeedbackItem(source="gartner", url="g1", text="costs", created_at="2025-05-01")
    small = FeedbackItem(source="g2", url="g2", text="setup", created_at="2025-05-02")
    unk = [FeedbackItem(source="github", url=f"gh{i}", text="bug", created_at="2025-05-03") for i in range(30)]
    labels = [
        Label(id=big.id, relevant=True, theme=theme, severity=1, scale="enterprise", scale_evidence="10B+ USD"),
        Label(id=small.id, relevant=True, theme=theme, severity=2, scale="small", scale_evidence="Small-Business"),
        *[Label(id=u.id, relevant=True, theme=theme, severity=3) for u in unk],
    ]
    items = [*unk, small, big]
    numbered = number_relevant_split(items, labels, plan)
    assert [it.url for _, it, _ in numbered[:2]] == ["g1", "g2"]  # sized items first despite lower severity
    assert len(numbered) == 2 + 25  # size-not-stated capped per theme
    table = segment_table(items, labels, plan)
    assert f"| {theme} | 1 (avg severity 1.0) | 1 (avg severity 2.0) | 30 (avg severity 3.0) |" in table

    client = fake_client(text_response("## Summary\n\n- enterprise [1] vs smaller [2]"))
    from feedback_scout.llm import LLM
    run_dir = tmp_path / "r"
    run_dir.mkdir()
    path = write_report(run_dir, plan, items, labels, [SourceReport(name="github")],
                        RunOptions(sources=["github"], split_scale=True), LLM(settings, client=client), log=lambda m: None)
    assert path.name == "report-by-size.md"
    text = path.read_text()
    assert "## Feedback by customer size" in text and "Mid-size and small" in text
    sent = client.messages.calls[0]["messages"][0]["content"]
    assert "segment=Enterprise" in sent and "**Enterprise customers**" in sent
    assert "Mid-size and small" in (run_dir / "evidence-by-size.csv").read_text()


def test_label_resends_only_missing_items(settings, plan):
    from feedback_scout.llm import LLM
    from feedback_scout.models import FeedbackItem

    items = [FeedbackItem(source="hackernews", url=f"u{i}", text=f"t{i}") for i in range(3)]
    first = tool_response("record_labels", {"labels": [{"id": items[0].id, "relevant": True, "theme": "x", "pain": "p"}]})
    second = tool_response("record_labels", {"labels": [{"id": items[1].id, "relevant": True, "pain": "q"},
                                                      {"id": items[2].id, "relevant": False, "pain": ""}]})
    client = fake_client(first, second)
    labels = LLM(settings, client=client).label(plan, items)
    assert [l.relevant for l in labels] == [True, True, False] and all(l.labelled for l in labels)
    resent = client.messages.calls[1]["messages"][0]["content"]
    assert items[0].id not in resent and items[1].id in resent and items[2].id in resent


def test_relabel_missing_keeps_existing_labels(tmp_path, settings, plan):
    import json as _json
    from dataclasses import asdict
    from feedback_scout.llm import LLM
    from feedback_scout.models import FeedbackItem, Label
    from feedback_scout.pipeline import relabel

    items = [FeedbackItem(source="hackernews", url=f"u{i}", text=f"t{i}") for i in range(2)]
    good = Label(id=items[0].id, relevant=True, theme="x", pain="p")
    blank = Label(id=items[1].id, relevant=False)  # old-style placeholder
    (tmp_path / "labels.jsonl").write_text("\n".join(_json.dumps(asdict(l)) for l in (good, blank)))
    client = fake_client(tool_response("record_labels", {"labels": [{"id": items[1].id, "relevant": True, "pain": "new"}]}))
    labels = relabel(tmp_path, plan, items, LLM(settings, client=client), log=lambda m: None, only_missing=True)
    assert [l.pain for l in labels] == ["p", "new"]
    assert len(client.messages.calls) == 1 and items[0].id not in client.messages.calls[0]["messages"][0]["content"]


def test_dedupe_drops_same_text_at_different_urls():
    from feedback_scout.models import FeedbackItem
    from feedback_scout.pipeline import dedupe

    body = "Building my first data pipeline on Snowflake, looking for guidance before our POC with dbt and Fivetran next month"
    a = FeedbackItem(source="reddit", url="https://reddit.com/r/snowflake/comments/1", title="Pipeline", text=body)
    b = FeedbackItem(source="reddit", url="https://reddit.com/r/snowflake/comments/2", title="Pipeline", text=body)
    c = FeedbackItem(source="reddit", url="https://reddit.com/r/snowflake/comments/3", title="Other", text="thanks!")
    d = FeedbackItem(source="reddit", url="https://reddit.com/r/snowflake/comments/4", title="Other", text="thanks!")
    assert [i.url for i in dedupe([a, b, c, d])] == [a.url, c.url, d.url]  # short texts are never merged
