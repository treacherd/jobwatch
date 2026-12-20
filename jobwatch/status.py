"""Quick summary of what the monitor has collected and whether it is healthy.

Usage (from the project folder):
    python3 -m jobwatch.status            # health + recent relevant adverts
    python3 -m jobwatch.status --days 30  # look back further
    python3 -m jobwatch.status --place switzerland,singapore
                                          # every open relevant advert in
                                          # those countries, any age
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone

from .run import DB_PATH
from . import filters, store


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7, help="how far back to list new relevant adverts")
    ap.add_argument("--place", metavar="COUNTRIES",
                    help="list every open relevant advert in these countries, comma-separated: "
                         + ", ".join(filters.PLACES))
    args = ap.parse_args()

    if not DB_PATH.exists():
        print("No database yet. Run: python3 -m jobwatch.run")
        return
    db = store.connect(DB_PATH)
    if args.place:
        places = [p.strip().lower() for p in args.place.split(",") if p.strip()]
        unknown = [p for p in places if p not in filters.PLACES]
        if unknown:
            ap.error(f"unknown place {', '.join(unknown)}; choose from {', '.join(filters.PLACES)}")
        return by_place(db, places)

    runs = db.execute("SELECT COUNT(*) n, MIN(started) first, MAX(started) last FROM runs").fetchone()
    print(f"Runs: {runs['n']}  (first {runs['first']}, latest {runs['last']})")

    j = db.execute("""SELECT COUNT(*) total, COUNT(DISTINCT job_key) jobs, SUM(closed_at IS NULL) open,
                             SUM(relevant) rel, SUM(relevant AND closed_at IS NULL) rel_open
                      FROM jobs""").fetchone()
    print(f"Adverts seen: {j['total']} listings of {j['jobs']} individual jobs  (open now {j['open']});  "
          f"relevant listings: {j['rel']}  (open now {j['rel_open']})")

    # Health: latest status per source, and how many recent runs failed.
    print("\nHealth (latest run per source):")
    rows = db.execute("""
        SELECT s.source, s.status, s.n_listed, s.error,
               (SELECT COUNT(*) FROM (SELECT status FROM source_runs x WHERE x.source=s.source
                                      ORDER BY run_id DESC LIMIT 5) WHERE status!='ok') AS bad_recent
        FROM source_runs s
        WHERE s.run_id = (SELECT MAX(run_id) FROM source_runs y WHERE y.source = s.source)
        ORDER BY s.status != 'ok' DESC, s.source""").fetchall()
    problems = [r for r in rows if r["status"] != "ok" or r["bad_recent"]]
    print(f"  {len(rows) - len(problems)} sources healthy, {len(problems)} with problems")
    for r in problems:
        print(f"  [{r['status']}] {r['source']}: listed {r['n_listed']}, "
              f"{r['bad_recent']}/5 recent runs bad. {r['error'] or ''}")

    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # A source's first run records everything already open (its backlog), so
    # adverts first seen on that run are not counted as new. This applies to
    # sources added later as well as to the very first run. A job listed again
    # under another source (j.id != j.job_key) is not new either. The employer
    # is shown (company), which differs from the source only for job boards
    # that list many employers, such as jobs.ac.uk.
    new = db.execute("""SELECT company, title, location, url, first_seen, compensation FROM jobs j
                        WHERE relevant=1 AND first_seen >= ? AND j.id = j.job_key
                          AND first_seen > (SELECT COALESCE(MIN(CASE WHEN s.status != 'error'
                                                                     THEN r.started END), MIN(r.started))
                                            FROM source_runs s JOIN runs r ON r.id = s.run_id
                                            WHERE s.source = j.source)
                        ORDER BY first_seen DESC, company""", (since,)).fetchall()
    print(f"\nNew relevant adverts in the last {args.days} days (excluding each source's first-run backlog): {len(new)}")
    for r in new[:60]:
        pay = f"  [{r['compensation']}]" if r["compensation"] else ""
        print(f"  {r['first_seen'][:10]}  {r['company'][:22]:22} {r['title'][:60]:60} {r['location'][:40]}{pay}")
    if len(new) > 60:
        print(f"  ... and {len(new) - 60} more")


def by_place(db, places: list[str]) -> None:
    """Open relevant adverts in each named country, newest first, with the
    full location (not cut short), pay and closing date where known, and a
    link. Each source's first-run backlog is included. A job
    listed on two sources is shown once."""
    # A source that keeps failing (e.g. Workday's block) never closes
    # anything, so its adverts stay "open" with an old last_seen. They are
    # shown, but marked, since they may have closed since.
    latest = db.execute("SELECT MAX(last_seen) FROM jobs").fetchone()[0] or ""
    stale_before = (datetime.fromisoformat(latest.replace("Z", "+00:00"))
                    - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ") if latest else ""
    rows = db.execute("""SELECT j.company, j.title, j.location, j.url, j.first_seen, j.posted,
                                j.last_seen, j.compensation, substr(d.description, 1, 40) AS head
                         FROM jobs j LEFT JOIN details d ON d.job_id = j.id
                         WHERE j.relevant = 1 AND j.closed_at IS NULL
                           AND j.id = (SELECT MIN(id) FROM jobs k
                                       WHERE k.job_key = j.job_key AND k.closed_at IS NULL)
                         ORDER BY COALESCE(j.posted, j.first_seen) DESC""").fetchall()
    for place in places:
        found = [r for r in rows if filters.in_place(r["location"], place)]
        n_stale = sum(r["last_seen"] < stale_before for r in found)
        print(f"\n=== {place.title()}: {len(found)} open relevant adverts"
              f" ({n_stale} of them stale) ===")
        print("Date = posted if known, else first seen.\n")
        for r in found:
            date = (r["posted"] or r["first_seen"])[:10]
            extra = []
            if r["compensation"]:
                extra.append(r["compensation"])
            # Jobtrain and jobs.ac.uk texts start with "Closing date: YYYY-MM-DD".
            if r["head"] and r["head"].startswith("Closing date:"):
                extra.append("closes " + r["head"][len("Closing date:"):].split()[0])
            if r["last_seen"] < stale_before:
                extra.append(f"STALE: last seen {r['last_seen'][:10]}, source failing, may have closed")
            note = f"  [{'; '.join(extra)}]" if extra else ""
            print(f"  {date}  {r['company']}: {r['title']}{note}")
            print(f"              {r['location']}")
            print(f"              {r['url']}")


if __name__ == "__main__":
    main()
