# jobbot — documentation

Full documentation for the internship discovery bot. The repository
[README](README.md) is generated and shows the current openings.

A production-ready Discord bot that regularly reads curated job feeds and company
job boards (Greenhouse, Lever, Ashby), plus an optional **search API** for other
applicant tracking systems, extracts and de-duplicates postings, filters them
down to genuine software-engineering internships, and posts them to Discord as
rich embeds with action buttons.

Built for reliability first: deterministic filtering/scoring/dedup with full unit
tests, SSRF-guarded page fetching, quota-aware provider fallback, advisory-lock
scan mutual-exclusion, migrations, structured logging, health checks, and
graceful shutdown. Advanced features (LLM classification, digests) sit behind
feature flags.

---

## Architecture

```
                         ┌────────────────────────────┐
                         │        SchedulerRunner       │  APScheduler
                         │  (per-guild interval + lock) │
                         └──────────────┬───────────────┘
                                        │ trigger_scan()
                                        ▼
┌──────────────────────────────────────────────────────────────────────┐
│                              ScanService                               │
│  1. pg advisory lock (only one scan at a time)                         │
│  2a. ListingSources → curated feeds (SimplifyJobs), no quota, no fetch │
│  2b. JobBoardsSource → Greenhouse/Lever/Ashby boards of known companies │
│  2c. QueryGenerator → rotated `site:` queries (only with a provider)   │
│      → SearchManager → provider (Serper/Bing/Brave/PSE) w/ fallback    │
│      → JobExtractor → canonicalize, SSRF-guard, fetch, JSON-LD parse   │
│  ── all paths converge on the shared _ingest tail ──                  │
│  3. DedupDetector → employer job id / normalized link                 │
│  4. RelevanceScorer → weighted deterministic signals (+ optional LLM)  │
│  5. persist jobs/sources/versions                                      │
│  6. ExpirationChecker → HTTP + phrases + validThrough before posting   │
│  7. poster callback → marks only jobs actually delivered               │
└──────────────────────────────────────────────────────────────────────┘
                                        │ poster(guild_id, job_ids)
                                        ▼
                         ┌────────────────────────────┐
                         │           JobBot            │  discord.py
                         │  embeds + persistent buttons │
                         └────────────────────────────┘
```

### Key design decisions

- **Protocol-based extension points.** `SearchProvider` (Protocol) and
  `PlatformAdapter` make new providers/ATSes drop-in. The `PlatformRegistry` maps
  hostnames → adapters; unknown hosts fall through to a generic JSON-LD adapter
  or a configured company domain.
- **Deterministic core, LLM optional.** Query generation, URL canonicalization,
  dedup, and relevance scoring are pure functions with no I/O — fully unit
  tested. The LLM step (`ENABLE_LLM_CLASSIFICATION`) only *refines* an
  already-passing result and is off by default.
- **Bounded query generation.** No blind Cartesian product: we build a small set
  of templates per (platform, title-group) and decorate a subset with term or
  location clauses. Each scan `select_batch(...)` reserves the top-priority
  queries and rotates a window through the rest, so coverage spreads over time
  while high-value queries always run. Historic relevant-hit rate feeds back as a
  priority bonus.
- **Idempotent identity.** A job's `dedup_key` is derived from
  platform+requisition-id → canonical URL → normalized company+title. Re-discovery
  updates `last_seen_at` and only snapshots a `job_version` on a material content
  change. Discord posting is gated on `posted_to_discord`.
- **Safety by default.** SSRF allowlist + private-IP resolution check before every
  outbound fetch (and again after redirects), HTML→text sanitization,
  Pydantic-validated env that fails fast, request timeouts, tenacity retries with
  exponential backoff.

---

## Project structure

```
Job Bot/
├── pyproject.toml
├── Dockerfile
├── docker-compose.yml
├── alembic.ini
├── .env.example
├── README.md                       # landing page; listings table is generated
├── DOCS.md                         # this file
├── DEPLOY.md
├── docker/entrypoint.sh
├── migrations/                     # Alembic
│   ├── env.py
│   └── versions/0001_initial.py
├── src/jobbot/
│   ├── sources/                    # SimplifyJobs feeds + company job boards
│   ├── config.py                   # Pydantic settings + validation
│   ├── logging.py                  # structlog setup
│   ├── health.py                   # /health, /ready HTTP endpoint
│   ├── main.py                     # entrypoint + graceful shutdown
│   ├── db/                         # models, session, repositories
│   ├── search/                     # provider protocol + serper/bing/brave/pse/mock + manager
│   ├── queries/                    # vocabulary (terms.py) + generator.py
│   ├── platforms/                  # base adapter, registry, per-ATS adapters
│   ├── parsing/                    # url, ssrf, sanitize, jsonld, fetcher, extractor
│   ├── scoring/                    # keywords, relevance, llm (optional)
│   ├── dedup/                      # detector
│   ├── listing/                    # published listing: roles, terms, Canada, ATS checks
│   ├── expiration/                 # checker
│   ├── scheduler/                  # APScheduler runner
│   ├── services/                   # scan_service, settings_service, job_service
│   └── bot/                        # client, embeds, views, permissions, cogs/
└── tests/                          # unit and pipeline tests + HTML fixtures for each ATS
```

