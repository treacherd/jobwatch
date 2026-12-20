"""SQLite storage.

Tables:
  jobs         one row per advert ever seen: when it was first and last seen,
               and when it disappeared (closed_at). This gives how long roles
               stay open and how hiring changes over time. close_reason is
               empty for a normal closure, or 'out of scope' when we stopped
               watching the advert because a source's search was narrowed
               (see accept.py): not a real closure. Strictly, a row is one
               listing (an advert on one source); job_key says which listings
               are the same job (see JOB_KEY and link.py).
  details     the full description of relevant adverts, and (from 2026-12-03)
               of keyword-matching adverts anywhere except on Workday, saved
               once. A row with an empty description means the advert page
               was opened only to read its location (locations = "all").
  raw          the platform's original record for every advert, saved once,
               so anything can be re-analysed later with new rules. Ashby
               records leave out the HTML copy of the text (descriptionHtml)
               when the plain-text copy is there.
  runs         one row per monitor run.
  source_runs  the health log: how each source did on each run. A source
               that fails or suddenly returns nothing shows up here.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY,
    source          TEXT NOT NULL,
    ext_id          TEXT NOT NULL,
    company         TEXT,           -- same as source, except for aggregators
    title           TEXT NOT NULL,
    location        TEXT,
    url             TEXT,
    department      TEXT,
    employment_type TEXT,
    posted          TEXT,
    compensation    TEXT,
    relevant        INTEGER NOT NULL DEFAULT 0,
    first_seen      TEXT NOT NULL,
    last_seen       TEXT NOT NULL,
    closed_at       TEXT,
    close_reason    TEXT,           -- NULL, or 'out of scope' (stopped watching)
    times_reopened  INTEGER NOT NULL DEFAULT 0,
    job_key         INTEGER,        -- the job's number: see JOB_KEY below
    UNIQUE (source, ext_id)
);
CREATE INDEX IF NOT EXISTS jobs_open ON jobs (source, closed_at);
CREATE INDEX IF NOT EXISTS jobs_relevant ON jobs (relevant, first_seen);

CREATE TABLE IF NOT EXISTS details (
    job_id      INTEGER PRIMARY KEY REFERENCES jobs(id),
    fetched_at  TEXT NOT NULL,
    description TEXT
);

CREATE TABLE IF NOT EXISTS raw (
    job_id  INTEGER PRIMARY KEY REFERENCES jobs(id),
    data    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id        INTEGER PRIMARY KEY,
    started   TEXT NOT NULL,
    finished  TEXT,
    note      TEXT
);

-- Market-wide index from Adzuna: total adverts and mean advertised salary
-- for each search, every run.
CREATE TABLE IF NOT EXISTS market_counts (
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    taken        TEXT NOT NULL,
    country      TEXT NOT NULL,
    query        TEXT NOT NULL,
    total        INTEGER,
    mean_salary  REAL,
    PRIMARY KEY (run_id, country, query)
);

-- Weekly salary distribution per search: {"salary band": number of adverts}.
CREATE TABLE IF NOT EXISTS salary_histograms (
    taken    TEXT NOT NULL,
    country  TEXT NOT NULL,
    query    TEXT NOT NULL,
    data     TEXT NOT NULL,
    PRIMARY KEY (taken, country, query)
);

CREATE TABLE IF NOT EXISTS source_runs (
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    source      TEXT NOT NULL,
    status      TEXT NOT NULL,      -- ok | error | suspect
    n_listed    INTEGER,
    n_new       INTEGER,
    n_closed    INTEGER,
    n_details   INTEGER,
    seconds     REAL,
    error       TEXT,
    n_locations INTEGER,            -- advert pages opened only for the location
    PRIMARY KEY (run_id, source)
);
"""

