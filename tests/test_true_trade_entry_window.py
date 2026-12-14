"""Synthetic, offline checks for the opt-in technical entry-window review.

These are separate time-window findings, never trading/account approval. No
archived study is recomputed, and the original reconstruction stays untouched.
"""
import copy
import datetime as dt
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from _load import ROOT

sys.path.insert(0, str(Path(ROOT) / "trader-backtest"))
from common import Clock, calendar_2024_2027, iso, read, stamp
from engine import cost_scenarios
import true_trade_entry_window as review
from true_trade_execution import reconstruct as legacy_reconstruct


CLOCK = Clock(calendar_2024_2027())
CFG = read(Path(ROOT) / "trader-backtest/true-trade-config.json")
IDEAL = cost_scenarios(CFG)["IDEAL"]
SCRIPT = Path(ROOT) / "trader-backtest/true_trade_entry_window.py"


def technical(entry="2026-06-02T13:32:00Z", **updates):
    result = {
        "id": "SYNTHETIC/DEMO/2026-06-02", "ticker": "DEMO",
        "session": "2026-06-02", "strategy": "BREAKOUT",
        "status": "TRUE_TRADE", "true_trade": True,
        "entry_time": entry, "entry_mid": 100,
        "trigger_time": "2026-06-02T13:32:00Z",
        "stop_initial": 95, "ambiguity_flags": ["SYNTHETIC_TEST_ONLY"],
    }
    result.update(updates)
    return result


def native_case():
    """Small independent equivalent of the existing native entry/target test."""
    at = stamp("2026-11-09T14:40:00Z")
    end = at + dt.timedelta(minutes=5)
    row = dict(o=105, h=130, l=104, c=115, v=1000,
               _start=at, _end=end, _available=end,
               start=iso(at), end=iso(end), available_at=iso(end), interval="5m")
    plan = dict(id="BREAKOUT/DEMO/2026-11-09", strategy="BREAKOUT",
                ticker="DEMO", symbol="DEMO", session="2026-11-09",
                setup_date="2026-11-06", setup_known_at="2026-11-06T21:00:00Z",
                trigger_type="ORH_5m", trigger_time=iso(at),
                stop_initial=95, stop_known_at=iso(at), side="long")
    return plan, [row]


