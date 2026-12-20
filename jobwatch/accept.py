"""Accept that a source really does list far fewer adverts than before.

When a source suddenly lists under 30% of its last good count (or nothing),
the monitor marks the run "suspect" and closes nothing, in case the feed is
broken. That protection never lifts by itself, because a suspect run never
becomes the new comparison point. A real collapse in hiring (the freeze you
want to see) would be stuck the same way. Once you have checked by hand, on
the company's careers page, that the drop is real, run this to accept it.

Usage (from the project folder):
    python3 -m jobwatch.accept NVIDIA --dry-run       # show, change nothing
    python3 -m jobwatch.accept NVIDIA --reason "company paused hiring"
    python3 -m jobwatch.accept NVIDIA --out-of-scope --reason "search narrowed"

What it does to that one source:
  * Adverts that two successful runs in a row have missed are closed, dated
    from the first run that missed them. This is the normal closing rule,
    applied to the runs that were held back.
  * With --out-of-scope (when you narrowed the source's search, not when the
    company took adverts down), adverts that dropped out exactly when the drop
    began are marked 'out of scope' instead. We stopped watching them, which
    says nothing about when they really closed, so trends never counts them as
    closures. If one comes back into the search, it is simply watched again.
  * The latest run is marked ok, so it becomes the comparison point for the
    next daily run. Its health note records what was accepted and why.
"""
from __future__ import annotations

import argparse
from datetime import date

from . import store
from .run import DB_PATH


def accept(db, source: str, reason: str, out_of_scope: bool) -> dict:
    runs = db.execute(
        """SELECT s.run_id, s.status, s.n_listed, s.error, r.started
           FROM source_runs s JOIN runs r ON r.id = s.run_id
           WHERE s.source = ? ORDER BY s.run_id""", (source,)).fetchall()
    latest = runs[-1]
    if latest["status"] != "suspect":
        raise SystemExit(f"{source}'s latest run is '{latest['status']}', not 'suspect': nothing to accept.")
    # A run is only suspect when an earlier ok run exists to compare with.
    last_ok = [r for r in runs if r["status"] == "ok"][-1]
    drop_began = next(r["started"] for r in runs
                      if r["status"] == "suspect" and r["run_id"] > last_ok["run_id"])
    # Runs that fetched the feed successfully. A suspect run did fetch it; it
    # was only held back from closing anything. Failed runs saw nothing.
    fetched = [r["started"] for r in runs if r["status"] in ("ok", "suspect")]

    counts = {"closed": 0, "out of scope": 0, "missed once": 0, "on latest run": 0}
    for job in db.execute("SELECT id, last_seen FROM jobs WHERE source=? AND closed_at IS NULL",
                          (source,)).fetchall():
        missed = [s for s in fetched if s > job["last_seen"]]
        if out_of_scope and last_ok["started"] <= job["last_seen"] < drop_began:
            # Seen on the last good run, never again once the drop began.
            db.execute("UPDATE jobs SET closed_at=?, close_reason='out of scope' WHERE id=?",
                       (missed[0], job["id"]))
            counts["out of scope"] += 1
        elif len(missed) >= 2:
            db.execute("UPDATE jobs SET closed_at=? WHERE id=?", (missed[0], job["id"]))
            counts["closed"] += 1
        elif missed:
            counts["missed once"] += 1      # the next normal run decides
        else:
            counts["on latest run"] += 1

    note = (f"{latest['error']}; accepted {date.today()} ({counts['closed']} closed, "
            f"{counts['out of scope']} out of scope): {reason}")
    db.execute("UPDATE source_runs SET status='ok', error=? WHERE run_id=? AND source=?",
               (note, latest["run_id"], source))
    return {"counts": counts, "last_ok": last_ok, "latest": latest, "drop_began": drop_began}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", help="source name, or a unique part of it")
    ap.add_argument("--reason", default="", help="why the drop is real (saved in the health log)")
    ap.add_argument("--out-of-scope", action="store_true",
                    help="the drop is because the source's search was narrowed")
    ap.add_argument("--dry-run", action="store_true", help="show what would change, save nothing")
    args = ap.parse_args()
    if not args.dry_run and not args.reason:
        ap.error("--reason is required (it is saved in the health log)")

    db = store.connect(DB_PATH)
    names = [r["source"] for r in db.execute("SELECT DISTINCT source FROM source_runs")]
    matches = [n for n in names if n == args.source] or \
              [n for n in names if args.source.lower() in n.lower()]
    if len(matches) != 1:
        raise SystemExit(f"'{args.source}' matches {len(matches)} sources: {', '.join(matches) or 'none'}")
    source = matches[0]

    r = accept(db, source, args.reason or "(dry run)", args.out_of_scope)
    c = r["counts"]
    print(f"{source}: latest run listed {r['latest']['n_listed']}; last good run "
          f"({r['last_ok']['started'][:10]}) listed {r['last_ok']['n_listed']}. "
          f"Drop began {r['drop_began'][:10]}.")
    print(f"  closed, dated from the first run that missed them: {c['closed']:6}")
    print(f"  out of scope (dropped out when the search changed):  {c['out of scope']:6}")
    print(f"  still open, seen on the latest run:                  {c['on latest run']:6}")
    print(f"  still open, missed only once (next run decides):     {c['missed once']:6}")
    print(f"  New comparison point for the next run: {r['latest']['n_listed']}")
    if args.dry_run:
        db.rollback()
        print("Dry run: nothing saved.")
    else:
        db.commit()
        print("Saved.")


if __name__ == "__main__":
    main()