# A row of jobs is one listing: one advert as one source listed it. The same
# job can be listed by two sources, e.g. on Workday and then on the company's
# own careers site after the 2026-12-02 move. job_key numbers the job itself:
# the id of its first listing. A new listing is a job of its own until
# jobwatch.link finds an earlier listing with the same reference number and
# gives both the earlier one's number. So COUNT(DISTINCT job_key) counts
# individual jobs, and the row whose id = job_key is the job's first listing.
JOB_KEY = """
CREATE INDEX IF NOT EXISTS jobs_key ON jobs (job_key);
CREATE TRIGGER IF NOT EXISTS jobs_key_default AFTER INSERT ON jobs
WHEN NEW.job_key IS NULL
BEGIN
    UPDATE jobs SET job_key = NEW.id WHERE id = NEW.id;
END;
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA)
    # Columns added after the database was first created. CREATE TABLE IF NOT
    # EXISTS leaves an existing table alone, so add them here.
    cols = {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}
    if "close_reason" not in cols:
        db.execute("ALTER TABLE jobs ADD COLUMN close_reason TEXT")
    if "job_key" not in cols:   # added 2026-12-04: every existing listing starts as its own job
        db.execute("ALTER TABLE jobs ADD COLUMN job_key INTEGER")
        db.execute("UPDATE jobs SET job_key = id")
        db.commit()
    db.executescript(JOB_KEY)
    cols = {r["name"] for r in db.execute("PRAGMA table_info(source_runs)")}
    if "n_locations" not in cols:
        db.execute("ALTER TABLE source_runs ADD COLUMN n_locations INTEGER")
    return db


def upsert_job(db, source: str, job, relevant: bool, now: str) -> tuple[int, str]:
    """Insert a new advert or update an existing one.
    Returns (job id, 'new' | 'reopened' | 'seen').

    A placeholder location (Workday's '3 Locations', or none at all from a
    sitemap) never overwrites the real places found earlier from the advert
    itself."""
    from .filters import MULTI_LOCATION
    row = db.execute("SELECT id, closed_at, close_reason, location FROM jobs WHERE source=? AND ext_id=?",
                     (source, job.ext_id)).fetchone()
    if row is None:
        cur = db.execute(
            """INSERT INTO jobs (source, ext_id, company, title, location, url, department,
                   employment_type, posted, compensation, relevant, first_seen, last_seen)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (source, job.ext_id, job.company or source, job.title, job.location, job.url, job.department,
             job.employment_type, job.posted, job.compensation, int(relevant), now, now))
        job_id = cur.lastrowid
        db.execute("INSERT INTO raw (job_id, data) VALUES (?, ?)",
                   (job_id, json.dumps(job.raw, ensure_ascii=False, default=str)))
        return job_id, "new"
    # An 'out of scope' advert that shows up again (the search was widened)
    # is simply watched again: it never really closed, so it isn't a reopening.
    state = "reopened" if row["closed_at"] and not row["close_reason"] else "seen"
    placeholder = not job.location or MULTI_LOCATION.match(job.location)
    keep_old = placeholder and row["location"] and not MULTI_LOCATION.match(row["location"])
    location = row["location"] if keep_old else job.location
    db.execute(
        """UPDATE jobs SET title=?, location=?, url=?, last_seen=?, closed_at=NULL,
               close_reason=NULL, compensation=COALESCE(?, compensation),
               times_reopened=times_reopened + ?
           WHERE id=?""",
        (job.title, location, job.url, now, job.compensation,
         1 if state == "reopened" else 0, row["id"]))
    # Relevance is recalculated from the stored location (which may be the
    # fuller one found earlier), so rule changes and fixes take effect.
    if not job.company:   # aggregators set their own relevance
        from .filters import is_relevant
        relevant = is_relevant(job.title, location)
    db.execute("UPDATE jobs SET relevant=? WHERE id=?", (int(relevant), row["id"]))
    return row["id"], state


def has_details(db, job_id: int) -> bool:
    return db.execute("SELECT 1 FROM details WHERE job_id=?", (job_id,)).fetchone() is not None


def location_of(db, job_id: int) -> str | None:
    """The stored location, which may be fuller than the list feed's."""
    row = db.execute("SELECT location FROM jobs WHERE id=?", (job_id,)).fetchone()
    return row["location"] if row else None


def save_details(db, job_id: int, description: str | None, now: str) -> None:
    db.execute("INSERT OR REPLACE INTO details (job_id, fetched_at, description) VALUES (?,?,?)",
               (job_id, now, description))


def close_missing(db, source: str, run_started: str) -> int:
    """Mark adverts as closed once two successful runs in a row have not seen them.

    One missed run is not enough: some boards (e.g. Thermo Fisher's keyword
    search) return a slightly different set each time, and a single bad
    response would otherwise close hundreds of live adverts.

    An advert seen on the previous successful run has last_seen equal to that
    run's start, so "last_seen < previous run's start" means it was missing
    from both that run and this one. closed_at is set to the previous run's
    start, i.e. the first run that missed it, which is closest to when it
    really came down. Call this before logging the current run's source_runs row.
    """
    prev = db.execute(
        """SELECT r.started FROM source_runs s JOIN runs r ON r.id = s.run_id
           WHERE s.source=? AND s.status='ok' AND r.started < ?
           ORDER BY r.started DESC LIMIT 1""", (source, run_started)).fetchone()
    if prev is None:
        return 0   # no earlier successful run to confirm against
    cur = db.execute(
        "UPDATE jobs SET closed_at=? WHERE source=? AND closed_at IS NULL AND last_seen < ?",
        (prev["started"], source, prev["started"]))
    return cur.rowcount


def previous_count(db, source: str) -> int | None:
    """How many adverts the source listed on its last successful run."""
    row = db.execute(
        """SELECT n_listed FROM source_runs WHERE source=? AND status='ok'
           ORDER BY run_id DESC LIMIT 1""", (source,)).fetchone()
    return row["n_listed"] if row else None
