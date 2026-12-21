# jobwatch

A monitor for the science and technology job market. Once a day it reads
the public job boards of about 80 organisations in lab automation, AI for
chemistry and materials, drug discovery, cheminformatics and lab
instruments, stores every advert in SQLite, and keeps the history: when each
advert appeared, how long it stayed open, where it was, and what its text
asks for. On top of that history it reports market trends: hiring per
company over time, possible hiring freezes, new adverts per month, how long
adverts stay open, and how often skills (Python, machine learning, robotics,
...) are asked for.

Python 3.11+, **standard library only**: no packages to install.

At the time of writing it has run daily since November 2026: about 40,000
listings of 34,000 individual jobs worldwide, with full text kept for 3,500.
The database itself is not part of this repository.

## Highlights

- **15 hiring platforms, one interface.** Adapters for Workday, Greenhouse,
  Ashby, Lever, Workable, SmartRecruiters, Personio, Teamtailor, iCIMS,
  Breezy, Pinpoint, Jobtrain and jobs.ac.uk each return the same `Listing`
  record. Two generic adapters cover sites with no feed: `page` watches a
  careers page with a few patterns from `sources.toml`, and `sitemap` reads
  adverts from a site's sitemap, taking the place from the advert's
  schema.org `JobPosting` data.
- **Data you can trust over time.** The hard part of a monitor is not
  fetching but knowing what a change means:
  - an advert is closed only after **two successful runs in a row** miss it
    (one bad response would otherwise close hundreds of live adverts), and
    the closure is dated at the first miss;
  - a source that suddenly lists far fewer adverts is marked **suspect** and
    closes nothing until a person has checked it (`jobwatch.accept`);
  - each source runs in its own transaction, so one broken source never
    stops the rest or corrupts their data;
  - adverts that drop out because a search was narrowed are marked **out of
    scope**, not closed, so they never count as closures in trends.
- **One job, several listings.** When an employer's board moves platform,
  the same job appears twice. `jobwatch.link` matches listings on the
  employer's own reference number, never on title alone (on one board about
  30 of 680 adverts shared a title with an older one but not its number), and
  gives them one `job_key`, so trends count jobs, not listings.
- **Adapting when a platform pushes back.** In December 2026 Workday's
  Cloudflare check began refusing automated requests for most employers. The
  eight largest were moved to their own careers sites' sitemaps, and 6,613
  jobs found under both sources were linked, so their histories continue
  across the move.
- **Polite by design.** Public data only, no accounts or logins. Requests
  are spaced per host (`HOST_DELAY`), including a 5-minute gap where a site's
  robots.txt asks for one, and descriptions are fetched in capped batches.
- **Tested.** `tests/` covers the relevance rules, an advert's life across
  runs (new, missed once, closed, reopened, suspect drops, failed runs) and
  job linking, against a throwaway database and a fake feed: no network.

## How it was made

I set out what jobwatch needed to do and directed Claude Code, which wrote
the code and did most of the design work. I run it every day, check its
output against the job boards, and decide what to fix or change when a source
breaks or the data looks wrong. [CLAUDE.md](CLAUDE.md) holds the
project's standing instructions and data notes, kept up to date as the
design changed.

## Use

```
python3 -m jobwatch.run                    # check every source once (about once a day)
python3 -m jobwatch.run --only Roche       # sources whose name contains this
python3 -m jobwatch.status                 # health of each source + new relevant adverts
python3 -m jobwatch.status --place uk,switzerland   # every open relevant advert there
python3 -m jobwatch.trends                 # trends; --section companies|monthly|time|skills
python3 -m jobwatch.trends --company Roche # one company, week by week
python3 -m unittest discover -s tests -t . # the tests
```

Other commands: `jobwatch.accept` (accept a checked "suspect" drop),
`jobwatch.link` (link listings after a board moves), `jobwatch.backfill`
(fill in missing locations), `jobwatch.refilter` (re-apply changed
relevance rules to stored adverts), `jobwatch.backup` (dated, integrity-checked
copies of the database).

**Relevant** means a title keyword match (automation, chemistry,
applications, lab data, hands-on engineering, research posts) in a target
region (UK, Switzerland, Singapore, or remote in Europe); the rules are in
`jobwatch/filters.py`. Every advert is stored either way, so overall hiring
volume is known for every company.

## Sources

`sources.toml` lists the feeds: a name, the platform (`ats`), the
employer's ID on it, and optional settings (keyword searches for very large
boards, patterns for `page` and `sitemap` sources, `active = false` to pause
one without losing its history). Before adding one, check that the board
really belongs to that employer: several plausible slugs turned out to
belong to other companies.

Adzuna, a job search engine, can add a market-wide index (total adverts and
mean advertised salary per search). It needs API keys
(`bash scripts/adzuna-setup.sh`, stored outside the project) and an
`[adzuna]` section in `sources.toml`; without them it is skipped.

## Running it daily (macOS)

`scripts/com.jobwatch.daily.plist` is a launchd job that runs
`scripts/scheduled.sh` at 17:05: the monitor and a backup under `caffeinate`
(`scripts/daily.sh`, which first waits for the network), then
`scripts/sleep_if_idle.sh`, which puts the Mac back to sleep only if nobody
is using it (no recent keyboard or click, no SSH session, no app holding it
awake). The Mac is woken beforehand with `pmset repeat wake`.

## Layout

```
jobwatch/adapters.py   one adapter per platform, plus page and sitemap readers
jobwatch/filters.py    region and keyword rules for "relevant"
jobwatch/store.py      the SQLite schema, upserts, two-miss closing
jobwatch/run.py        runs every source once; suspect detection
jobwatch/status.py     health check and recent relevant adverts
jobwatch/trends.py     trends over time, with warnings for feed artefacts
jobwatch/link.py       links one job's listings across sources (job_key)
jobwatch/accept.py     accepts a checked suspect drop, or marks out of scope
jobwatch/backfill.py   fills in locations for open adverts
jobwatch/refilter.py   re-applies the relevance rules to stored adverts
jobwatch/backup.py     dated database copies, integrity-checked
sources.toml           the feeds
scripts/               the daily schedule (launchd) and Adzuna key setup
tests/                 unittest; no network
data/jobs.db           the collected data (created on the first run; not in git)
```

## Reading the data

A `jobs` row is a listing: one advert on one source. Count individual jobs
with `COUNT(DISTINCT job_key)`; the row with `id = job_key` is a job's
first listing. Leave `close_reason = 'out of scope'` out of closure counts.
A source's first run records its whole backlog, so `first_seen` on that day
is not a posting date. Full text is in `details.description` and each
platform's original record in `raw.data`.
