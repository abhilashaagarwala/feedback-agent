from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import httpx

from conftest import fake_client, mock_http, text_response
from feedback_scout.sources.discourse import Discourse
from feedback_scout.sources.github import GitHubIssues
from feedback_scout.sources.hackernews import HackerNews
from feedback_scout.sources.imports import Imports
from feedback_scout.sources.reddit import Reddit
from feedback_scout.sources.stackexchange import StackExchange
from feedback_scout.sources.web import WebSearch, parse_web_items


def test_hackernews_parses_hits_and_filters_by_date(settings, plan):
    def handler(request: httpx.Request):
        assert request.url.host == "hn.algolia.com"
        assert "created_at_i>" in request.url.params["numericFilters"]
        return httpx.Response(200, json={"hits": [
            {"objectID": "1", "comment_text": "<p>Snowflake bill <i>doubled</i></p>", "author": "a", "created_at": "2025-01-02T00:00:00Z"},
            {"objectID": "2", "title": "Ask HN: Snowflake costs?", "story_text": None, "created_at": "2024-06-01T00:00:00Z", "points": 10},
        ]})

    src = HackerNews(settings, http=mock_http(handler))
    src.request_delay = 0
    items, rep = src.collect(plan, date(2024, 1, 1), 10)
    assert rep.status == "ok"
    urls = {i.url for i in items}
    assert "https://news.ycombinator.com/item?id=1" in urls
    first = next(i for i in items if i.url.endswith("=1"))
    assert first.text == "Snowflake bill doubled"
    assert first.theme_hint in {"Query cost", "Data quality"}


def test_reddit_skips_without_credentials(plan):
    from feedback_scout.config import Settings

    src = Reddit(Settings())
    items, rep = src.collect(plan, None, 10)
    assert items == [] and rep.status == "skipped"
    assert "REDDIT_CLIENT_ID" in rep.note


def test_reddit_posts_and_comments(settings, plan):
    def handler(request: httpx.Request):
        if request.url.path == "/api/v1/access_token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer tok"
        if request.url.path.endswith("/search"):
            assert request.url.path == "/r/snowflake/search"
            return httpx.Response(200, json={"data": {"children": [{"kind": "t3", "data": {
                "id": "abc", "title": "Warehouse costs", "selftext": "Our credits exploded",
                "permalink": "/r/snowflake/comments/abc/x/", "created_utc": 1735689600, "score": 5,
                "num_comments": 2, "subreddit": "snowflake", "author": "u1"}}]}})
        if request.url.path == "/comments/abc":
            return httpx.Response(200, json=[{}, {"data": {"children": [
                {"kind": "t1", "data": {"body": "Same here, no query-level attribution", "permalink": "/r/snowflake/comments/abc/x/c1/", "created_utc": 1735689700, "score": 3, "author": "u2"}},
                {"kind": "t1", "data": {"body": "[deleted]", "permalink": "/c2", "created_utc": 1735689700}},
            ]}}])
        raise AssertionError(request.url)

    src = Reddit(settings, http=mock_http(handler))
    src.request_delay = 0
    items = src.search("snowflake cost", None, 10, plan)
    assert [i.text for i in items] == ["Warehouse costs\n\nOur credits exploded", "Same here, no query-level attribution"]
    assert items[1].url == "https://www.reddit.com/r/snowflake/comments/abc/x/c1/"
    assert items[0].created_at == "2025-01-01"


def test_stackexchange_on_by_default(settings, plan):
    assert StackExchange.default_enabled is True

    def handler(request):
        assert request.url.params["site"] == "stackoverflow"
        return httpx.Response(200, json={"items": [{"link": "https://stackoverflow.com/q/1", "title": "Slow &amp; costly", "body": "<p>Why?</p>", "creation_date": 1735689600, "score": 2, "owner": {"display_name": "x"}}]})

    items = StackExchange(settings, http=mock_http(handler)).search("q", None, 5, plan)
    assert items[0].title == "Slow & costly" and items[0].text.endswith("Why?")


