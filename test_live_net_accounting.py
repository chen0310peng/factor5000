# -*- coding: utf-8 -*-
"""真实引擎净核算与展示回归：不联网、不读写生产账本。"""
import unittest
from unittest import mock

import discord_notify
import live_engine as engine
import send_mail
from trade_costs import init_trade_costs


class LiveNetAccountingTests(unittest.TestCase):
    def test_scalp_close_records_net_and_notifications(self):
        now = 2 * 3600000
        cur = {
            "sym": "BTC", "dir": 1, "entry": 100.0, "entryTs": 0,
            "sizePct": 10.0, "addPct": 0.0, "stop": 99.0, "add": 98.0,
            "tp1": 101.0, "tp2": 102.0, "tp3": 103.0,
            "addDone": False, "tp1Done": False, "tp2Done": False,
            "peakMfe": 0.0, "lastImproveTs": 0,
        }
        last = {
            "id": 1, "sym": "BTC", "mode": "超短线", "dir": "多",
            "entry": 100.0, "entryTime": "2026-01-01 00:00:00", "sizePct": 10.0,
            "exitPrice": None, "exitTime": None, "pnl": None, "reason": "", "realized": 0.0,
        }
        init_trade_costs(cur, last, engine.FEE_TAKER, engine.LIVE_SLIPPAGE_PCT)
        state = {"positions_scalp": {"BTC": cur}, "trades": [last]}
        ss = {"price": 99.0, "signalPrice": 99.0, "execSource": "ticker",
              "atr5": 1.0, "ssig": 1.5, "tStr": 0.0}
        events = []
        fund = [{"t": 3600000, "r": 0.0001}]  # 多单付资金费：平仓腿 -0.01%

        with mock.patch.object(engine, "now_ms", return_value=now):
            engine.trade_engine_scalp("BTC", ss, state, {}, {}, {}, events, fund=fund)

        self.assertAlmostEqual(last["pnl"], -1.0)       # 兼容字段仍是毛收益
        self.assertAlmostEqual(last["grossPnl"], -1.0)
        self.assertAlmostEqual(last["fundingPnlPct"], -0.01)
        self.assertAlmostEqual(last["netPnl"], -1.08)  # -1 -0.05费 -0.02滑点 -0.01资金费
        self.assertAlmostEqual(last["grossRealized"], -0.1)
        self.assertAlmostEqual(last["realized"], -0.115)
        self.assertIsNone(state["positions_scalp"]["BTC"])
        self.assertIn("-1.08%", events[0])

        stats = send_mail.ledger_stats([last])
        self.assertEqual(stats["win"], 0.0)
        self.assertAlmostEqual(stats["realized"], -0.115)

        card = discord_notify.order_embed(events[0], state, "测试")
        fields = {f["name"]: f["value"] for f in card["fields"]}
        self.assertEqual(fields["净盈亏（平仓腿）"], "-1.08%")
        self.assertEqual(fields["毛盈亏"], "-1.00%")
        self.assertEqual(fields["全单净权益"], "-0.115%")

    def test_open_trade_starts_with_estimated_entry_cost(self):
        cur = {"dir": -1, "sizePct": 5.0, "entry": 2000.0, "entryTs": 123}
        last = {"realized": 0.0}
        init_trade_costs(cur, last, engine.FEE_TAKER, engine.LIVE_SLIPPAGE_PCT)
        self.assertAlmostEqual(last["feeRealized"], 0.0025)
        self.assertAlmostEqual(last["slippageRealized"], 0.001)
        self.assertAlmostEqual(last["realized"], -0.0035)
        self.assertTrue(last["costComplete"])
        self.assertEqual(cur["fundingSettledTs"], 123)


if __name__ == "__main__":
    unittest.main(verbosity=2)
