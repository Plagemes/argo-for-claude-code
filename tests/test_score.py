import math
import unittest
from datetime import timedelta

from lib import score
from tests.helpers import NOW, load_cfg, make_repo


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()

    def comp(self, repo=None, velocity=None):
        return score.components(repo or make_repo(), velocity, self.cfg, NOW)

    def test_stars_component(self):
        self.assertAlmostEqual(self.comp(make_repo(stars=0))["stars"], 0.0)
        self.assertAlmostEqual(self.comp(make_repo(stars=999))["stars"], math.log10(1000) / 5, places=3)
        self.assertEqual(self.comp(make_repo(stars=10_000_000))["stars"], 1.0)
        self.assertEqual(self.comp(make_repo(stars=None))["stars"], 0.0)

    def test_velocity_component(self):
        self.assertEqual(self.comp(velocity=None)["velocity"], 0.5)
        self.assertEqual(self.comp(velocity=10)["velocity"], 0.5)
        self.assertEqual(self.comp(velocity=40)["velocity"], 1.0)
        self.assertEqual(self.comp(velocity=0)["velocity"], 0.0)

    def test_recency_component(self):
        def at(days):
            return self.comp(make_repo(pushed_at=(NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")))["recency"]
        self.assertEqual(at(0), 1.0)
        self.assertEqual(at(30), 1.0)
        self.assertAlmostEqual(at(105), 0.5, places=2)   # halfway between 30 and 180
        self.assertEqual(at(180), 0.0)
        self.assertEqual(at(400), 0.0)
        self.assertEqual(self.comp(make_repo(pushed_at=None))["recency"], 0.0)

    def test_license_component(self):
        self.assertEqual(self.comp(make_repo(license="MIT"))["license"], 1.0)
        self.assertEqual(self.comp(make_repo(license="GPL-3.0"))["license"], 0.3)
        self.assertEqual(self.comp(make_repo(license=None))["license"], 0.0)

    def test_prescore_range_and_value(self):
        top = make_repo(stars=10**6, license="MIT", pushed_at=NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(score.prescore(top, 100, self.cfg, NOW), 10.0)
        worst = make_repo(stars=0, license=None, pushed_at=None)
        self.assertEqual(score.prescore(worst, 0, self.cfg, NOW), 0.0)
        repo = make_repo(stars=1000, pushed_at=(NOW - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        w = self.cfg["weights"]
        expected = 10 * (w["stars"] * 0.6 + w["velocity"] * 0.5 + w["recency"] * 1.0 + w["license"] * 1.0)
        self.assertEqual(score.prescore(repo, None, self.cfg, NOW), round(expected, 2))

    def test_final_score_mix(self):
        self.assertEqual(score.final_score(8.0, 5.0, self.cfg), round(8 * 0.6 + 5 * 0.4, 2))
        self.assertEqual(score.final_score(8.0, None, self.cfg), 8.0)
        self.assertEqual(score.final_score(10, 10, self.cfg), 10.0)

    def test_missing_fields_do_not_raise(self):
        score.prescore({"full_name": "a/b"}, None, self.cfg, NOW)


if __name__ == "__main__":
    unittest.main()