class EntryWindowReviewTests(unittest.TestCase):
    def checked(self, result=None, config=None):
        return review.review_entry_window(technical() if result is None else result,
                                          config, enabled=True)

    def assert_no_full_approval(self, result):
        self.assertEqual(result["full_trading_approval"],
                         {"checked": False, "status": "NOT_CHECKED"})

    def test_disabled_default_preserves_legacy_result_and_does_not_check(self):
        original = technical()
        saved = copy.deepcopy(original)
        with patch.object(review.RISK, "window_check", side_effect=AssertionError("must not run")):
            output = review.review_entry_window(original)
        self.assertEqual(output["technical_reconstruction"], saved)
        self.assertEqual(original, saved)
        self.assertEqual(output["entry_window"]["status"], "NOT_CHECKED")
        self.assertFalse(output["entry_window"]["enabled"])
        self.assertFalse(output["entry_window"]["checked"])
        self.assert_no_full_approval(output)

    def test_result_is_deep_copied(self):
        original = technical()
        output = self.checked(original)
        output["technical_reconstruction"]["ambiguity_flags"].append("CHANGED_COPY")
        self.assertEqual(original["ambiguity_flags"], ["SYNTHETIC_TEST_ONLY"])

    def test_defaults_are_native_risk_defaults_without_mutation(self):
        saved = copy.deepcopy(review.RISK.DEFAULTS)
        output = self.checked()
        self.assertEqual(output["entry_window"]["effective_config"],
                         {key: saved[key] for key in ("no_entries_before", "no_entries_after")})
        self.assertEqual(review.RISK.DEFAULTS, saved)

    def test_native_earliest_boundary_is_inclusive(self):
        output = self.checked(technical("2026-06-02T13:45:00Z"))
        self.assertEqual(output["entry_window"]["status"], "PASSED")
        self.assertTrue(output["entry_window"]["checked"])
        self.assertEqual(output["entry_window"]["reasons"], [])
        self.assert_no_full_approval(output)

    def test_before_native_earliest_boundary_is_blocked(self):
        output = self.checked(technical("2026-06-02T13:44:59Z"))
        self.assertEqual(output["entry_window"]["status"], "BLOCKED")
        self.assertTrue(any("09:45" in reason for reason in output["entry_window"]["reasons"]))
        self.assertEqual(output["technical_reconstruction"]["status"], "TRUE_TRADE")

    def test_native_latest_boundary_is_inclusive(self):
        output = self.checked(technical("2026-06-02T19:30:00Z"))
        self.assertEqual(output["entry_window"]["status"], "PASSED")

    def test_native_latest_boundary_preserves_minute_precision(self):
        output = self.checked(technical("2026-06-02T19:30:59Z"))
        self.assertEqual(output["entry_window"]["status"], "PASSED")
        self.assertTrue(output["entry_window"]["entry_time_new_york"].startswith("2026-06-02T15:30:59"))

    def test_after_native_latest_minute_is_blocked(self):
        output = self.checked(technical("2026-06-02T19:31:00Z"))
        self.assertEqual(output["entry_window"]["status"], "BLOCKED")
        self.assertTrue(any("15:30" in reason for reason in output["entry_window"]["reasons"]))

    def test_missing_entry_is_not_checked_and_never_uses_trigger(self):
        original = technical()
        del original["entry_time"]
        with patch.object(review.RISK, "window_check", side_effect=AssertionError("no entry")):
            output = self.checked(original)
        self.assertEqual(output["entry_window"]["status"], "NOT_CHECKED")
        self.assertFalse(output["entry_window"]["checked"])
        self.assertIn("NO_TECHNICAL_ENTRY", output["entry_window"]["reasons"])
        self.assertIsNone(output["entry_window"]["entry_time_utc"])
        self.assert_no_full_approval(output)

    def test_null_entry_is_not_checked(self):
        output = self.checked(technical(None))
        self.assertEqual(output["entry_window"]["status"], "NOT_CHECKED")
        self.assertIn("NO_TECHNICAL_ENTRY", output["entry_window"]["reasons"])

    def test_entry_not_earlier_trigger_is_review_clock(self):
        original = technical("2026-06-02T13:45:00Z", trigger_time="2026-06-02T13:32:00Z")
        output = self.checked(original)
        self.assertEqual(output["entry_window"]["status"], "PASSED")
        self.assertEqual(stamp(output["entry_window"]["entry_time_utc"]), stamp(original["entry_time"]))

    def test_failed_exit_still_has_a_reviewable_technical_entry(self):
        original = technical(status="INSUFFICIENT_EXIT_DATA", true_trade=False)
        output = self.checked(original)
        self.assertTrue(output["entry_window"]["checked"])
        self.assertEqual(output["entry_window"]["status"], "BLOCKED")
        self.assertEqual(output["technical_reconstruction"], original)

    def test_explicit_override_is_used_and_input_not_mutated(self):
        config = {"no_entries_before": "09:30", "no_entries_after": "15:45"}
        saved = copy.deepcopy(config)
        output = self.checked(config=config)
        self.assertEqual(output["entry_window"]["status"], "PASSED")
        self.assertEqual(output["entry_window"]["effective_config"], saved)
        self.assertEqual(config, saved)

    def test_partial_override_keeps_other_native_default(self):
        output = self.checked(config={"no_entries_before": "09:30"})
        self.assertEqual(output["entry_window"]["effective_config"]["no_entries_after"], "15:30")
        self.assertEqual(output["entry_window"]["status"], "PASSED")

    def test_explicit_none_disables_only_lower_bound(self):
        output = self.checked(config={"no_entries_before": None})
        self.assertEqual(output["entry_window"]["status"], "PASSED")
        self.assertIsNone(output["entry_window"]["effective_config"]["no_entries_before"])
        self.assertFalse(output["entry_window"]["window_disabled"])
        after = self.checked(technical("2026-06-02T19:31:00Z"), {"no_entries_before": None})
        self.assertEqual(after["entry_window"]["status"], "BLOCKED")

    def test_native_disabled_values_are_preserved(self):
        for value in (None, False, ""):
            with self.subTest(value=value):
                config = {"no_entries_before": value, "no_entries_after": value}
                output = self.checked(technical("2026-06-03T02:00:00Z"), config)
                self.assertEqual(output["entry_window"]["status"], "PASSED")
                self.assertTrue(output["entry_window"]["window_disabled"])
                self.assertEqual(output["entry_window"]["effective_config"], config)
                self.assert_no_full_approval(output)

    def test_lower_false_and_upper_empty_do_not_reinstate_defaults(self):
        output = self.checked(technical("2026-06-03T02:00:00Z"),
                              {"no_entries_before": False, "no_entries_after": ""})
        self.assertTrue(output["entry_window"]["window_disabled"])
        self.assertEqual(output["entry_window"]["status"], "PASSED")

    def test_summer_utc_is_converted_to_new_york(self):
        output = self.checked(technical("2026-06-02T13:45:00Z"))
        self.assertTrue(output["entry_window"]["entry_time_new_york"].startswith("2026-06-02T09:45:00"))
        self.assertEqual(output["entry_window"]["timezone"], "America/New_York")

    def test_winter_utc_is_converted_to_new_york(self):
        output = self.checked(technical("2026-11-09T14:45:00Z"))
        self.assertEqual(output["entry_window"]["status"], "PASSED")
        self.assertTrue(output["entry_window"]["entry_time_new_york"].startswith("2026-11-09T09:45:00"))

    def test_offset_input_is_normalized_to_utc(self):
        output = self.checked(technical("2026-06-02T09:45:00-04:00"))
        self.assertEqual(output["entry_window"]["entry_time_utc"], "2026-06-02T13:45:00+00:00")
        self.assertEqual(output["entry_window"]["status"], "PASSED")

    def test_early_close_uses_native_shifted_latest_boundary(self):
        passed = self.checked(technical("2026-11-27T17:30:59Z"))
        blocked = self.checked(technical("2026-11-27T17:31:00Z"))
        self.assertEqual(passed["entry_window"]["status"], "PASSED")
        self.assertEqual(blocked["entry_window"]["status"], "BLOCKED")
        self.assertTrue(passed["entry_window"]["warnings"])
        self.assertTrue(any("12:30" in reason for reason in blocked["entry_window"]["reasons"]))

    def test_native_calendar_scope_is_reported(self):
        supported = self.checked(technical("2026-06-02T13:45:00Z"))
        unsupported = self.checked(technical("2025-06-02T13:45:00Z"))
        self.assertTrue(supported["entry_window"]["calendar_year_supported"])
        self.assertFalse(unsupported["entry_window"]["calendar_year_supported"])
        self.assertTrue(unsupported["entry_window"]["warnings"])

    def test_weekend_is_blocked_by_native_window_rule(self):
        output = self.checked(technical("2026-06-06T13:45:00Z"))
        self.assertEqual(output["entry_window"]["status"], "BLOCKED")
        self.assertTrue(any("weekend" in reason for reason in output["entry_window"]["reasons"]))


