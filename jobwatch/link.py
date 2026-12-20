"""Link listings of the same job under two sources, so it counts as one job.

When a company moves from one source to another (from Workday to its own
careers site on 2026-12-02, for example), its open adverts are saved again
under the new source and the old rows are marked out of scope. Both rows are
the same job. This gives them the same job number (jobs.job_key, the id of
the job's first listing; see store.JOB_KEY), so that
  * SELECT COUNT(DISTINCT job_key) FROM jobs  counts individual jobs, and
  * trends counts each job once and dates it from its first listing.

Listings are matched only on the company's own reference number (its
requisition ID), never on title alone:
  * old source: the end of the Workday advert path, e.g. ..._R-01373419 or
    ..._REQ-10091944-1 (a short -1/-2 suffix is dropped);
  * new source: the advert's own ID (--ref id, the default: Thermo Fisher,
    GSK, Roche, Novartis, Danaher), or with --ref page the "Job ID" printed
    on the advert page (AstraZeneca, Unilever, Sanofi, whose careers sites
    number adverts differently). Only pages of open adverts whose title also
    appears on the old source are opened, spaced like a normal run. The
    number read is kept in raw.data as "job_ref", so a page is opened once
    (also on a dry run).
Only digits are compared. Every row keeps its own dates and status; only
job_key changes. Running it again is safe.

Usage (from the project folder):
    python3 -m jobwatch.link "GSK" "GSK (careers site)" --dry-run
    python3 -m jobwatch.link "AstraZeneca" "AstraZeneca (careers site)" --ref page
"""
from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict

from . import store
from .adapters import FetchError, _get_html
from .run import DB_PATH

_JOB_ID = (re.compile(r'"Job ID","value":"([^"]+)"'),
           re.compile(r"Job ID\s*:?\s*(?:<[^>]+>\s*)*([A-Z]*-?\d{5,})"))


def _digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def old_ref(ext_id: str) -> str:
    """Reference number from a Workday path: the part after the last '_',
    without a short '-1' style suffix."""
    return _digits(re.sub(r"-\d{1,2}$", "", ext_id.rsplit("_", 1)[-1]))


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (t or "").lower())


def page_ref(db, row) -> tuple[str, str]:
    """('R-265826', 'cached' | 'read' | 'gone' | 'none') for one advert page."""
    raw = db.execute("SELECT data FROM raw WHERE job_id=?", (row["id"],)).fetchone()
    data = json.loads(raw["data"]) if raw else {}
    if data.get("job_ref"):
        return data["job_ref"], "cached"
    try:
        html = _get_html(row["url"])
    except FetchError as e:
        return "", "gone" if getattr(e, "status", None) in (404, 410) else "none"
    for rx in _JOB_ID:
        m = rx.search(html)
        if m:
            data["job_ref"] = m.group(1).strip()
            if raw:
                db.execute("UPDATE raw SET data=? WHERE job_id=?",
                           (json.dumps(data, ensure_ascii=False), row["id"]))
            else:
                db.execute("INSERT INTO raw (job_id, data) VALUES (?, ?)",
                           (row["id"], json.dumps(data, ensure_ascii=False)))
            db.commit()   # keep what was read, even on a dry run (see above)
            return data["job_ref"], "read"
    return "", "none"


def link(db, old: str, new: str, ref: str = "id") -> dict:
    olds = db.execute("SELECT id, job_key, ext_id, title, first_seen, closed_at, close_reason "
                      "FROM jobs WHERE source=?", (old,)).fetchall()
    news = db.execute("SELECT id, job_key, ext_id, title, url, first_seen, closed_at "
                      "FROM jobs WHERE source=?", (new,)).fetchall()
    c = defaultdict(int)
    c["old listings"], c["new listings"] = len(olds), len(news)

    old_by_ref = defaultdict(list)
    for r in olds:
        if old_ref(r["ext_id"]):
            old_by_ref[old_ref(r["ext_id"])].append(r)

    new_by_ref = defaultdict(list)
    if ref == "id":
        for r in news:
            new_by_ref[_digits(r["ext_id"])].append(r)
    else:
        titles = {_norm_title(r["title"]) for r in olds}
        todo = [r for r in news if r["closed_at"] is None and _norm_title(r["title"]) in titles]
        print(f"  {len(todo)} open adverts share a title with the old source; reading their Job ID "
              f"(about {len(todo) * 2 // 60 + 1} min if none are cached)", flush=True)
        for i, r in enumerate(todo, 1):
            number, how = page_ref(db, r)
            c[f"pages: {how}"] += 1
            if number:
                new_by_ref[_digits(number)].append(r)
            if i % 100 == 0:
                print(f"  ... {i}/{len(todo)}", flush=True)

    groups = [(old_by_ref[k], new_by_ref[k]) for k in new_by_ref if k and k in old_by_ref]
    for o, n in groups:
        c["jobs found on both"] += 1
        c["old listings matched"] += len(o)
        c["new listings matched"] += len(n)
        if len(o) > 1 or len(n) > 1:
            c["jobs with several listings on one side"] += 1
        first_new = min(r["first_seen"] for r in n)
        if any(r["closed_at"] is None or r["closed_at"] > first_new for r in o):
            c["open on both at once"] += 1
        keys = {r["job_key"] for r in o + n}
        key = min(keys)
        if len(keys) > 1:
            q = ",".join("?" * len(keys))
            cur = db.execute(f"UPDATE jobs SET job_key=? WHERE job_key IN ({q}) AND job_key != ?",
                             (key, *keys, key))
            c["listings given an earlier job number"] += cur.rowcount
    matched = {r["id"] for o, _ in groups for r in o}
    c["old out-of-scope listings not found on the new source"] = sum(
        1 for r in olds if r["close_reason"] == "out of scope" and r["id"] not in matched)
    return c


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("old", help="the source the job was listed on first")
    ap.add_argument("new", help="the source it moved to")
    ap.add_argument("--ref", choices=("id", "page"), default="id",
                    help="where the new source's reference number is: the advert's ID, or its page")
    ap.add_argument("--dry-run", action="store_true", help="show what would change, link nothing")
    args = ap.parse_args()

    db = store.connect(DB_PATH)
    names = {r["source"] for r in db.execute("SELECT DISTINCT source FROM jobs")}
    for name in (args.old, args.new):
        if name not in names:
            raise SystemExit(f"no source called '{name}'")
    print(f"{args.old}  ->  {args.new}  (reference number from the {'advert ID' if args.ref == 'id' else 'advert page'})")
    c = link(db, args.old, args.new, args.ref)
    for k, v in c.items():
        print(f"  {k:55} {v:6}")
    if args.dry_run:
        db.rollback()
        print("Dry run: nothing linked.")
    else:
        db.commit()
        print("Saved.")


if __name__ == "__main__":
    main()
