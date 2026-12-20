"""Run the monitor once: check every source, update the database, log health.

Usage (from the project folder):
    python3 -m jobwatch.run                 # all sources
    python3 -m jobwatch.run --only CuspAI   # sources whose name contains this
    python3 -m jobwatch.run --list-only     # skip fetching descriptions

Safe to re-run at any time. Each source is handled separately, so one broken
source never stops the others or corrupts their data.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from . import adapters, filters, store

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ROOT / "sources.toml"
DB_PATH = ROOT / "data" / "jobs.db"
# Kept outside the project so it can never be committed to git.
ADZUNA_KEYS = Path.home() / ".config" / "jobwatch" / "adzuna.json"

# Cap on description fetches per source per run, so the first run (when
# everything is new) stays reasonable. The rest are fetched on later runs.
MAX_DETAILS_PER_SOURCE = 80
# Cap on advert pages opened only to read the location (sources with
# locations = "all"). Thermo Fisher alone adds about 120 adverts a day.
MAX_LOCATIONS_PER_SOURCE = 300
# Stop opening a source's advert pages after this many failures in a row:
# the site is probably refusing us, and each failure costs ~30 s of retries.
MAX_FAILS_IN_A_ROW = 5
GONE = (404, 410)   # HTTP codes meaning the advert's page no longer exists


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_config() -> dict:
    with open(SOURCES, "rb") as f:
        return tomllib.load(f)


def load_sources(config: dict, only: str | None) -> list[dict]:
    sources = [s for s in config.get("source", []) if s.get("active", True)]
    if only:
        sources = [s for s in sources if only.lower() in s["name"].lower()]
    return sources


def _log_source_run(db, run_id: int, name: str, r: dict) -> None:
    db.execute(
        """INSERT INTO source_runs (run_id, source, status, n_listed, n_new, n_closed,
               n_details, seconds, error, n_locations) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (run_id, name, r["status"], r["n_listed"], r["n_new"], r["n_closed"],
         r["n_details"], r["seconds"], r["error"], r.get("n_locations")))
    db.commit()


def fetch_detail(db, src: dict, job_id: int, job, started: str, keep_text: bool = True) -> str:
    """Open one advert's own page or record, save its text (or, with
    keep_text=False, only note that it was opened) and the fuller location
    it gives. Returns "ok"; "gone" if the site says the page no longer
    exists (HTTP 404 or 410: the advert closed since the list was read, and
    will drop off the list); or "failed" for any other error. Neither of the
    last two saves anything, so the advert is tried again on a later run if
    it is still listed."""
    try:
        desc, full_loc = adapters.DETAILERS[src["ats"]](src["slug"], job)
    except Exception as e:   # one bad advert must not lose the source's whole run
        if getattr(e, "status", None) in GONE:
            print(f"    page gone (advert closed): {job.title}: {e}", file=sys.stderr)
            return "gone"
        print(f"    detail failed: {job.title}: {type(e).__name__}: {e}", file=sys.stderr)
        return "failed"
    store.save_details(db, job_id, desc if keep_text else None, started)
    if full_loc and src.get("location_suffix"):
        full_loc = f"{full_loc}, {src['location_suffix']}"
    if full_loc:
        rel = filters.is_relevant(job.title, full_loc)
        db.execute("UPDATE jobs SET location=?, relevant=?, posted=COALESCE(?, posted), "
                   "employment_type=COALESCE(?, employment_type) WHERE id=?",
                   (full_loc, int(rel), job.posted, job.employment_type, job_id))
    return "ok"


