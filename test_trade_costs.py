# -*- coding: utf-8 -*-
import unittest

from trade_costs import (
    accrue_trade_funding,
    init_trade_costs,
    record_partial_exit,
    record_trade_leg,
    settle_trade_close,
)

FEE = 0.05
SLIP = 0.02
HOUR = 3600000


def new_trade(direction=1, size=10.0, entry=100.0):
    cur = {"dir": direction, "sizePct": size, "entry": entry, "entryTs": 0}
    last = {"realized": 0.0}
    init_trade_costs(cur, last, FEE, SLIP)
    return cur, last


class TradeCostTests(unittest.TestCase):
    def test_round_trip_net_deducts_both_legs(self):
        cur, last = new_trade()
        self.assertAlmostEqual(last["realized"], -0.007)

        gross = settle_trade_close(cur, last, 101.0, "测试", "时间", [], HOUR, FEE, SLIP)

        self.assertAlmostEqual(gross, 0.01)
        self.assertAlmostEqual(last["grossPnl"], 1.0)
        self.assertAlmostEqual(last["netPnl"], 0.93)
        self.assertAlmostEqual(last["grossRealized"], 0.1)
        self.assertAlmostEqual(last["feeRealized"], 0.01)
        self.assertAlmostEqual(last["slippageRealized"], 0.004)
        self.assertAlmostEqual(last["realized"], 0.086)
        self.assertEqual(last["realized"], last["netRealized"])
        self.assertTrue(last["costComplete"])

    def test_funding_direction_and_no_double_count(self):
        for direction, rate, expected in ((1, 0.0001, -0.001), (-1, 0.0001, 0.001),
                                          (-1, -0.0001, -0.001)):
            with self.subTest(direction=direction, rate=rate):
                cur, last = new_trade(direction=direction)
                fund = [{"t": HOUR, "r": rate}]
                accrue_trade_funding(cur, last, fund, HOUR)
                accrue_trade_funding(cur, last, fund, HOUR)
                self.assertAlmostEqual(last["fundingRealized"], expected)
                self.assertEqual(len(last["fundingEvents"]), 1)

    def test_missing_funding_can_be_backfilled(self):
        cur, last = new_trade()
        accrue_trade_funding(cur, last, [], HOUR)
        self.assertTrue(last["fundingDataMissing"])
        self.assertEqual(cur["fundingSettledTs"], 0)

        accrue_trade_funding(cur, last, [{"t": HOUR, "r": 0.0001}], HOUR)
        self.assertFalse(last["fundingDataMissing"])
        self.assertAlmostEqual(last["fundingRealized"], -0.001)

    def test_add_and_partial_exits_use_correct_funding_size(self):
        cur, last = new_trade(size=12.0)
        fund = [{"t": HOUR, "r": 0.0001}, {"t": 2*HOUR, "r": 0.0001},
                {"t": 3*HOUR, "r": 0.0001}]

        # 补仓前，先按原 12% 仓位结算第一段资金费。
        accrue_trade_funding(cur, last, fund, HOUR)
        record_trade_leg(last, "补仓", 6.0, 95.0, FEE, SLIP)
        cur["entry"] = (cur["entry"] * 12 + 95.0 * 6) / 18
        cur["sizePct"] = 18.0

        gross_return = 105.0 / cur["entry"] - 1
        record_partial_exit(cur, last, "止盈1", 105.0, 9.0, gross_return,
                            fund, 2*HOUR, FEE, SLIP)
        cur["sizePct"] = 9.0
        settle_trade_close(cur, last, 110.0, "测试", "时间", fund, 3*HOUR, FEE, SLIP)

        self.assertAlmostEqual(last["fundingRealized"], -(12+18+9)*0.0001)
        self.assertEqual([x["sizePct"] for x in last["fundingEvents"]], [12.0, 18.0, 9.0])
        self.assertEqual([x["leg"] for x in last["costLegs"]], ["开仓", "补仓", "止盈1", "平仓"])

    def test_legacy_trade_is_explicitly_incomplete(self):
        cur = {"dir": 1, "sizePct": 5.0, "entry": 100.0, "entryTs": 0}
        last = {"realized": 0.02}
        settle_trade_close(cur, last, 101.0, "旧单", "时间", [], HOUR, FEE, SLIP)
        self.assertFalse(last["costComplete"])
        self.assertIn("旧仓", last["costNote"])
        self.assertEqual([x["leg"] for x in last["costLegs"]], ["平仓"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
