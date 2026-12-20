"""An advert's life across runs: new, seen, closed only after two misses,
reopened; and a source that suddenly lists far fewer is not trusted."""
import unittest

from jobwatch import run
from tests.helpers import FakeSource, listing, temp_db


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.db, self.tmp = temp_db()
        self.feed = FakeSource()
        self.src = {"name": "Example Co", "ats": self.feed.ats, "slug": "example"}
        self.day = 0

    def tearDown(self):
        self.feed.remove()
        self.db.close()
        self.tmp.cleanup()

    def run_once(self):
        self.day += 1
        started = f"2026-01-{self.day:02d}T17:00:00Z"
        run_id = self.db.execute("INSERT INTO runs (started) VALUES (?)", (started,)).lastrowid
        self.db.commit()   # as run.main does: a failing source rolls back only its own work
        result = run.run_source(self.db, self.src, run_id, started, fetch_details=False)
        self.db.commit()
        return result

    def job(self, ext_id):
        return self.db.execute("SELECT * FROM jobs WHERE ext_id=?", (ext_id,)).fetchone()

    def test_new_then_seen(self):
        self.feed.adverts = [listing("1"), listing("2")]
        self.assertEqual(self.run_once()["n_new"], 2)
        self.assertEqual(self.run_once()["n_new"], 0)
        self.assertEqual(self.job("1")["relevant"], 1)

    def test_closed_only_after_two_misses(self):
        self.feed.adverts = [listing(str(i)) for i in range(5)]
        self.run_once()
        self.feed.adverts = self.feed.adverts[1:]          # advert 0 comes down
        first_miss = self.run_once()
        self.assertEqual(first_miss["n_closed"], 0)       # one miss: still open
        self.assertIsNone(self.job("0")["closed_at"])
        self.assertEqual(self.run_once()["n_closed"], 1)  # second miss: closed
        # dated at the first run that missed it, the closest to when it came down
        self.assertEqual(self.job("0")["closed_at"], "2026-01-02T17:00:00Z")

    def test_failed_run_does_not_count_as_a_miss(self):
        self.feed.adverts = [listing(str(i)) for i in range(5)]
        self.run_once()
        self.feed.fail = True
        self.assertEqual(self.run_once()["status"], "error")
        self.feed.fail = False
        self.feed.adverts = self.feed.adverts[1:]
        self.assertEqual(self.run_once()["n_closed"], 0)  # only one successful miss so far
        self.assertIsNone(self.job("0")["closed_at"])

    def test_reopened(self):
        self.feed.adverts = [listing(str(i)) for i in range(5)]
        self.run_once()
        back = self.feed.adverts
        self.feed.adverts = back[1:]
        self.run_once()
        self.run_once()
        self.assertIsNotNone(self.job("0")["closed_at"])
        self.feed.adverts = back
        self.run_once()
        self.assertIsNone(self.job("0")["closed_at"])
        self.assertEqual(self.job("0")["times_reopened"], 1)

    def test_sudden_drop_is_suspect_and_closes_nothing(self):
        self.feed.adverts = [listing(str(i)) for i in range(30)]
        self.run_once()
        self.feed.adverts = self.feed.adverts[:3]          # 90% gone at once
        for _ in range(3):
            result = self.run_once()
            self.assertEqual(result["status"], "suspect")
            self.assertEqual(result["n_closed"], 0)
        open_now = self.db.execute("SELECT COUNT(*) FROM jobs WHERE closed_at IS NULL").fetchone()[0]
        self.assertEqual(open_now, 30)

    def test_empty_feed_is_suspect(self):
        self.feed.adverts = [listing(str(i)) for i in range(5)]
        self.run_once()
        self.feed.adverts = []
        self.assertEqual(self.run_once()["status"], "suspect")

    def test_placeholder_location_keeps_the_real_one(self):
        self.feed.adverts = [listing("1", location="Basel, Switzerland")]
        self.run_once()
        self.feed.adverts = [listing("1", location="3 Locations")]
        self.run_once()
        self.assertEqual(self.job("1")["location"], "Basel, Switzerland")
        self.assertEqual(self.job("1")["relevant"], 1)


if __name__ == "__main__":
    unittest.main()