---

## Quick start — no Docker (SQLite)

The bot runs with **zero external services**: it defaults to a local SQLite file,
so all you need is Python 3.12+.

```bash
cp .env.example .env
# Edit .env: set DISCORD_TOKEN. Leave DATABASE_URL as the SQLite default.
# No search API key is needed; see "Search providers" to add one.

make install     # creates .venv and installs the package
make migrate     # creates jobbot.db and its tables
make run         # starts the bot
```

Or without `make`:

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head        # reads DATABASE_URL from .env / environment
jobbot                      # or: python -m jobbot.main
```

The health endpoint is at `http://localhost:8080/health`.

> **SQLite vs Postgres.** SQLite is perfect for a single instance. The only
> Postgres-specific feature is the cross-process scan advisory lock; on SQLite
> the scheduler's in-process lock serializes scans instead (correct for one
> instance). For multiple instances or heavier load, switch `DATABASE_URL` to
> Postgres — no code changes needed.

## Quick start — Docker Compose (Postgres)

Prefer containers / Postgres? Compose is still fully supported:

```bash
cp .env.example .env         # set DISCORD_TOKEN (+ provider key)
docker compose up --build
```

Compose starts Postgres, runs `alembic upgrade head`, then launches the bot.
(The compose file overrides `DATABASE_URL` to point at the Postgres service.)

### Discord setup

1. Create an application at <https://discord.com/developers/applications>.
2. Add a **Bot**, copy its token into `DISCORD_TOKEN`.
3. Under **OAuth2 → URL Generator**, select scopes `bot` + `applications.commands`
   and permissions *Send Messages*, *Embed Links*, *Use Slash Commands*. Invite
   the bot to your server.
4. Put your server id in `DISCORD_GUILD_IDS` for instant slash-command sync during
   development (global sync can take up to an hour).
5. In your server: `/jobs set-channel #internships`, then `/jobs scan` to test.

---

## Dry run

See exactly what the bot *would* post before letting it near a channel. Writes
nothing to the database, never connects to Discord, and spends no search-API
quota by default:

```bash
python scripts/dry_run.py
```

It fetches the live listings feed, scores every candidate with the real scorer,
then prints the jobs that would be delivered (sorted by score) and a tally of
why the rest were rejected.

```bash
python scripts/dry_run.py --lookback-days 3 --min-score 0.65
python scripts/dry_run.py --locations "Toronto,Waterloo,Remote" --terms "Summer 2027"
python scripts/dry_run.py --queries 2      # also run 2 real search queries (spends quota)
```

Use it to tune `--min-score`, `--locations`, and `--terms` before applying the
same values in Discord via `/jobs set-min-score`, `/jobs set-locations`, and
`/jobs set-terms`. Inside Docker:

```bash
docker compose -f docker-compose.prod.yml run --rm --no-deps --entrypoint python bot scripts/dry_run.py
```

## Tests

Run the suite (no database or network required — the pipeline pieces are pure):

```bash
make test        # or: pytest -q
```

## Code quality

Lint and format with ruff, and enable the git pre-commit hooks so issues are
caught before they reach CI:

```bash
make hooks       # one-time: installs the pre-commit git hook (needs make install first)
make lint        # ruff check
make fmt         # ruff format
```

`pre-commit install` wires up `.pre-commit-config.yaml` (ruff lint + format plus
whitespace/YAML/TOML hygiene). The same checks run in CI
(`.github/workflows/ci.yml`) on every push and PR to `master`: ruff lint, ruff
format check, the pytest suite, and a SQLite `alembic upgrade head` smoke test.

---

## Search providers

