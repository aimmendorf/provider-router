import unittest

from capacity import snapshot


class Capacity(unittest.TestCase):
    def test_separate_groups_partial_data_no_secrets(self):
        codex = {
            "windows": [
                {
                    "label": "Session",
                    "used_percent": 93,
                    "resets_at": "2026-12-15T06:33:22+00:00",
                }
            ]
        }
        groups = [
            {
                "name": name,
                "private": "not for logs",
                "buckets": [
                    {
                        "window": "weekly",
                        "remaining_fraction": n,
                        "reset_time": "2026-12-19T00:00:00Z",
                    }
                ],
            }
            for name, n in [("A", 0.4), ("B", 0.2)]
        ]
        rows = snapshot(codex, {"command": {"data": {"groups": groups}}})
        self.assertEqual([row["5h"] for row in rows], [7, None, None])
        self.assertEqual([row["weekly"] for row in rows], [None, 40, 20])
        self.assertNotIn("private", str(rows))
        self.assertEqual(rows[0]["5h_reset"], codex["windows"][0]["resets_at"])

    def test_invalid_or_duplicate_not_available(self):
        for values in [[-1], [101], [True], [0, 8]]:
            rows = snapshot(
                {"windows": [{"label": "Weekly", "used_percent": v} for v in values]},
                {},
            )
            self.assertIsNone(rows[0]["weekly"])

    def test_full_window_without_timer(self):
        from capacity import complete

        row = {
            "pool": "A",
            "weekly": 43,
            "weekly_reset": "2027-01-01T00:00:00+00:00",
            "5h": 100,
            "5h_reset": None,
        }
        self.assertTrue(complete([row, dict(row, pool="B")]))
        weekly = dict(row, pool="openai-codex", **{"5h": None})
        self.assertTrue(complete([row, weekly]))
        self.assertFalse(complete([row, dict(weekly, pool="agy:B")]))
        self.assertFalse(complete([row, dict(weekly, weekly_reset=None)]))
        for missing in [
            dict(row, pool="B", **{"5h": 99}),
            dict(row, pool="B", weekly=None),
            row,
        ]:
            self.assertFalse(complete([row, missing]))
        self.assertFalse(complete([row]))

    def test_unrounded_limits_and_bad_shapes(self):
        from capacity import complete

        for invalid in [None, True, 1.4, "unexpected"]:
            self.assertFalse(
                complete(snapshot({"windows": invalid}, {"command": invalid}))
            )
        item = {
            "name": "route",
            "buckets": [{"window": "weekly", "remaining_fraction": 0.999999}],
        }
        rows = snapshot({}, {"command": {"data": {"groups": [item]}}})
        self.assertLess(rows[-1]["weekly"], 100)