def test_github_scopes_query_and_strips_company(settings, plan):
    seen = {}

    def handler(request):
        seen["q"] = request.url.params["q"]
        return httpx.Response(200, json={"items": [{"html_url": "https://github.com/snowflakedb/x/issues/1", "title": "Bug", "body": "details", "created_at": "2025-03-01T00:00:00Z", "user": {"login": "z"}}]})

    items = GitHubIssues(settings, http=mock_http(handler)).search("snowflake query cost", date(2024, 1, 1), 5, plan)
    assert seen["q"] == "query cost is:issue org:snowflakedb created:>=2024-01-01"
    assert items[0].url.endswith("/issues/1")


def test_github_skips_without_repos(settings, plan):
    plan.github_orgs = []
    ready, why = GitHubIssues(settings).status(plan)
    assert not ready and "--github-org" in why


def test_discourse(settings, plan):
    plan.discourse_forums = ["https://forum.example.com/"]

    def handler(request):
        assert request.url.path == "/search.json"
        return httpx.Response(200, json={"posts": [{"topic_id": 7, "post_number": 3, "blurb": "costs went up", "username": "q", "created_at": "2025-05-05T00:00:00Z"}], "topics": [{"id": 7, "slug": "costs", "title": "Costs"}]})

    items = Discourse(settings, http=mock_http(handler)).search("cost", None, 5, plan)
    assert items[0].url == "https://forum.example.com/t/costs/7/3"


def test_imports_csv_md_json(tmp_path, settings, plan):
    (tmp_path / "g2_snowflake.csv").write_text("title,likes,dislikes,date,url\nGreat,Fast,Expensive,2025-02-01,https://g2.example/r/1\n", encoding="utf-8")
    (tmp_path / "gartner-notes.md").write_text("url: https://gartner.example/r/9\ndate: 2025-06-01\nCost visibility is poor.\n---\nSecond review text\n", encoding="utf-8")
    (tmp_path / "peerspot.jsonl").write_text('{"review": "Docs are hard to follow", "date": "2020-01-01"}\n', encoding="utf-8")

    items, rep = Imports(settings, folder=tmp_path).collect(plan, date(2024, 1, 1), 10)
    assert rep.status == "ok"
    by_source = {}
    for i in items:
        by_source.setdefault(i.source, []).append(i)
    assert set(by_source) == {"g2", "gartner"}  # peerspot row is older than --since
    assert "Dislikes: Expensive" in by_source["g2"][0].text
    assert by_source["gartner"][0].url == "https://gartner.example/r/9"
    assert len(by_source["gartner"]) == 2


def test_imports_skipped_when_empty(tmp_path, settings, plan):
    items, rep = Imports(settings, folder=tmp_path / "missing").collect(plan, None, 10)
    assert rep.status == "skipped" and items == []


def test_web_keeps_only_urls_from_search_results():
    text = '[{"url": "https://a.example/post", "title": "A", "date": "2025-01-01", "who": "DE", "feedback": "bill too high"},' \
           ' {"url": "https://invented.example", "title": "B", "feedback": "made up"}]'
    items = parse_web_items("Here you go:\n" + text, {"https://a.example/post/"}, "web")
    assert [i.url for i in items] == ["https://a.example/post"]


def test_web_collect_uses_search_tool(settings, plan):
    result_block = SimpleNamespace(type="web_search_tool_result", content=[SimpleNamespace(url="https://blog.example/x")])
    answer = '[{"url": "https://blog.example/x", "title": "X", "date": "2025-04-01", "who": "", "feedback": "Costs are opaque"}]'
    client = fake_client(text_response(answer, [result_block]), text_response("[]"))
    items, rep = WebSearch(settings, llm_client=client, max_searches=2).collect(plan, None, 10)
    assert rep.status == "ok" and len(items) == 1 and items[0].theme_hint == "Query cost"
    tool = client.messages.calls[0]["tools"][0]
    assert tool["type"] == "web_search_20250305" and tool["max_uses"] == 2