def run_adzuna(db, cfg: dict, run_id: int, started: str) -> list[tuple[str, dict]]:
    """Market index: one health row per country. Adzuna adverts are never
    marked closed, because a search only returns the newest results."""
    if not ADZUNA_KEYS.exists():
        print("  Adzuna: no keys yet (run scripts/adzuna-setup.sh), skipped")
        return []
    creds = json.loads(ADZUNA_KEYS.read_text())
    every = cfg.get("histogram_every_days", 7)
    results = []
    for country, queries in cfg.get("queries", {}).items():
        name = f"Adzuna {country.upper()}"
        t0 = time.monotonic()
        r = {"status": "ok", "n_listed": 0, "n_new": 0, "n_closed": 0, "n_details": 0, "error": None}
        failed = []
        for q in queries:
            try:
                total, mean, listings = adapters.adzuna_search(country, q, creds)
                db.execute("INSERT OR REPLACE INTO market_counts VALUES (?,?,?,?,?,?)",
                           (run_id, started, country, q, total, mean))
                r["n_listed"] += total
                for job in listings:
                    relevant = filters.keyword_match(job.title)
                    job_id, state = store.upsert_job(db, name, job, relevant, started)
                    r["n_new"] += state == "new"
                    if relevant and job.description and not store.has_details(db, job_id):
                        store.save_details(db, job_id, job.description, started)
                        r["n_details"] += 1
                last = db.execute("SELECT MAX(taken) t FROM salary_histograms WHERE country=? AND query=?",
                                  (country, q)).fetchone()["t"]
                if not last or (datetime.fromisoformat(started[:10]) - datetime.fromisoformat(last[:10])).days >= every:
                    hist = adapters.adzuna_histogram(country, q, creds)
                    db.execute("INSERT OR REPLACE INTO salary_histograms VALUES (?,?,?,?)",
                               (started, country, q, json.dumps(hist)))
                db.commit()
            except Exception as e:
                db.rollback()
                failed.append(f"{q}: {type(e).__name__}: {e}"[:200])
        if failed:
            r["status"] = "error" if len(failed) == len(queries) else "suspect"
            r["error"] = f"{len(failed)}/{len(queries)} searches failed; first: {failed[0]}"
        r["seconds"] = round(time.monotonic() - t0, 1)
        _log_source_run(db, run_id, name, r)
        results.append((name, r))
    return results


def run_source(db, src: dict, run_id: int, started: str, fetch_details: bool,
               max_details: int = MAX_DETAILS_PER_SOURCE,
               max_locations: int = MAX_LOCATIONS_PER_SOURCE) -> dict:
    name, ats, slug = src["name"], src["ats"], src["slug"]
    t0 = time.monotonic()
    result = {"status": "ok", "n_listed": 0, "n_new": 0, "n_closed": 0, "n_details": 0,
              "n_locations": 0, "error": None}
    try:
        lister = adapters.LISTERS[ats]
        if ats == "workday":
            listings = lister(slug, src.get("search"))
        elif ats in ("page", "sitemap", "jobtrain", "jobsacuk"):
            listings = lister(slug, src)   # needs the source's link/section settings
        else:
            listings = lister(slug)
        result["n_listed"] = len(listings)

        # A source that suddenly returns nothing (or far fewer than usual) is
        # more likely broken than empty. Don't close its adverts on that basis.
        prev = store.previous_count(db, name)
        suspect = prev is not None and (
            (len(listings) == 0 and prev >= 3) or (prev >= 20 and len(listings) < prev * 0.3))

        detailer = adapters.DETAILERS.get(ats) if fetch_details else None
        want_text, want_location = [], []
        for job in listings:
            relevant = filters.is_relevant(job.title, job.location)
            job_id, state = store.upsert_job(db, name, job, relevant, started)
            if state == "new":
                result["n_new"] += 1
            if store.has_details(db, job_id):
                continue

            matches = filters.keyword_match(job.title)
            # Workday may show "3 Locations", and a sitemap gives no place at
            # all: the advert itself has to be fetched to find out where it is.
            needs_location = matches and (
                (ats == "workday" and filters.MULTI_LOCATION.match(job.location or ""))
                or (ats == "sitemap" and not job.location))
            # Full text for relevant adverts and, since 2026-12-03, for keyword
            # matches anywhere in the world (the wider market picture). Not on
            # Workday, where every extra request counts against us with its
            # Cloudflare check.
            if relevant or needs_location or (matches and ats != "workday"):
                if job.description:   # the list feed already had it: no request
                    store.save_details(db, job_id, job.description, started)
                    result["n_details"] += 1
                else:
                    want_text.append((not relevant, job_id, job))
            # Everything else: only where it is, if the source asks for that.
            elif src.get("locations") == "all" and not store.location_of(db, job_id):
                want_location.append((job_id, job))

        # Relevant adverts first, so worldwide ones never crowd them out.
        want_text.sort(key=lambda w: w[0])
        if detailer:
            for _, job_id, job in want_text[:max_details]:
                result["n_details"] += fetch_detail(db, src, job_id, job, started) == "ok"

        if suspect:
            result["status"] = "suspect"
            result["error"] = f"listed {len(listings)}, previously {prev}; adverts not closed"
        else:
            result["n_closed"] = store.close_missing(db, name, started)
        db.commit()

        # Locations last, once the list is safely saved: this can take a while
        # (a few hundred pages at 2-4 s each when a source is catching up).
        # A "gone" page is a normal answer from the site, so only real
        # failures count towards giving up on it for this run.
        fails = 0
        for job_id, job in want_location[:max_locations] if detailer else []:
            outcome = fetch_detail(db, src, job_id, job, started, keep_text=False)
            if outcome == "ok":
                result["n_locations"] += 1
            if outcome != "failed":
                fails = 0
            else:
                fails += 1
                if fails >= MAX_FAILS_IN_A_ROW:
                    print(f"    {name}: {fails} advert pages failed in a row; "
                          "the rest wait for the next run", file=sys.stderr)
                    break
            if result["n_locations"] % 25 == 0:
                db.commit()
        db.commit()
    except Exception as e:  # one source failing must not stop the rest
        db.rollback()
        result["status"] = "error"
        result["error"] = f"{type(e).__name__}: {e}"[:500]

    result["seconds"] = round(time.monotonic() - t0, 1)
    _log_source_run(db, run_id, name, result)
    return result


