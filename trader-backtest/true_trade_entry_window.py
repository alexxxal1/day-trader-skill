#!/usr/bin/env python3
"""Opt-in entry-window review, separate from technical reconstruction and account approval."""
import argparse
import copy
import datetime as dt
from pathlib import Path

from common import read, stamp, write
from true_trade_execution import RISK, reconstruct


def review_entry_window(technical_result, risk_config=None, *, enabled=False):
    """Review the actual native entry, never substitute a trigger or move a fill.

    Configuration follows trader-risk.check: native DEFAULTS, then explicitly
    supplied risk overrides. No account files or current clock are read. The
    complete technical result is retained without modifying it or its status.
    """
    if not isinstance(technical_result, dict):
        raise ValueError("a native technical reconstruction result is required")
    if type(enabled) is not bool:
        raise ValueError("enabled must be an explicit boolean")
    window = {"enabled": enabled, "checked": False, "status": "NOT_CHECKED",
              "entry_time_utc": None, "entry_time_new_york": None,
              "timezone": "America/New_York", "effective_config": None,
              "reasons": [], "warnings": [], "window_disabled": None,
              "calendar_year_supported": None}
    result = {"technical_reconstruction": copy.deepcopy(technical_result),
              "entry_window": window,
              "full_trading_approval": {"checked": False, "status": "NOT_CHECKED"}}
    if not enabled:
        window["reasons"] = ["ENTRY_WINDOW_REVIEW_NOT_ENABLED"]
        return result
    if risk_config is not None and not isinstance(risk_config, dict):
        raise ValueError("risk_config must be an explicit override object or None")
    # Same resolution as native check/check_analysis; missing is not disabled.
    rules = dict(RISK.DEFAULTS)
    rules.update(risk_config or {})
    keys = ("no_entries_before", "no_entries_after")
    window["effective_config"] = {key: copy.deepcopy(rules[key]) for key in keys}
    # Validate native values even if this particular result has no entry.
    bounds = [RISK.hhmm(rules[key], key) for key in keys]
    window["window_disabled"] = all(bound is None for bound in bounds)
    entry = technical_result.get("entry_time")
    if entry is None:
        window["reasons"] = ["NO_TECHNICAL_ENTRY"]
        return result
    # stamp requires an explicit timezone; normalize before native NY conversion.
    when = stamp(entry)
    local = RISK.to_eastern(when)
    offset = dt.timezone(dt.timedelta(hours=RISK.eastern_offset(when)))
    reasons, warnings = RISK.window_check(local, rules)
    window.update(checked=True, status="BLOCKED" if reasons else "PASSED",
                  entry_time_utc=when.replace(tzinfo=dt.timezone.utc).isoformat(),
                  entry_time_new_york=local.replace(tzinfo=offset).isoformat(),
                  calendar_year_supported=local.year in RISK.CALENDAR_YEARS,
                  reasons=list(reasons), warnings=list(warnings))
    return result


def reconstruct_with_entry_window(plan, rows, clock, config, costs, order="conservative", *, risk_config=None):
    """Explicit alternative API: unchanged native reconstruction plus window review.

    A blocked window does not retry, defer, select another trigger or alter the
    technical result. A passed window is never a full trading approval.
    """
    technical = reconstruct(plan, rows, clock, config, costs, order)
    return review_entry_window(technical, risk_config, enabled=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", required=True, help="JSON array of existing native technical results")
    parser.add_argument("--risk-config", help="explicit native risk overrides; otherwise native defaults")
    parser.add_argument("--check-entry-window", action="store_true", help="explicitly enable the separate review")
    parser.add_argument("--output", required=True, help="new JSON file; existing files are never overwritten")
    args = parser.parse_args(argv)
    output = Path(args.output)
    if output.exists():
        raise ValueError("entry-window review output already exists")
    technical = read(args.results)
    if not isinstance(technical, list):
        raise ValueError("--results must contain an array of native technical results")
    overrides = read(args.risk_config) if args.risk_config else None
    results = [review_entry_window(row, overrides, enabled=args.check_entry_window) for row in technical]
    write(output, results)


if __name__ == "__main__":
    main()