class EntryWindowWrapperTests(unittest.TestCase):
    def test_real_native_reconstruction_is_called_once_and_not_changed(self):
        plan, rows = native_case()
        old = legacy_reconstruct(plan, rows, CLOCK, CFG, IDEAL, "conservative")
        self.assertTrue(old["true_trade"])
        with patch.object(review, "reconstruct", wraps=legacy_reconstruct) as call:
            output = review.reconstruct_with_entry_window(plan, rows, CLOCK, CFG, IDEAL)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(output["technical_reconstruction"], old)
        self.assertEqual(output["entry_window"]["status"], "BLOCKED")
        self.assertEqual(output["technical_reconstruction"]["entry_time"], "2026-11-09T14:40:00Z")
        self.assertEqual(output["full_trading_approval"], {"checked": False, "status": "NOT_CHECKED"})

    def test_wrapper_override_cannot_shift_or_replace_native_entry(self):
        plan, rows = native_case()
        original = copy.deepcopy((plan, rows, CFG))
        output = review.reconstruct_with_entry_window(
            plan, rows, CLOCK, CFG, IDEAL, risk_config={"no_entries_before": "09:30"})
        self.assertEqual(output["entry_window"]["status"], "PASSED")
        self.assertEqual(output["technical_reconstruction"]["entry_time"], "2026-11-09T14:40:00Z")
        self.assertEqual((plan, rows, CFG), original)

    def test_missing_next_bar_is_not_retried_or_replaced(self):
        plan, rows = native_case()
        delta = dt.timedelta(minutes=5)
        for key in ("_start", "_end", "_available"):
            rows[0][key] += delta
        for key, internal in (("start", "_start"), ("end", "_end"), ("available_at", "_available")):
            rows[0][key] = iso(rows[0][internal])
        with patch.object(review, "reconstruct", wraps=legacy_reconstruct) as call:
            output = review.reconstruct_with_entry_window(plan, rows, CLOCK, CFG, IDEAL)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(output["technical_reconstruction"]["status"], "NEXT_INTRADAY_BAR_MISSING")
        self.assertEqual(output["entry_window"]["status"], "NOT_CHECKED")
        self.assertIn("NO_TECHNICAL_ENTRY", output["entry_window"]["reasons"])