Optional. With `SEARCH_PROVIDERS` empty (the default) the bot uses no search
engine: it reads the [feeds](#listing-sources) and
[company job boards](#company-job-boards) only. Search adds one thing, finding
companies that neither of those has ever mentioned.

To turn it on, set `SEARCH_PROVIDERS` to an ordered, comma-separated list. The
first with remaining quota is used; the rest are automatic fallbacks.

| Provider     | Env vars                              | Notes                          |
|--------------|---------------------------------------|--------------------------------|
| `serper`     | `SERPER_API_KEY`                      | Google results via serper.dev  |
| `bing`       | `BING_API_KEY`                        | Bing Web Search v7             |
| `brave`      | `BRAVE_API_KEY`                       | Brave Search API               |
| `google_pse` | `GOOGLE_PSE_API_KEY`, `GOOGLE_PSE_CX` | Programmable Search JSON API   |
| `mock`       | –                                     | Canned results for dev/tests   |

Adding a provider: implement the `SearchProvider` protocol (`search(query, *,
page, results_per_page) -> list[SearchResult]`) and register it in
`SearchManager.from_settings`. SerpAPI is a straightforward addition following
the same shape as `serper.py`.

Adding a platform: subclass `PlatformAdapter` (override `domains`,
`extract_job_id`, `_company_from_url`) and add it to `PlatformRegistry.default`.
The base class already handles JSON-LD + Open Graph + `<title>`.

---

## Location filtering

`locations` works in two modes:

```text
/jobs set-locations locations:"Bay Area, Toronto, Seattle, NYC, Redmond" required:True
```

- `required:False` (default) — matching locations get a **scoring bonus** and
  rank higher; everything else still posts.
- `required:True` — **only** those locations pass. Non-matching jobs are
  rejected at ingest, so they never reach the database or Discord.

Matching is **alias-aware** (`scoring/locations.py`), because postings spell
places many ways. Configuring `Bay Area` also matches SF, Palo Alto, Mountain
View, Sunnyvale, Santa Clara, Menlo Park, Cupertino, Redwood City, Foster City,
San Mateo, San Jose, Oakland and Berkeley. `Toronto` covers Mississauga,
Markham and North York; `Seattle` covers Bellevue and Kirkland; `NYC` covers
Manhattan and Brooklyn.

Bare state/province codes are deliberately **not** aliases — `Ontario, CA` is in
California and `Spokane, WA` is not Seattle, and both are correctly rejected.

Filtering applies at **ingest**, so it only affects jobs found from that point
on. To retire jobs already stored from before, run the purge tool (dry run by
default, and it reuses the same matcher so it agrees with the live filter):

```bash
docker compose -f docker-compose.prod.yml exec bot python scripts/purge_locations.py
docker compose -f docker-compose.prod.yml exec bot python scripts/purge_locations.py --apply
```

`Remote` is opt-in: add it to the list to include remote roles. A location the
alias table doesn't know (e.g. `Austin`) is matched literally, so nothing you
type is silently ignored. If a posting has no location field, the title is used
as a fallback; a posting with no location hint at all is filtered out.

---

## Platform priority

Not every ATS is equally pleasant to apply through: Ashby/Greenhouse/Lever take
a couple of minutes, while Workday and Oracle usually want an account and a
multi-page form. The scorer grades the hosting platform so equivalent postings
rank by how painful the application is.

Default tiers (`scoring/platform_prefs.py`):

| Tier | Platforms | Effect |
|---|---|---|
| Preferred | ashby, greenhouse, lever, workable, smartrecruiters | full bonus |
| Neutral | any other recognized ATS (jobvite, bamboohr, recruitee, …) | half bonus |
| Deprioritized | workday, oracle, successfactors, icims, adp | no bonus |

Override per server:

```text
/jobs set-platform-priority preferred:"ashby,greenhouse,lever" deprioritized:"workday,oracle"
```

Supplying a list *replaces* that tier's defaults rather than adding to it, and
an explicit entry always beats the built-in tiers — so deprioritizing `ashby`
works even though it ships as preferred. Leave a field blank to restore
defaults.

This is **ranking, not filtering**: deprioritized postings are still scored,
deduped and posted, they just sort lower and therefore land later given the
per-scan delivery cap. To stop searching a platform entirely, use
`/jobs disable-platform`.

---

## Publishing to a GitHub README

The bot can mirror its open listings into a Markdown table in a GitHub repo,
in the style of the SimplifyJobs internship READMEs. **Off by default** — it
writes public content, so it only runs once you configure it.

```bash
ENABLE_GITHUB_PUBLISH=true
GITHUB_PUBLISH_TOKEN=github_pat_...   # fine-grained PAT, Contents: Read and write
GITHUB_PUBLISH_REPO=you/your-internships-repo
GITHUB_PUBLISH_PATH=README.md
GITHUB_PUBLISH_BRANCH=main
```

Create the target repository yourself first. Scope the token to **only** that
repo — it is a write credential.

After each scan the bot builds the listing from every open, above-threshold job
and commits `README.md` and `jobs.json` together through the GitHub Git Data API.
No git binary, no clone, no credentials on disk, and no row limit.

**What a row has to pass** (`src/jobbot/listing/`), in this order. Every job that
is left out is counted by reason under `dropped` in `jobs.json`.

1. The feed does not mark it closed, or the employer's own board still lists it.
2. The title is a software role. Hardware, firmware, FPGA, mechanical, PhD,
   research scientist, product or program management, design, data science,
   sales and senior titles are dropped.
3. It is not a repeat of the same employer job id or normalized link.
4. The employer's ATS still lists it. Greenhouse, Ashby (`isListed` true), Lever
   and Workable are asked directly and a delisted role is dropped. Anything
   nobody can confirm, including every Workday role, is marked `UNVERIFIED`.
5. Its term is not over. The term comes from the title, then the employer's
   description, then the feed. A role with no stated term says `Unknown`.

**Reading the header.** `last updated` is the last time *every* source was
fetched successfully, so one failing source holds it back. The block above it
names each source that failed in the last run. `Age` counts from the employer's
own posting date and says `Unknown` where the employer's date is not available.

**Canada** comes first. Toronto, Waterloo, Vancouver, Montreal and Canada-wide
roles are collected even when `/jobs set-locations` leaves them out; Discord
still follows that setting.

Preview the result without a database, a token or a commit:

```bash
python scripts/build_listing.py --out /tmp/listing
```

**Putting the listing on the repo landing page.** GitHub only renders a file
named `README` (it looks in `.github/`, the repo root, then `docs/`), so the
table has to go there. Point `GITHUB_PUBLISH_PATH` at `README.md` and add these
markers wherever you want it:

```markdown
<!-- jobbot:begin -->
<!-- jobbot:end -->
```

Only the region between the markers is replaced; everything else stays
hand-written. Without markers the target file is replaced wholesale, which suits
a dedicated listings file.

This repository uses that layout: `README.md` is a short landing page whose
marker block holds the live table, and this file (`DOCS.md`) holds the
documentation that would otherwise be buried underneath it.

- **Commits mean something.** The document embeds a content-hash marker that
  covers rows, failures and the fetch date but not ages. A scan where the feeds
  failed and nothing else changed makes no commit.
- **Untrusted input is escaped.** Titles and company names come from
  third-party feeds and land on a public page, so pipes, newlines, control
  characters, Markdown syntax and angle brackets are all neutralized, and only
  `http(s)` links are emitted.
- **Best effort.** A bad token, a missing repo, or a network failure is logged
  and skipped — publishing never aborts a scan.

Add another destination by implementing the `Publisher` protocol
(`publish(listing) -> bool`) in `jobbot/publishers/` and registering it in
`ScanService._build_publishers`.

---

## Listing sources

The bot ingests **curated feeds**, which consume **no search-API quota**. Feeds carry better metadata than we could
scrape back off a job page, so records map straight to a job with no page fetch.

Enabled by default: **[SimplifyJobs](https://github.com/SimplifyJobs/Summer2027-Internships)**
`listings.json` (title, company, locations, terms, `date_posted`, `active`, and a
direct application URL per posting).

```bash
ENABLE_GITHUB_LISTINGS=true
GITHUB_LISTINGS_LOOKBACK_DAYS=30      # 0 = ingest the whole feed
GITHUB_LISTINGS_CATEGORIES=Software;AI/ML/Data    # semicolon-separated
```

- **New-grad roles** come from the sister feed (`GITHUB_NEW_GRAD_LISTINGS_URL`).
  They appear in the README and are never posted to Discord.
- **Cheap.** The feed is ~11 MB, so requests are conditional on the previous
  `ETag`; an unchanged feed costs a 304 and does no work.
- **Same guarantees as search.** Feed jobs go through the identical dedup,
  relevance-scoring, expiration, and posting path — a posting found by both the
  feed and a search query is stored once.
- **Category is only a pre-filter.** The deterministic scorer remains the
  authority on what counts as a software internship.
- **Third-party data is not trusted.** Only `http(s)` URLs are accepted, so a
  hostile entry can't reach a Discord link button.

> **First run posts a backlog.** With a 30-day lookback the feed yields a few
> hundred relevant postings. Delivery is capped per scan (25 by default), so the
> backlog trickles out over several scans rather than flooding the channel. To
> start with only genuinely new postings, set a small
> `GITHUB_LISTINGS_LOOKBACK_DAYS` (e.g. `3`) for the first scan.

### Company job boards

Greenhouse, Lever and Ashby each publish a company's open roles on a free JSON
API. Every posting URL the bot has seen, in a feed (closed roles included) or in
its own database, names a board on one of them. Each scan reads all of those
boards, about 2,300 of them, and keeps the intern and new-grad software roles.

```bash
ENABLE_JOB_BOARDS=true
```

- **Title decides.** It has to say intern, internship, co-op, new grad, graduate,
  early career or entry level, and pass the role rules of the published listing.
- **No lookback window.** A role on the board is open now, however old it is. The
  first scan can add a backlog; Discord delivery stays capped per scan.
- **The employer wins.** A role the feed calls closed, or that the bot had marked
  expired, is listed again while the board still has it.
- **Failures show.** A board that cannot be read after three tries is reported as
  `job_boards` at the top of the README and holds back `last updated`. A board
  that no longer exists (404) is not a failure.
- **Polite.** Each API gets at most 5 requests a second, and all of its requests
  wait when it answers 429. A scan takes several minutes because of this.
- **Limits.** Workday, SmartRecruiters, Workable and Lever's EU site are not
  read this way. A company nobody has listed yet is not found until a feed
  mentions it.
- `/jobs scan platform:ashby` (or `greenhouse`, `lever`) reads only those boards,
  and `/jobs disable-platform` leaves them out.

Add a source by implementing the `ListingSource` protocol (`fetch() ->
list[ExtractedJob]`) in `jobbot/sources/` and registering it in
`ScanService._build_listing_sources`.

---

## Discord commands

**Everyone:** `/jobs recent`, `/jobs search`, `/jobs stats`, `/jobs platforms`,
`/jobs queries`, `/jobs companies`, `/jobs saved`, `/jobs status`, `/jobs scan`.

**Admins / bot-manager roles only:** `/jobs set-channel`, `/jobs set-interval`,
`/jobs set-platform-priority`,
`/jobs set-locations`, `/jobs set-terms`, `/jobs set-keywords`,
`/jobs set-negative-keywords`, `/jobs set-min-score`, `/jobs enable-platform`,
`/jobs disable-platform`, `/jobs add-company-domain`, `/jobs remove-company-domain`,
`/jobs pause`, `/jobs resume`.

Each job embed carries **Apply** (link), **Irrelevant**, **Duplicate**, **Save**,
and **Hide company** buttons (persistent across restarts).

---

## Feature flags / roadmap

The first version focuses on reliable **search → dedup → filter → alert**. These
are scaffolded and gated for follow-up work:

- `ENABLE_LLM_CLASSIFICATION` — optional Anthropic classification refinement.
- Digests (hourly/daily/weekly) and per-category subscription roles — schema
  (`subscriptions`, `job_categories`) and digest embed builder are in place;
  scheduling them is the next increment.
- Playwright rendering for JS-only job pages (install the `playwright` extra).

---

## Deployment

Full runbooks live in **[DEPLOY.md](DEPLOY.md)**, including Discord application
setup, verification steps, and troubleshooting. Three supported paths:

| Path | Stack | Best for |
|---|---|---|
| **A. Docker Compose** ([docker-compose.prod.yml](docker-compose.prod.yml)) | containers + Postgres, localhost-only ports, restart policies | A Linux box you own (home server, ThinkPad, VPS) with Docker |
| **B. systemd + SQLite** ([deploy/jobbot.service](deploy/jobbot.service)) | bare metal, no Docker, no DB server | Oracle Cloud free tier, Raspberry Pi, tiny VPS (ARM-friendly) |
| **C. Managed platforms** | the same container image | Fly.io, Railway, Render, AWS ECS |

The bot only makes **outbound** connections — no inbound ports, port
forwarding, or firewall changes are needed on any path. Never commit `.env`.

---

## Testing

`pytest -q` covers query generation, URL canonicalization,
duplicate detection, job classification, negative-keyword filtering, relevance
scoring, expired-job detection, platform recognition, provider quota/fallback,
extraction, and Discord permission checks. HTML fixtures for Ashby, Greenhouse,
Lever, Workday, SmartRecruiters, and Workable live in `tests/fixtures/`.