def _print(name: str, r: dict) -> None:
    flag = {"ok": "  ", "suspect": "? ", "error": "! "}[r["status"]]
    line = (f"{flag}{name[:40]:40} listed {r['n_listed']:5}  new {r['n_new']:4}  "
            f"closed {r['n_closed']:4}  details {r['n_details']:3}  {r['seconds']:6}s")
    if r.get("n_locations"):
        line += f"  locations {r['n_locations']}"
    print(line + (f"  {r['error']}" if r["error"] else ""), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="run only sources whose name contains this text")
    ap.add_argument("--list-only", action="store_true", help="don't fetch full descriptions")
    ap.add_argument("--no-adzuna", action="store_true", help="skip the Adzuna market index")
    ap.add_argument("--max-details", type=int, default=MAX_DETAILS_PER_SOURCE,
                    help=f"description fetches per source this run (default {MAX_DETAILS_PER_SOURCE}); "
                         "raise it to catch up a new source in one go")
    ap.add_argument("--max-locations", type=int, default=MAX_LOCATIONS_PER_SOURCE,
                    help=f"advert pages opened only for the location, per source this run "
                         f"(default {MAX_LOCATIONS_PER_SOURCE}; sources with locations = \"all\")")
    args = ap.parse_args()

    config = load_config()
    sources = load_sources(config, args.only)
    want_adzuna = not args.no_adzuna and "adzuna" in config and (
        not args.only or args.only.lower() in "adzuna")
    if not sources and not want_adzuna:
        print("No matching sources.")
        return 1

    db = store.connect(DB_PATH)
    started = now_iso()
    run_id = db.execute("INSERT INTO runs (started, note) VALUES (?, ?)",
                        (started, args.only)).lastrowid
    db.commit()
    print(f"Run {run_id} started {started}: {len(sources)} sources")

    counts = {"ok": 0, "suspect": 0, "error": 0}
    for src in sources:
        r = run_source(db, src, run_id, started, not args.list_only, args.max_details,
                       args.max_locations)
        counts[r["status"]] += 1
        _print(src["name"], r)
    if want_adzuna:
        for name, r in run_adzuna(db, config["adzuna"], run_id, started):
            counts[r["status"]] += 1
            _print(name, r)

    db.execute("UPDATE runs SET finished=? WHERE id=?", (now_iso(), run_id))
    db.commit()
    db.close()
    print(f"Done: {counts['ok']} ok, {counts['suspect']} suspect, {counts['error']} failed")
    return 0 if counts["error"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
