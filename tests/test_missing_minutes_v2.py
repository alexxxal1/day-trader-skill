"""Synthetic three-case regressions; real ZIP captures stay outside Git."""
import copy
from dataclasses import replace
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import unittest

from _load import ROOT
sys.path.insert(0, str(Path(ROOT) / "trader-backtest"))
from intraday_providers.missing_minutes import (GAP_UNEXPLAINED,
    NO_BAR_CONSISTENT_WITH_TRADE_CONDITIONS, RULE_ID, RawResponse, RuleEvidence, classify_minute)
from test_missing_minutes import (TEXT as OLD_TEXT, capture, diagnose, rule, trade)

FIXTURES = Path(ROOT) / "tests" / "fixtures" / "missing-minutes"
RULES = json.loads((FIXTURES / "rules-v2.json").read_text())
CASES = json.loads((FIXTURES / "cases-v2.json").read_text())


def source(text=None):
    text = RULES["text"] if text is None else text
    return RuleEvidence(RULES["source_url"], text,
                        hashlib.sha256(text.encode()).hexdigest(), RULES["captured_at"])


def synthetic_capture(case, kind):
    """Preserve query conventions, but invent every market record."""
    start = dt.datetime.fromisoformat(case["start"].replace("Z", "+00:00"))
    end = dt.datetime.fromisoformat(case["end_exclusive"].replace("Z", "+00:00"))
    wire_end = (end - dt.timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S") + ".999999999Z"
    params = dict(start=case["start"], end=wire_end, feed="sip", asof=case["asof"], sort="asc", limit=1000)
    rows = []
    if kind == "bars":
        params.update(timeframe="1Min", adjustment="raw", currency=case["bars_currency"])
    else:
        if case["trade_currency_parameter_present"]:
            params["currency"] = case["trades_currency"]
        generation = CASES["generation"]
        for group in case["groups"]:
            for _ in range(group["count"]):
                index = len(rows)
                when = start + dt.timedelta(seconds=1 + index)
                rows.append(dict(t=when.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    p=generation["price"], s=generation["size"], i=1000 + index,
                    x=generation["exchange"], z=generation["tape"], c=group["conditions"][:]))
    body = json.dumps(dict(symbol=case["ticker"], next_page_token=None, **{kind: rows})).encode()
    headers = copy.deepcopy(case["trade_header_template"]) if kind == "trades" else {}
    if "content-length" in headers:
        headers["content-length"] = str(len(body))
    metadata = dict(response_bytes=len(body), body_complete=True, response_headers=headers,
                    content_length_matches=True if "content-length" in headers else None)
    response = RawResponse("ALPACA", "SIP",
        "https://data.alpaca.markets/v2/stocks/" + case["ticker"] + "/" + kind,
        params, body, hashlib.sha256(body).hexdigest(), 200, "2026-12-03T11:00:00Z",
        metadata["response_bytes"], metadata["body_complete"])
    return response, metadata


def case_result(case, bars=None, trades=None):
    return classify_minute("ALPACA", "SIP", case["ticker"], case["start"], case["end_exclusive"],
        bars_response=synthetic_capture(case, "bars")[0] if bars is None else bars,
        trades_response=synthetic_capture(case, "trades")[0] if trades is None else trades,
        rule_evidence=source())


class MissingMinuteV2Tests(unittest.TestCase):
    def explained(self, result):
        self.assertEqual(result["state"], NO_BAR_CONSISTENT_WITH_TRADE_CONDITIONS)
        self.assertTrue(result["reconstruction_blocking"])
        self.assertFalse(result["may_bridge_gap"])
        self.assertEqual(result["bars_created"], 0)
        self.assertFalse(result["native_admission_assessed"])
        self.assertEqual(result["numeric_price_volume_basis_compatibility"], "NOT_ASSESSED")

    def unexplained(self, result, reason):
        self.assertEqual(result["state"], GAP_UNEXPLAINED)
        self.assertIn(reason, result["reasons"])
        self.assertTrue(result["reconstruction_blocking"])
        self.assertFalse(result["may_bridge_gap"])
        self.assertEqual(result["bars_created"], 0)

    def test_three_synthetic_case_distributions_and_unchanged_requests(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["case_id"]):
                bars, _ = synthetic_capture(case, "bars")
                trades, _ = synthetic_capture(case, "trades")
                before = copy.deepcopy((bars, trades))
                result = case_result(case, bars, trades)
                self.explained(result)
                self.assertEqual((bars, trades), before)
                self.assertEqual(result["evidence"]["trades"]["trade_count"], case["expected_trade_count"])
                self.assertEqual(result["evidence"]["bars"]["request"], bars.params)
                self.assertEqual(result["evidence"]["trades"]["request"], trades.params)
                self.assertTrue(result["evidence"]["bars"]["currency_explicitly_requested"])
                self.assertFalse(result["evidence"]["trades"]["currency_explicitly_requested"])
                self.assertNotIn("currency", result["evidence"]["trades"]["request"])
                self.assertEqual(result["evidence"]["rule"]["id"], RULES["rule_id"])

    def test_four_without_odd_lot_applies_on_each_supported_tape(self):
        for tape in ("A", "B", "C"):
            with self.subTest(tape=tape):
                codes = ["@", "F", "4"] if tape == "C" else [" ", "F", "4"]
                self.explained(diagnose(trades=capture(rows=[trade(codes, z=tape)]), source=source()))

    def test_w_without_odd_lot_suppresses_price_updates_on_tape_c(self):
        self.explained(diagnose(trades=capture(rows=[trade(["@", "F", "W"], z="C")]), source=source()))

    def test_w_wrong_tape_cannot_be_overruled_by_i_or_four(self):
        for tape in ("A", "B"):
            with self.subTest(tape=tape):
                self.unexplained(diagnose(trades=capture(rows=[trade([" ", "4", "W", "I"], z=tape)]),
                                         source=source()), "CONDITION_TAPE_MISMATCH")

    def test_otc_tape_is_still_outside_supported_scope(self):
        self.unexplained(diagnose(trades=capture(rows=[trade(["@", "W", "I"], z="O")]),
                                 source=source()), "UNSUPPORTED_TAPE")

    def test_one_regular_price_updating_trade_still_prevents_explanation(self):
        rows = [trade(["@", "4", "W"], z="C"), trade(["@", "F"], z="C", i=2)]
        self.unexplained(diagnose(trades=capture(rows=rows), source=source()), "PRICE_UPDATING_TRADE_OBSERVED")

    def test_unknown_conditions_remain_unknown_beside_suppressing_conditions(self):
        for codes in (["@", "4", "?"], ["@", "F", "I", "?"], ["@", "W", "?"]):
            with self.subTest(codes=codes):
                self.unexplained(diagnose(trades=capture(rows=[trade(codes, z="C")]), source=source()),
                                 "UNKNOWN_OR_UNSUPPORTED_CONDITION")

    def test_new_conditions_require_their_specific_source_rows(self):
        for code in ("4", "W"):
            with self.subTest(code=code):
                self.unexplained(diagnose(trades=capture(rows=[trade(["@", code, "I"], z="C")]),
                                         source=source(OLD_TEXT)), "CONDITION_RULE_SOURCE_MISSING")

    def test_daily_four_rule_cannot_certify_minute_four(self):
        minute_row = next(row for row in RULES["condition_rows"] if row.startswith("`4`"))
        daily_row = "`4`  | Derivatively Priced  | ABC  | D  | 🟡  | 🟢  | 🟢"
        daily_only = RULES["text"].replace(minute_row, daily_row)
        self.unexplained(diagnose(trades=capture(rows=[trade(["@", "4"], z="C")]),
                                 source=source(daily_only)), "CONDITION_RULE_SOURCE_MISSING")

    def test_wrong_w_source_tapes_do_not_certify_the_new_rule(self):
        w_row = next(row for row in RULES["condition_rows"] if row.startswith("`W`"))
        altered = RULES["text"].replace(w_row, w_row.replace("CO", "AB"))
        self.unexplained(diagnose(trades=capture(rows=[trade(["@", "W"], z="C")]),
                                 source=source(altered)), "CONDITION_RULE_SOURCE_MISSING")

    def test_old_odd_lot_source_excerpt_stays_valid_for_its_original_scope(self):
        result = diagnose(source=source(OLD_TEXT))
        self.explained(result)
        self.assertEqual(result["evidence"]["rule"]["id"], RULE_ID)
        self.assertNotIn("4", result["evidence"]["rule"]["supported_conditions"])
        self.assertNotIn("W", result["evidence"]["rule"]["supported_conditions"])

    def test_declared_usd_on_both_requests_does_not_establish_numerical_basis(self):
        result = diagnose(bars=capture("bars", params=dict(currency="USD")),
                          trades=capture(params=dict(currency="USD")))
        self.explained(result)
        self.assertEqual(result["evidence"]["bars"]["request"]["currency"], "USD")
        self.assertEqual(result["evidence"]["trades"]["request"]["currency"], "USD")

    def test_unsupported_or_unknown_explicit_currency_is_not_dropped(self):
        for currency in ("EUR", "usd", None, 840):
            with self.subTest(currency=currency):
                self.unexplained(diagnose(bars=capture("bars", params=dict(currency=currency))),
                                 "BARS_REQUEST_CURRENCY_UNSUPPORTED")
                self.unexplained(diagnose(trades=capture(params=dict(currency=currency))),
                                 "TRADES_REQUEST_CURRENCY_UNSUPPORTED")

    def test_usd_does_not_allow_other_unknown_request_parameters(self):
        self.unexplained(diagnose(bars=capture("bars", params=dict(currency="USD", unknown="value"))),
                         "BARS_UNSUPPORTED_REQUEST_PARAMETERS")

    def test_complete_chunked_capture_needs_no_invented_http_length_header(self):
        case = CASES["cases"][0]
        trades, metadata = synthetic_capture(case, "trades")
        before = copy.deepcopy(metadata)
        result = case_result(case, trades=trades)
        self.explained(result)
        self.assertEqual(metadata, before)
        self.assertEqual(metadata["response_headers"], {"transfer-encoding": "chunked"})
        self.assertIsNone(metadata["content_length_matches"])
        self.assertEqual(trades.content_length, len(trades.body))
        self.assertEqual(result["evidence"]["trades"]["content_length_basis"],
                         "MEASURED_STORED_BODY_BYTES_NOT_HTTP_HEADER")

    def test_incomplete_chunked_or_unknown_measured_length_stays_blocking(self):
        case = CASES["cases"][0]
        trades, _ = synthetic_capture(case, "trades")
        for change in (dict(body_complete=False), dict(content_length=None),
                       dict(content_length=len(trades.body) - 1)):
            with self.subTest(change=change):
                self.unexplained(case_result(case, trades=replace(trades, **change)),
                                 "TRADES_BODY_COMPLETENESS_NOT_ESTABLISHED")

    def test_each_new_case_still_rejects_incomplete_capture(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["case_id"]):
                trades, _ = synthetic_capture(case, "trades")
                self.unexplained(case_result(case, trades=replace(trades, body_complete=False)),
                                 "TRADES_BODY_COMPLETENESS_NOT_ESTABLISHED")

    def test_each_new_case_still_rejects_open_pagination(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["case_id"]):
                trades, _ = synthetic_capture(case, "trades")
                payload = json.loads(trades.body)
                payload["next_page_token"] = "unfetched-page"
                body = json.dumps(payload).encode()
                trades = replace(trades, body=body, raw_sha256=hashlib.sha256(body).hexdigest(),
                                 content_length=len(body))
                self.unexplained(case_result(case, trades=trades), "TRADES_PAGINATION_INCOMPLETE_OR_UNKNOWN")

    def test_new_currency_support_does_not_relax_response_identity(self):
        case = CASES["cases"][1]
        trades, _ = synthetic_capture(case, "trades")
        payload = json.loads(trades.body)
        payload["symbol"] = "OTHER"
        body = json.dumps(payload).encode()
        wrong = replace(trades, body=body, raw_sha256=hashlib.sha256(body).hexdigest(), content_length=len(body))
        self.unexplained(case_result(case, trades=wrong), "TRADES_RESPONSE_IDENTITY_OR_SCHEMA_MISMATCH")

    def test_new_currency_support_does_not_relax_asof_identity(self):
        case = CASES["cases"][1]
        trades, _ = synthetic_capture(case, "trades")
        wrong = replace(trades, params=dict(trades.params, asof="2026-11-12"))
        self.unexplained(case_result(case, trades=wrong), "ASOF_IDENTITY_CONVENTION_MISMATCH")

    def test_empty_trades_never_prove_a_trade_free_interval(self):
        self.unexplained(diagnose(bars=capture("bars", params=dict(currency="USD")),
                                 trades=capture(rows=[]), source=source()),
                         "EMPTY_TRADES_DO_NOT_PROVE_NO_TRADING")


if __name__ == "__main__":
    unittest.main()