class EntryWindowCliTests(unittest.TestCase):
    def invoke(self, folder, *, enabled=False, risk=None, destination="review.json"):
        folder = Path(folder)
        source = folder / "technical.json"
        if not source.exists():
            source.write_text(json.dumps([technical()]))
        output = folder / destination
        argv = [sys.executable, str(SCRIPT), "--results", str(source), "--output", str(output)]
        if enabled:
            argv.append("--check-entry-window")
        if risk is not None:
            config = folder / "risk.json"
            config.write_text(json.dumps(risk))
            argv += ["--risk-config", str(config)]
        return subprocess.run(argv, text=True, capture_output=True, check=False), source, output

    def test_cli_disabled_default_preserves_original_results(self):
        with tempfile.TemporaryDirectory() as folder:
            run, source, output = self.invoke(folder)
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(output.read_text())
            self.assertEqual(report[0]["technical_reconstruction"], json.loads(source.read_text())[0])
            self.assertEqual(report[0]["entry_window"]["status"], "NOT_CHECKED")

    def test_cli_explicit_check_uses_native_defaults(self):
        with tempfile.TemporaryDirectory() as folder:
            run, source, output = self.invoke(folder, enabled=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(output.read_text())
            self.assertEqual(report[0]["entry_window"]["status"], "BLOCKED")
            self.assertEqual(report[0]["entry_window"]["effective_config"]["no_entries_before"], "09:45")
            self.assertEqual(report[0]["technical_reconstruction"], json.loads(source.read_text())[0])

    def test_cli_explicit_risk_override_is_bound_to_output(self):
        with tempfile.TemporaryDirectory() as folder:
            run, source, output = self.invoke(folder, enabled=True,
                                               risk={"no_entries_before": "09:30"})
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(output.read_text())
            self.assertEqual(report[0]["entry_window"]["status"], "PASSED")
            self.assertEqual(report[0]["entry_window"]["effective_config"],
                             {"no_entries_before": "09:30", "no_entries_after": "15:30"})
            self.assertEqual(report[0]["technical_reconstruction"], json.loads(source.read_text())[0])

    def test_cli_refuses_existing_output_without_changing_source(self):
        with tempfile.TemporaryDirectory() as folder:
            run, source, output = self.invoke(folder, enabled=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            old_output, old_source = output.read_bytes(), source.read_bytes()
            second, _, _ = self.invoke(folder, enabled=True)
            self.assertNotEqual(second.returncode, 0)
            self.assertEqual(output.read_bytes(), old_output)
            self.assertEqual(source.read_bytes(), old_source)

    def test_cli_refuses_overwriting_input(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "technical.json"
            source.write_text(json.dumps([technical()]))
            before = hashlib.sha256(source.read_bytes()).hexdigest()
            run, _, _ = self.invoke(folder, enabled=True, destination=source.name)
            self.assertNotEqual(run.returncode, 0)
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)


if __name__ == "__main__":
    unittest.main()
