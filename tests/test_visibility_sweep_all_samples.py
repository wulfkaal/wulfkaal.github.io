import unittest
from unittest.mock import patch

from tools import visibility_sweep


REAL_SLO = {
    "shard": {"p95_fail_above": 350},
    "bulk": {"p95_fail_above": 1500, "p95_warn_above": 1000},
    "page": {"p95_fail_above": 1000},
    "api": {"p95_fail_above": 1000},
}


class TestVisibilitySweepAllSamples(unittest.TestCase):
    def test_probe_fails_if_early_sample_fails_and_last_passes(self):
        responses = [
            {
                "status": 503,
                "content_type": "application/json",
                "body": b"{}",
                "ms": 25.0,
                "error": "upstream unavailable",
            },
            {
                "status": 200,
                "content_type": "application/json",
                "body": b'{"ok": true}',
                "ms": 15.0,
                "error": None,
            },
            {
                "status": 200,
                "content_type": "application/json",
                "body": b'{"ok": true}',
                "ms": 14.0,
                "error": None,
            },
            {
                "status": 200,
                "content_type": "application/json",
                "body": b'{"ok": true}',
                "ms": 13.0,
                "error": None,
            },
            {
                "status": 200,
                "content_type": "application/json",
                "body": b'{"ok": true}',
                "ms": 12.0,
                "error": None,
            },
        ]
        entry = {
            "id": "stub-per-sample",
            "url": "https://example.invalid/health",
            "status": 200,
            "content_type": "application/json",
            "parse": "json",
            "require_keys": ["ok"],
            "class": "shard",
            "samples": 5,
        }
        defaults = {"timeout_seconds": 5, "samples": 5, "user_agent": "kaal-test"}
        bodies = {}
        with patch.object(visibility_sweep, "fetch", side_effect=responses):
            result = visibility_sweep.probe(entry, defaults, REAL_SLO, "GET", bodies)
        if "passed" in result:
            self.assertFalse(result["passed"])
        elif "ok" in result:
            self.assertFalse(result["ok"])
        self.assertTrue(len(result["failures"]) >= 1)
        self.assertTrue(any("sample 1/5" in f and "503" in f for f in result["failures"]))

    def test_shard_latency_350ms_passes_and_500ms_fails(self):
        entry = {
            "id": "stub-shard-slo",
            "url": "https://example.invalid/shard.json",
            "status": 200,
            "content_type": "application/json",
            "parse": "json",
            "require_keys": ["ok"],
            "class": "shard",
            "samples": 5,
        }
        defaults = {"timeout_seconds": 5, "samples": 5, "user_agent": "kaal-test"}

        ok_responses = [
            {"status": 200, "content_type": "application/json", "body": b'{"ok": true}', "ms": 350.0, "error": None}
            for _ in range(5)
        ]
        with patch.object(visibility_sweep, "fetch", side_effect=ok_responses):
            ok_res = visibility_sweep.probe(entry, defaults, REAL_SLO, "GET", {})
        self.assertEqual(ok_res["failures"], [])

        slow_responses = [
            {"status": 200, "content_type": "application/json", "body": b'{"ok": true}', "ms": 500.0, "error": None}
            for _ in range(5)
        ]
        with patch.object(visibility_sweep, "fetch", side_effect=slow_responses):
            slow_res = visibility_sweep.probe(entry, defaults, REAL_SLO, "GET", {})
        self.assertTrue(any("p95" in f and "350" in f for f in slow_res["failures"]), slow_res["failures"])

    def test_unknown_slo_class_fails_closed(self):
        entry = {
            "id": "stub-unknown-class",
            "url": "https://example.invalid/unknown.json",
            "status": 200,
            "content_type": "application/json",
            "parse": "json",
            "class": "unknown_class",
            "samples": 1,
        }
        defaults = {"timeout_seconds": 5, "samples": 1, "user_agent": "kaal-test"}
        responses = [
            {"status": 200, "content_type": "application/json", "body": b'{"ok": true}', "ms": 10.0, "error": None}
        ]
        with patch.object(visibility_sweep, "fetch", side_effect=responses):
            res = visibility_sweep.probe(entry, defaults, REAL_SLO, "GET", {})
        self.assertTrue(any("slo" in f.lower() or "class" in f.lower() for f in res["failures"]), res["failures"])


if __name__ == "__main__":
    unittest.main()
