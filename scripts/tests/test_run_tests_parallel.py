#!/usr/bin/env python3
"""Runner paralelo: fatiamento de shards, ordem LPT e leitura da contagem."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run_tests_parallel as rtp


class BuildShardsTests(unittest.TestCase):
    def test_unit_split_by_class_others_by_module(self):
        ids = [
            "tests.test_sk_unit.AndroidQaTests.test_a",
            "tests.test_sk_unit.AndroidQaTests.test_b",
            "tests.test_sk_unit.MergeTests.test_c",
            "tests.test_sk_quota.QuotaTests.test_d",
            "tests.test_sk_quota.OtherTests.test_e",
        ]
        shards = rtp.build_shards(ids)
        by_name = {s.name: s for s in shards}
        self.assertEqual(
            set(by_name),
            {
                "tests.test_sk_unit.AndroidQaTests",
                "tests.test_sk_unit.MergeTests",
                "tests.test_sk_quota",
            },
        )
        self.assertEqual(len(by_name["tests.test_sk_unit.AndroidQaTests"].test_ids), 2)
        self.assertEqual(len(by_name["tests.test_sk_quota"].test_ids), 2)

    def test_lpt_order_uses_durations_then_count(self):
        ids = [
            "tests.test_sk_unit.AaaTests.test_a",
            "tests.test_sk_doctor.EnvTests.test_b",
            "tests.test_sk_doctor.EnvTests.test_c",
        ]
        shards = rtp.build_shards(
            ids, {"tests.test_sk_doctor": 300.0, "tests.test_sk_unit.AaaTests": 10.0}
        )
        self.assertEqual(shards[0].name, "tests.test_sk_doctor")
        self.assertEqual(shards[1].name, "tests.test_sk_unit.AaaTests")

        shards = rtp.build_shards(ids)
        self.assertEqual(shards[0].name, "tests.test_sk_doctor")  # 2 testes > 1


class ParseRanTests(unittest.TestCase):
    def test_extracts_count(self):
        self.assertEqual(rtp.parse_ran("...\nRan 42 tests in 3.1s\n\nOK\n"), 42)
        self.assertEqual(rtp.parse_ran(".\nRan 1 test in 0.682s\n\nOK\n"), 1)

    def test_missing_line_returns_none(self):
        self.assertIsNone(rtp.parse_ran("sem contagem aqui\n"))


class SelectIdsTests(unittest.TestCase):
    IDS = [
        "tests.test_sk_unit.MergeTests.test_a",
        "tests.test_sk_unit.MergeTests.test_b",
        "tests.test_sk_quota.QuotaTests.test_c",
    ]

    def test_select_by_module_and_class(self):
        self.assertEqual(len(rtp.select_ids(self.IDS, ["tests.test_sk_unit"])), 2)
        self.assertEqual(
            len(rtp.select_ids(self.IDS, ["tests.test_sk_unit.MergeTests"])), 2
        )
        self.assertEqual(len(rtp.select_ids(self.IDS, [])), 3)

    def test_unknown_target_fails(self):
        with self.assertRaises(SystemExit):
            rtp.select_ids(self.IDS, ["tests.test_inexistente"])


if __name__ == "__main__":
    unittest.main()