def test_reviewsites_restricts_domains_and_labels_sites(settings, plan):
    from feedback_scout.sources.reviewsites import ReviewSites, site_label

    result = SimpleNamespace(type="web_search_tool_result", content=[
        SimpleNamespace(url="https://www.g2.com/products/snowflake/reviews"),
        SimpleNamespace(url="https://www.gartner.com/reviews/vendor/snowflake"),
    ])
    overall = ('[{"url": "https://www.g2.com/products/snowflake/reviews", "title": "G2", "date": "", "who": "G2",'
               ' "feedback": "G2 dislike theme: expensive (53 reviews)"},'
               ' {"url": "https://www.gartner.com/reviews/vendor/snowflake", "title": "Gartner", "date": "", "who": "Gartner",'
               ' "feedback": "4.6 from 547 reviews"},'
               ' {"url": "https://made-up.example/x", "title": "x", "feedback": "invented"}]')
    client = fake_client(text_response(overall, [result]), text_response("[]"), text_response("[]"))
    items, rep = ReviewSites(settings, llm_client=client, max_searches=3).collect(plan, None, 10)

    assert rep.status == "ok" and rep.queries_run == 3  # overall + one per theme
    assert sorted(i.source for i in items) == ["g2", "gartner"]
    tool = client.messages.calls[0]["tools"][0]
    assert "g2.com" in tool["allowed_domains"] and tool["max_uses"] == 3
    assert site_label("https://uk.capterra.com/p/1") == "capterra"


def test_github_waits_and_retries_on_rate_limit(settings, plan):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"}, json={})
        return httpx.Response(200, json={"items": [{"html_url": "https://github.com/snowflakedb/x/issues/2", "title": "t", "body": "b", "created_at": "2025-03-01T00:00:00Z", "user": {"login": "z"}}]})

    src = GitHubIssues(settings, http=mock_http(handler))
    waits = []
    src._sleep = waits.append
    items = src.search("snowflake cost", None, 5, plan)
    assert calls["n"] == 2 and len(items) == 1 and waits == [1.0]


def test_enterprise_source_three_calls_and_labels(settings, plan):
    from feedback_scout.sources.enterprise import EnterpriseVoices

    blog = SimpleNamespace(type="web_search_tool_result", content=[SimpleNamespace(url="https://tech.bigco.example/snowflake-costs")])
    rev = SimpleNamespace(type="web_search_tool_result", content=[SimpleNamespace(url="https://www.gartner.com/reviews/x")])
    client = fake_client(
        text_response('[{"url": "https://tech.bigco.example/snowflake-costs", "title": "How we cut costs", "date": "2025-06-01",'
                      ' "who": "BigCo (Fortune 500)", "feedback": "Bill grew 3x before attribution."}]', [blog]),
        text_response("[]"),
        text_response('[{"url": "https://www.gartner.com/reviews/x", "title": "r", "date": "2025-07-01",'
                      ' "who": "Gartner: Data Engineer, Banking, 10B+ USD", "feedback": "Costs hard to predict."}]', [rev]),
    )
    items, rep = EnterpriseVoices(settings, llm_client=client, max_searches=5).collect(plan, None, 10)
    assert rep.queries_run == 3 and rep.status == "ok"
    assert sorted(i.source for i in items) == ["enterprise", "gartner"]
    assert client.messages.calls[0]["tools"][0]["max_uses"] == 4
    assert "allowed_domains" in client.messages.calls[2]["tools"][0]
    assert "allowed_domains" not in client.messages.calls[0]["tools"][0]
    assert EnterpriseVoices.default_enabled is False


def test_enterprise_source_drops_vendor_hosted_pages(settings, plan):
    from feedback_scout.sources.enterprise import EnterpriseVoices, vendor_hosted

    assert vendor_hosted("https://reg.snowflake.com/flow/summit25", "Snowflake")
    assert vendor_hosted("https://www.snowflake.com/en/customers/x", "Snowflake")
    assert not vendor_hosted("https://newrelic.com/blog/snowflake-to-iceberg", "Snowflake")
    assert not vendor_hosted("https://snowflake-tips.example.com/x", "Snowflake")

    found = SimpleNamespace(type="web_search_tool_result", content=[
        SimpleNamespace(url="https://reg.snowflake.com/summit"), SimpleNamespace(url="https://eng.bigco.example/post")])
    client = fake_client(
        text_response('[{"url": "https://reg.snowflake.com/summit", "title": "Session", "who": "Citi", "feedback": "x"},'
                      ' {"url": "https://eng.bigco.example/post", "title": "Post", "who": "BigCo (Fortune 500)", "feedback": "y"}]', [found]),
        text_response("[]"),
        text_response("[]"),
    )
    items, rep = EnterpriseVoices(settings, llm_client=client, max_searches=5).collect(plan, None, 10)
    assert [i.url for i in items] == ["https://eng.bigco.example/post"]
    assert "blogs and talks 1" in rep.note and "dropped 1" in rep.note


