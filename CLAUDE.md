# jobwatch

A daily monitor of the science and technology job market (lab automation, AI
for chemistry and materials, drug discovery, cheminformatics, lab
instruments). The README describes what it does and how to run it; this file
holds the rules and the data notes an assistant working on it needs.

## Rules

- Python 3.11 or newer, **standard library only**.
- Public data only: no accounts, no logins, no personal data in the pipeline.
- Be polite to the platforms: requests to each host are spaced out
  (`adapters.HOST_DELAY`; honour a site's robots.txt crawl delay), and the
  monitor runs about once a day, no more.
- Before trusting a new source's slug, check that the board belongs to the
  right company: several plausible slugs belonged to other companies.
- `data/jobs.db` cannot be recreated (closed adverts are gone from their
  sources). Back it up before any change that rewrites stored rows, and say
  in the commit which backup holds the state before the change.
- Run the tests (`python3 -m unittest discover -s tests -t .`) after any
  change to `filters.py`, `store.py`, `run.py` or `link.py`; add a test for
  any new rule about when an advert is new, closed or linked.

## Answering "what has it found?"

1. `python3 -m jobwatch.status` (`--days 30`, `--place uk,switzerland,...`).
   Check the health section first: a source with errors, or a "suspect"
   drop to near zero, means the data there is unreliable, not that the
   market changed. If a source stays suspect run after run, check its
   careers page; if the drop is real, run `python3 -m jobwatch.accept NAME
   --dry-run`, then again with `--reason` (`--out-of-scope` if the source's
   search was narrowed).
2. For deeper questions, query `data/jobs.db` with sqlite3. Useful columns:
   `jobs.first_seen`, `last_seen`, `closed_at`, `close_reason`, `relevant`,
   `compensation`, `job_key`; text in `details.description`; the platform's
   original record in `raw.data`.
3. For trends, `python3 -m jobwatch.trends` (`--section`, `--company NAME`,
   `--weeks N`). Respect its warnings: "feed size jumped" means a feed
   artefact (a search changed), not hiring.

## Data notes

- A `jobs` row is a **listing** (one advert on one source). `job_key`
  numbers the **job**: a trigger gives each new listing its own id, and
  `jobwatch.link` gives later listings of the same job the earlier number.
  Count jobs with `COUNT(DISTINCT job_key)`; `id = job_key` picks each job's
  first listing. Link on the employer's reference number only, never on
  title alone; run `link.py --dry-run` first, after every board move.
- A source's backlog dates from its **first run that didn't fail**: those
  adverts were already open, so `first_seen` that day is not a posting date.
- An advert is closed only after **two successful runs in a row** miss it,
  and `closed_at` is the first of those runs, so closures show a day late.
  Failed runs don't count as misses.
- `close_reason = 'out of scope'` means the monitor stopped watching the
  advert (a search was narrowed), not that it closed: leave those out of
  closure counts.
- A **suspect** source (it suddenly listed far fewer adverts) never closes
  anything or moves its comparison point until `jobwatch.accept` is run.
- Since 2026-12-02 Workday's Cloudflare check (HTTP 429, `cf-mitigated:
  challenge`) refuses most Workday boards. The largest employers are read
  from their own careers sites' sitemaps instead (the "(careers site)"
  sources); their Workday entries are paused and those adverts were marked
  out of scope, dated the day of the block. Company trends for them break on
  that date: the careers sites list the whole board, not the old keyword
  searches. AstraZeneca's sitemap seems to hold only its newest 500 adverts,
  so a closure there may only mean an advert dropped out of that window.
- Sources with `locations = "all"` open every advert's page once for its
  place; text is kept only for keyword matches. A `details` row with an
  empty description means "opened for the location only".
- From 2026-12-04, keyword matches anywhere in the world keep their text,
  not only relevant ones (except on Workday), so description counts rise
  from then for reasons of collection, not the market: compare like with
  like. `trends --section skills` stays on relevant adverts by default.
- Ashby sends each advert's text as HTML and as plain text; only the plain
  text is kept.
