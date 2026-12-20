"""Which adverts count as relevant: region and title rules."""
import unittest

from jobwatch import filters


class Region(unittest.TestCase):
    def test_uk_city(self):
        self.assertTrue(filters.in_region("London, United Kingdom"))
        self.assertTrue(filters.in_region("Cambridge, UK"))

    def test_us_cambridge_is_not_uk(self):
        self.assertFalse(filters.in_region("Cambridge, MA"))
        self.assertFalse(filters.in_region("Cambridge, Massachusetts, United States"))

    def test_new_south_wales_is_not_wales(self):
        self.assertFalse(filters.in_region("Sydney, New South Wales, Australia"))

    def test_any_one_of_several_locations(self):
        self.assertTrue(filters.in_region("Boston, MA, USA | Basel, Switzerland"))
        self.assertTrue(filters.in_region("Cambridge, MA USA; London, UK"))

    def test_switzerland_and_singapore(self):
        self.assertTrue(filters.in_region("Basel, Switzerland"))
        self.assertTrue(filters.in_region("Singapore"))

    def test_elsewhere(self):
        self.assertFalse(filters.in_region("Tokyo, Japan"))
        self.assertFalse(filters.in_region(""))
        self.assertFalse(filters.in_region(None))


class Place(unittest.TestCase):
    def test_one_country(self):
        self.assertTrue(filters.in_place("Basel, Switzerland", "switzerland"))
        self.assertFalse(filters.in_place("Basel, Switzerland", "uk"))
        self.assertTrue(filters.in_place("Kaiseraugst, CH", "switzerland"))

    def test_us_part_is_skipped(self):
        self.assertFalse(filters.in_place("Cambridge, MA, USA", "uk"))


class Keywords(unittest.TestCase):
    def test_matching_titles(self):
        for title in ("Lab Automation Engineer", "Senior Automation Scientist",
                      "Medicinal Chemist", "Field Application Scientist"):
            with self.subTest(title=title):
                self.assertTrue(filters.keyword_match(title))

    def test_unrelated_titles(self):
        for title in ("Account Executive", "Office Manager", ""):
            with self.subTest(title=title):
                self.assertFalse(filters.keyword_match(title))

    def test_relevant_needs_both(self):
        self.assertTrue(filters.is_relevant("Automation Scientist", "Basel, Switzerland"))
        self.assertFalse(filters.is_relevant("Automation Scientist", "Tokyo, Japan"))
        self.assertFalse(filters.is_relevant("Account Executive", "London, UK"))

    def test_multi_location_placeholder(self):
        self.assertTrue(filters.MULTI_LOCATION.match("3 Locations"))
        self.assertFalse(filters.MULTI_LOCATION.match("London"))


if __name__ == "__main__":
    unittest.main()