def test_label_rules_reject_vague_and_estimated_size():
    from feedback_scout.llm import LABEL_SYSTEM

    assert "a large enterprise" in LABEL_SYSTEM and "own estimate" in LABEL_SYSTEM


def test_by_size_mode_searches_per_theme(settings, plan):
    from feedback_scout.sources.enterprise import EnterpriseVoices
    from feedback_scout.sources.reviewsites import ReviewSites

    n_themes = len(plan.themes)
    client = fake_client(*[text_response("[]") for _ in range(3 * n_themes + 1)])
    src = EnterpriseVoices(settings, llm_client=client, max_searches=5)
    src.by_size = True
    _, rep = src.collect(plan, None, 10)
    assert rep.queries_run == 3 * n_themes + 1
    prompts = [c["messages"][0]["content"] for c in client.messages.calls]
    assert sum("in which startups and" in p for p in prompts) == n_themes
    assert "smaller companies 0" in rep.note

    client = fake_client(*[text_response("[]") for _ in range(1 + 3 * n_themes)])
    rs = ReviewSites(settings, llm_client=client, max_searches=5)
    rs.by_size = True
    _, rep = rs.collect(plan, None, 10)
    assert rep.queries_run == 1 + 3 * n_themes
    prompts = [c["messages"][0]["content"] for c in client.messages.calls]
    assert sum("MID-SIZE and SMALL" in p for p in prompts) == n_themes


def _reddit_files(folder):
    import json as _json
    import zstandard

    folder.mkdir(parents=True, exist_ok=True)
    ts = lambda d: int(__import__("datetime").datetime(*d).timestamp())  # noqa: E731
    posts = [
        {"id": "p1", "subreddit": "dataengineering", "title": "Snowflake bill doubled after we added dbt jobs",
         "selftext": "Our warehouse costs went up and we can't attribute credits per team.", "author": "alice_secret",
         "author_flair_text": "Data Engineer, 40-person startup", "created_utc": ts((2025, 3, 1)), "score": 120,
         "permalink": "/r/dataengineering/comments/p1/snowflake_bill/"},
        {"id": "p2", "subreddit": "dataengineering", "title": "Favourite keyboard?", "selftext": "Off topic",
         "author": "bob", "created_utc": ts((2025, 3, 2)), "score": 5},
        {"id": "p3", "subreddit": "snowflake", "title": "Warehouse sizing question", "selftext": "[removed]",
         "author": "carol", "created_utc": ts((2025, 4, 1)), "score": 2, "removed_by_category": "moderator"},
        {"id": "p4", "subreddit": "snowflake", "title": "Resource monitors keep suspending our ETL",
         "selftext": "How do people set credit quotas?", "author": "dan", "created_utc": ts((2025, 5, 1)), "score": 8},
        {"id": "p5", "subreddit": "snowflake", "title": "Announcing new warehouse features", "selftext": "From the team",
         "author": "staffer", "author_flair_text": "❄️", "created_utc": ts((2025, 6, 1)), "score": 40},
        {"id": "p6", "subreddit": "dataengineering", "title": "Snowflake tips", "selftext": "I work at Snowflake and here is how",
         "author": "staffer2", "created_utc": ts((2025, 6, 2)), "score": 40},
        {"id": "p0", "subreddit": "dataengineering", "title": "Snowflake in 2023", "selftext": "old",
         "author": "erin", "created_utc": ts((2023, 1, 1)), "score": 50},
    ]
    comments = [
        {"id": "c1", "subreddit": "dataengineering", "link_id": "t3_p1", "author": "frank",
         "body": "We pay about $40k a month and cost attribution by tag is still painful for our finance team.",
         "created_utc": ts((2025, 3, 2)), "score": 30},
        {"id": "c2", "subreddit": "dataengineering", "link_id": "t3_p2", "author": "gina",
         "body": "I like mechanical keyboards with brown switches, they are quiet enough for an office setting.",
         "created_utc": ts((2025, 3, 3)), "score": 3},
        {"id": "c3", "subreddit": "dataengineering", "link_id": "t3_p1", "author": "hal", "body": "[deleted]",
         "created_utc": ts((2025, 3, 3)), "score": 1},
        {"id": "c4", "subreddit": "dataengineering", "link_id": "t3_p1", "author": "ivy",
         "body": "Restored text the author deleted later: Snowflake credits are confusing for our whole team.",
         "created_utc": ts((2025, 3, 4)), "score": 9, "_meta": {"was_deleted_later": True}},
    ]
    (folder / "dataengineering_posts.jsonl").write_text("\n".join(_json.dumps(p) for p in posts), encoding="utf-8")
    raw = "\n".join(_json.dumps(c) for c in comments).encode()
    (folder / "dataengineering_comments.zst").write_bytes(zstandard.ZstdCompressor().compress(raw))
    return folder


