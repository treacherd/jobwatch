"""Linking one job's listings on two sources by reference number, never by
title alone."""
import unittest

from jobwatch import link, store
from tests.helpers import listing, temp_db


class Link(unittest.TestCase):
    def setUp(self):
        self.db, self.tmp = temp_db()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def add(self, source, ext_id, title="Automation Scientist", now="2026-01-01T17:00:00Z"):
        job_id, _ = store.upsert_job(self.db, source, listing(ext_id, title), True, now)
        return job_id

    def key(self, job_id):
        return self.db.execute("SELECT job_key FROM jobs WHERE id=?", (job_id,)).fetchone()[0]

    def test_new_listing_is_its_own_job(self):
        a = self.add("Old", "x")
        self.assertEqual(self.key(a), a)

    def test_old_ref_from_workday_path(self):
        self.assertEqual(link.old_ref("/job/Basel/Automation-Scientist_R-123456"), "123456")
        self.assertEqual(link.old_ref("/job/Basel/Automation-Scientist_R-123456-1"), "123456")

    def test_same_reference_number_is_linked(self):
        old = self.add("Old", "/job/Basel/Automation-Scientist_R-123456")
        self.db.execute("UPDATE jobs SET closed_at='2026-01-02T17:00:00Z' WHERE id=?", (old,))
        new = self.add("New", "R-123456", now="2026-01-03T17:00:00Z")
        counts = link.link(self.db, "Old", "New")
        self.assertEqual(counts["jobs found on both"], 1)
        self.assertEqual(self.key(new), old)                # the earlier listing's number
        self.assertEqual(counts["open on both at once"], 0)
        jobs = self.db.execute("SELECT COUNT(DISTINCT job_key) FROM jobs").fetchone()[0]
        self.assertEqual(jobs, 1)

    def test_same_title_different_number_is_not_linked(self):
        old = self.add("Old", "/job/Basel/Automation-Scientist_R-111111")
        new = self.add("New", "R-222222")
        counts = link.link(self.db, "Old", "New")
        self.assertEqual(counts["jobs found on both"], 0)
        self.assertNotEqual(self.key(new), self.key(old))


if __name__ == "__main__":
    unittest.main()
