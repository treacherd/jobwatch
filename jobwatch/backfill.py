"""Fill in where adverts are, for sources set to locations = "all" in
sources.toml (the big companies' careers sites, whose sitemaps give no place).

It opens the page of every open advert there that has no location yet and
hasn't been opened before. Only keyword matches keep their full text. A page
the site says is gone (the advert closed since the last run) is counted as
"gone", not as a failure, and is left for the daily run to close. It never
lists a board or closes anything, so it can run at any time without touching
the daily figures. The daily run does the same for new adverts (up to
run.MAX_LOCATIONS_PER_SOURCE per source); this is for catching up.

Sources take turns, one page each, so each site gets one request every few
seconds (its HOST_DELAY or more) while the job as a whole runs at about the
speed of the slowest site. A source is dropped for the rest of the job after
run.MAX_FAILS_IN_A_ROW failures in a row (the site is probably refusing us).
Stopping it part way (Ctrl-C) keeps everything done so far; run it again to
carry on.

Usage (from the project folder):
    python3 -m jobwatch.backfill --dry-run            # how many are missing
    python3 -m jobwatch.backfill                      # fill them all in
    python3 -m jobwatch.backfill --only Roche --limit 20
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter, deque

from . import adapters, filters, store
from .run import DB_PATH, MAX_FAILS_IN_A_ROW, fetch_detail, load_config, load_sources, now_iso


def missing(db, name: str) -> list:
    """Open adverts with no location that have never been opened, newest first."""
    return db.execute(
        """SELECT j.id, j.ext_id, j.title, j.url FROM jobs j
           WHERE j.source = ? AND j.closed_at IS NULL
             AND (j.location IS NULL OR j.location = '')
             AND NOT EXISTS (SELECT 1 FROM details d WHERE d.job_id = j.id)
           ORDER BY j.first_seen DESC, j.id DESC""", (name,)).fetchall()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="only sources whose name contains this text")
    ap.add_argument("--limit", type=int, help="at most this many pages per source")
    ap.add_argument("--dry-run", action="store_true", help="only count what is missing")
    args = ap.parse_args()

    sources = [s for s in load_sources(load_config(), args.only) if s.get("locations") == "all"]
    if not sources:
        print('No matching sources with locations = "all".')
        return 1
    db = store.connect(DB_PATH)
    queues = {s["name"]: deque(missing(db, s["name"])[:args.limit]) for s in sources}
    by_name = {s["name"]: s for s in sources}
    for name, q in queues.items():
        print(f"  {name:42} {len(q):5} adverts to open")
    total = sum(len(q) for q in queues.values())
    print(f"  {'total':42} {total:5}")
    if args.dry_run or not total:
        return 0

    started = now_iso()
    t0 = time.monotonic()
    opened, located, gone, failed, in_a_row = Counter(), Counter(), Counter(), Counter(), Counter()
    done = 0
    try:
        while queues:
            for name in list(queues):
                q = queues[name]
                if not q:
                    del queues[name]
                    continue
                row = q.popleft()
                job = adapters.Listing(ext_id=row["ext_id"], title=row["title"], location="", url=row["url"])
                outcome = fetch_detail(db, by_name[name], row["id"], job, started,
                                       keep_text=filters.keyword_match(row["title"]))
                done += 1
                if outcome == "ok":
                    opened[name] += 1
                    in_a_row[name] = 0
                    located[name] += bool(store.location_of(db, row["id"]))
                elif outcome == "gone":   # closed since the last run: not a refusal
                    gone[name] += 1
                    in_a_row[name] = 0
                else:
                    failed[name] += 1
                    in_a_row[name] += 1
                    if in_a_row[name] >= MAX_FAILS_IN_A_ROW:
                        print(f"  {name}: {in_a_row[name]} failures in a row, stopping this source "
                              f"({len(q)} left for the daily run)", flush=True)
                        del queues[name]
                if done % 25 == 0:
                    db.commit()
                if done % 250 == 0:
                    mins = (time.monotonic() - t0) / 60
                    print(f"  {done}/{total} opened in {mins:.0f} min", flush=True)
    except KeyboardInterrupt:
        print("Stopped part way; everything done so far is kept.")
    db.commit()

    print(f"\nDone in {(time.monotonic() - t0) / 60:.0f} min:")
    for s in sources:
        n = s["name"]
        print(f"  {n:42} opened {opened[n]:5}  with a location {located[n]:5}  "
              f"gone {gone[n]:3}  failed {failed[n]:3}")
    db.close()
    return 0 if not failed else 2


if __name__ == "__main__":
    sys.exit(main())
