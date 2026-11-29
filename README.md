# feedback-scout

A local, prompt-scoped agent that gathers public customer feedback about any
company or product, sorts it by theme, and writes a cited evidence report.

You describe what you want to learn ("what do data engineers say about
Snowflake query cost and data quality?"), optionally list options to compare,
and feedback-scout:

1. **Plans** search queries in the language customers actually use (Claude).
2. **Collects** feedback from every source you've configured (see below).
3. **Labels** each item: relevant or not, which theme, the pain in one line,
   severity, and whether it's about the company itself or the category (Claude).
4. **Writes** a Markdown report where every claim cites its source, plus a CSV
   of the evidence for your own analysis.

Everything runs on your machine with your own API keys. Nothing is sent
anywhere except the APIs listed below.

## Sources

| Source | Access | Key needed | Notes |
| --- | --- | --- | --- |
| Hacker News | [Official Algolia search API](https://hn.algolia.com/api) | No | Developer-heavy audience. |
| Reddit | [Official Data API](https://www.reddit.com/dev/api) | Yes: your own Reddit app | Free tier is for personal, non-commercial use; Reddit reviews API access requests; the terms forbid using the data to train AI models. feedback-scout only reads and summarises. |
| Stack Overflow | [Official Stack Exchange API](https://api.stackexchange.com/docs) | Optional | **On by default; see the warning below.** |
| GitHub issues | [Official REST API](https://docs.github.com/en/rest/search/search) | Optional token | Searches the company's public repos/orgs only. |
| Discourse forums | Public `search.json` on any Discourse forum | No | Many vendor communities run Discourse. Pass the forum URL with `--discourse`. |
| General web | [Claude API web search tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool) | Your Anthropic key | Blogs, write-ups, public pages. Billed by Anthropic per search. Only URLs actually returned by a search are kept. |
| G2, Capterra, Gartner Peer Insights, TrustRadius, PeerSpot (summaries) | **Review sites source** (`reviewsites`): Claude API web search restricted to these domains | Your Anthropic key | Pulls each site's public ratings, review counts and like/dislike themes. Summary level only; nothing is scraped, since these sites have no reader API and their terms restrict automated collection. On by default. |

Run `feedback-scout sources` to see which are configured.

> **⚠️ Stack Overflow warning.** Stack Exchange's [API Terms of Use](https://stackoverflow.com/legal/api-terms-of-use)
> require express prior written consent for automated collection used in
> generative-AI work. feedback-scout sends the posts it collects to Claude to
> summarise, so this likely applies to you. The source is on by default for
> convenience: read the terms, and if your use isn't permitted, leave it out by
> listing your sources explicitly, e.g.
> `--sources hackernews,reddit,github,discourse,web,reviewsites`.
> The tool prints this warning on every run that includes Stack Overflow.

## Install

Requires Python 3.10+.

```bash
git clone https://github.com/abhilashaagarwala/feedback-agent.git
cd feedback-agent
python -m venv .venv && source .venv/bin/activate
pip install -e .
cp .env.example .env    # then add your keys
feedback-scout sources
```

### Keys

Only `ANTHROPIC_API_KEY` is required. Everything else turns on more sources.

| Variable | Where to get it |
| --- | --- |
| `ANTHROPIC_API_KEY` | [console.anthropic.com](https://console.anthropic.com/settings/keys) |
| `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, `REDDIT_USER_AGENT` | Create a "script" app at [reddit.com/prefs/apps](https://www.reddit.com/prefs/apps). Follow Reddit's Developer Terms and Data API Terms. |
| `GITHUB_TOKEN` | A fine-grained token with no extra permissions (public repos only) raises the search limit. |
| `STACKEXCHANGE_KEY` | [stackapps.com](https://stackapps.com/apps/oauth/register). Read the terms first (see above). |
| `FEEDBACK_SCOUT_MODEL` | Optional model ID; default `claude-sonnet-5-5`. |

## Use

### Explore an open question

```bash
feedback-scout run \
  --company "Snowflake" \
  --scope "What frustrates data engineers about Snowflake costs and performance?" \
  --audience "data engineers and analytics engineers"
```

### Compare options (e.g. ideas for a prototype)

```bash
feedback-scout run \
  --company "Snowflake" \
  --scope "Customer pain behind three AI agent ideas for Snowflake users" \
  --option "Data quality monitoring and issue resolution" \
  --option "Understanding, optimizing and documenting SQL queries" \
  --option "Getting decisions and action items out of recorded meetings" \
  --context-file brief.pdf \
  --subreddit snowflake --subreddit dataengineering \
  --github-org snowflakedb \
  --rank
```

`--rank` adds a comparison table and a ranking. Without it, the report just
presents the evidence per theme.

### Review the plan before spending on collection

```bash
feedback-scout plan --company "Snowflake" --scope "..." --out plan.json
# edit plan.json: queries, subreddits, repos
feedback-scout run --company "Snowflake" --scope "..." --plan-file plan.json
```

### Useful flags

| Flag | Default | What it does |
| --- | --- | --- |
| `--sources` | all except `imports` (and `enterprise`, which `--min-scale` and `--split-scale` add) | Comma-separated list: `hackernews,reddit,stackoverflow,github,discourse,web,reviewsites,enterprise,imports` |
| `--since` | 3 years ago | Only feedback on or after this date |
| `--per-query` | 25 | Results per query per source |
| `--max-items` | 400 | Cap on items sent to Claude for labelling (cost control) |
| `--web-searches` | 5 | Web searches per theme |
| `--context-file` | none | PDF or text with background, used for planning |
| `--min-scale` | `any` | `mid` or `enterprise`: also write `report-<scale>.md` from larger customers only (see below) |
| `--split-scale` | off | Also write `report-by-size.md` comparing enterprise and smaller customers, with extra searches for feedback that states company size (see below) |

### Focus on large customers

Every item is labelled with a **customer scale**, based only on what the
reviewer or poster states (never guessed):

| Scale | Counts as |
| --- | --- |
| `enterprise` | $1B+ company revenue (e.g. Gartner "10B+ USD"), 10,000+ employees, a named Fortune 500 / Global 2000 company, or stated spend of about $500k+ a year (e.g. "$50k a month") |
| `mid` | $50M–$1B revenue, 1,000–10,000 employees (this includes G2's "Enterprise (>1000 emp.)" segment), or stated spend of $50k–$500k a year |
| `small` | Under 1,000 employees or small stated spend |
| `unknown` | Nothing stated: most forum posts and GitHub issues |

Add `--min-scale enterprise` (or `mid`) to also get `report-enterprise.md` and
`evidence-enterprise.csv` built from those customers only. The full report is
still written.

Because forum posts and GitHub issues almost never state company size,
`--min-scale` also switches on the **large-company source** (`enterprise`). It
runs three targeted Claude web searches for first-hand accounts from large,
named organisations: engineering blogs and conference talks, news and public
filings, and review-site reviews from $1B+ revenue or 10,000+ employee
reviewers. It skips the vendor's own customer stories and partner marketing.
That adds up to 12 web searches per run (about 12 cents at $10 per 1,000).
Expect a modest set of items, mostly from Gartner, PeerSpot and named
companies' blogs. Every `evidence.csv` has `customer_scale` and
`scale_evidence` columns so you can filter it yourself.

### Compare enterprise and smaller customers

Add `--split-scale` to also get `report-by-size.md` and `evidence-by-size.csv`.
The report opens with a table of relevant items per theme for three groups,
with average severity, computed from the labels rather than written by Claude:

- **Enterprise**: as defined above.
- **Mid-size and small**: `mid` or `small`.
- **Size not stated**: everything else, shown separately rather than counted as
  "non-enterprise", because it is mostly developers on GitHub and Hacker News
  whose company size is unknown.

Each theme then has separate sections for enterprise customers, mid-size and
small customers and size not stated, plus where the groups differ. Items with a
stated size are always kept ahead of the size-not-stated ones, so they aren't
crowded out.

Because so little public feedback states company size, `--split-scale` also
runs extra searches:

- **Review sites:** per theme, one search for reviews from large organisations
  and one for mid-size and small ones (Gartner revenue bands, G2 segments,
  PeerSpot/TrustRadius/Capterra employee counts).
- **Large-company source:** per theme, engineering blogs and talks, news and
  filings, and write-ups from startups and mid-size companies that state their
  headcount, revenue or bill.

With six themes that is about 40 extra search calls of up to 4–5 searches
each, roughly 200 web searches (about $2 at $10 per 1,000) plus the tokens to
read the results and label more items. For a well-covered run use a higher
`--max-items`, for example:

```bash
feedback-scout run --company "Snowflake" --scope "customer pain points" \
  --since 2025-01-01 --split-scale --rank --max-items 1000
```

To split an existing run's report without collecting again:

```bash
feedback-scout report runs/<run-folder> --split-scale
```

For a run made before scale labels existed, relabel the saved items (no new
collection, only labelling cost):

```bash
feedback-scout report runs/<run-folder> --min-scale enterprise --relabel
```

Rewrite a report from a saved run (e.g. with `--rank`) without collecting again:

```bash
feedback-scout report runs/20261126-101500-snowflake --rank
```

## Output

Each run writes a folder under `runs/`:

| File | Contents |
| --- | --- |
| `report.md` | The cited report, with a coverage table showing what each source returned |
| `report-by-size.md`, `report-<scale>.md` | Written with `--split-scale` or `--min-scale` |
| `evidence.csv` | Every relevant item: theme, source, date, severity, one-line pain, URL |
| `plan.json` | The themes and queries used (reusable with `--plan-file`) |
| `items.jsonl`, `labels.jsonl`, `coverage.json` | Raw collected items and labels |

## Cost

Cost is driven by labelling (about one Claude call per 20 items) and web
searches. The defaults cap labelling at 400 items. Use `feedback-scout plan`
and a smaller `--max-items` or `--per-query` for a cheap first pass.

### If a run stops part-way

If the Claude API stops a run (for example, your credit balance runs out),
everything collected so far stays in the run folder and labelling progress is
saved after every batch of 20. The tool prints the exact command to finish,
for example:

```bash
feedback-scout report runs/20261128-150334-snowflake --relabel --min-scale enterprise
```

Items that were already labelled are not sent again, and nothing is
collected again.

### If some items weren't labelled

Claude occasionally returns labels for only part of a batch. feedback-scout now
resends just the missing items, up to 3 tries, and tells you if any are still
unlabelled. To retry those later, or to fix a run made before this existed,
without relabelling everything:

```bash
feedback-scout report runs/<run-folder> --relabel-missing --split-scale
```

## Advanced: your own files (`imports`)

Off by default. Use it when you have feedback in files that no API reaches,
for example a review export from a vendor portal you have access to, customer
interview notes, survey answers or support tickets. Turn it on by naming it:

```bash
feedback-scout run --company "Snowflake" --scope "..." \
  --sources hackernews,web,reviewsites,imports --imports-dir imports/snowflake
```

Keep one folder per company: every file in `--imports-dir` is read. The part
of a file name before the first `_` or `-` becomes the source label
(`interviews_snowflake.md` shows up as `interviews`).

**CSV / JSON / JSONL**: one item per row/object. Recognised columns:
`text` (or `review`, `body`, `content`, `comment`), `likes`, `dislikes`,
`pros`, `cons`, `title`, `url`, `date`, `author`, `rating`.

**Markdown / text**: items separated by a line containing only `---`.
Optional header lines at the top of each item:

```text
url: https://example.com/where-this-came-from
date: 2026-06-01
title: Short summary
Who said it (role, company size), then what they said...
---
next item...
```

See `examples/imports/` for samples.

**Reddit-format dumps**: `.jsonl` or `.json` files, or compressed `.zst` /
`.gz`, containing Reddit post and comment objects (with `subreddit`,
`created_utc`, and `title`/`selftext` or `body`), such as files you downloaded
yourself. They're detected automatically. Drop them in your imports folder, any
file names:

```bash
feedback-scout run --company "Snowflake" --scope "customer pain points" \
  --sources hackernews,stackoverflow,github,web,reviewsites,imports \
  --imports-dir imports/snowflake --since 2025-01-01 --split-scale --max-items 1000
```

Subreddit dumps are mostly unrelated, so before labelling feedback-scout keeps
only posts and comments that mention the company, are in a subreddit named
after it (e.g. r/snowflake), or are comments on such a post. It skips posts by
the company's own staff: a flair naming the company, an emoji-only flair in the
company's subreddit (r/snowflake marks employees with ❄️), or "I work for
<company>". It ranks the rest by how many theme keywords they match and by
score, and keeps the top 800, shared evenly across subreddits. The coverage
table shows how many were read, matched, skipped as staff and kept. Items show up with
source `reddit`. Usernames aren't stored; the `who` field is the subreddit and
the user's flair, which sometimes states role or company size. Items an archive
restored after deletion are kept and marked `deleted_by_author_or_mod` in
`items.jsonl`.

`imports/` is in `.gitignore`, so these files stay on your computer. You're
responsible for having the right to use any data you import.

## Responsible use

- Use official APIs and follow each platform's terms. Don't add scrapers for
  sites that prohibit them.
- Reports paraphrase; keep quotes short and link to the original.
- Public posts show the direction of feedback, not how common it is.
- Don't use collected data to train models; Reddit and Stack Exchange terms
  restrict that.

## Development

```bash
pip install -e ".[dev]"
pytest
```

Add a source by subclassing `feedback_scout.sources.base.Source`, implementing
`search()` (or `collect()` for non-query sources), and registering it in
`feedback_scout/sources/__init__.py`.

## License

MIT