def test_imports_reads_reddit_dumps(tmp_path, settings, plan):
    from datetime import date

    from feedback_scout.sources.imports import Imports

    folder = _reddit_files(tmp_path / "imports")
    items, rep = Imports(settings, folder=folder).collect(plan, date(2025, 1, 1), 25)
    by_url = {i.url: i for i in items}
    assert set(by_url) == {
        "https://www.reddit.com/r/dataengineering/comments/p1/snowflake_bill/",
        "https://www.reddit.com/comments/p4/",           # r/snowflake post, no company mention needed
        "https://www.reddit.com/comments/p1/_/c1/",      # comment on a kept post
        "https://www.reddit.com/comments/p1/_/c4/",      # restored after deletion: kept, and marked
    }
    assert by_url["https://www.reddit.com/comments/p1/_/c4/"].extra["deleted_by_author_or_mod"] is True
    assert all(i.source == "reddit" for i in items)
    c1 = by_url["https://www.reddit.com/comments/p1/_/c1/"]
    assert c1.title == "Comment on: Snowflake bill doubled after we added dbt jobs"
    p1 = by_url["https://www.reddit.com/r/dataengineering/comments/p1/snowflake_bill/"]
    assert p1.author == "Reddit r/dataengineering; user flair: Data Engineer, 40-person startup"
    assert "alice_secret" not in str([i.to_dict() for i in items])  # usernames never stored
    assert "Reddit dumps:" in rep.note and "kept the top 4" in rep.note and "2 from Snowflake staff skipped" in rep.note
    assert p1.created_at == "2025-03-01" and p1.score == 120


def test_reddit_dump_cap_keeps_best_matches(tmp_path, plan):
    from feedback_scout.sources.redditdump import RedditDumpReader

    folder = _reddit_files(tmp_path / "imports")
    reader = RedditDumpReader(plan, None, max_items=1)
    items = reader.read(sorted(folder.iterdir()))
    assert len(items) == 1 and reader.stats["matched"] == 5  # includes the 2023 post when no --since
    assert reader.stats["staff"] == 2


def test_reddit_dump_shares_cap_across_subreddits(tmp_path, plan):
    import json as _json

    from feedback_scout.sources.redditdump import RedditDumpReader

    rows = [{"id": f"s{i}", "subreddit": "snowflake", "title": f"Snowflake cost question {i}", "selftext": "credits cost",
             "created_utc": 1740000000 + i, "score": 100} for i in range(10)]
    rows += [{"id": f"d{i}", "subreddit": "dataengineering", "title": f"Snowflake vs others {i}", "selftext": "x",
              "created_utc": 1740000000 + i, "score": 1} for i in range(3)]
    (tmp_path / "x.jsonl").write_text("\n".join(_json.dumps(r) for r in rows), encoding="utf-8")
    items = RedditDumpReader(plan, None, max_items=6).read([tmp_path / "x.jsonl"])
    subs = [i.extra["subreddit"] for i in items]
    assert subs.count("dataengineering") == 3 and subs.count("snowflake") == 3
