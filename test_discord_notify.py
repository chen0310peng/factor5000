# -*- coding: utf-8 -*-
import os
import unittest
from unittest.mock import patch

import discord_notify as dn
from live_engine import capture_discord_signal


def sample_state():
    return {
        "positions": {},
        "positions_intra": {},
        "positions_scalp": {
            "BTC": {
                "dir": -1, "entry": 45576.6, "sizePct": 4.35, "add": 45665.4,
                "stop": 45739.6, "tp1": 45467.8, "tp2": 45359.0, "tp3": 45250.2,
            }
        },
        "trades": [{
            "id": 492, "sym": "BTC", "dir": "空", "mode": "超短线",
            "entry": 45576.6, "entryTime": "2026-12-21 13:31:14", "sizePct": 8.7,
            "stop": 45739.6, "tp1": 45467.8, "tp2": 45359.0, "tp3": 45250.2,
            "exitPrice": None, "exitTime": None, "pnl": None, "reason": "",
        }],
    }


class DiscordDeliveryTests(unittest.TestCase):
    def test_btc_signal_routes_only_to_btc(self):
        payload = {"generated_at": "2026-12-21 20:30:00", "signals": [{
            "symbol": "BTC", "mode": "波段", "direction": "空", "score": -0.12,
            "price": 45041.7, "outcome": "信号已出现，本轮未产生开仓事件",
            "levels": {"entry": 45041.7, "stop": 45191.7,
                       "tp1": 44941.7, "tp2": 44841.7, "tp3": 44741.7},
        }], "events": []}
        deliveries = dn.build_deliveries(payload, sample_state())
        self.assertEqual([route for route, _ in deliveries], ["BTC"])
        card = deliveries[0][1]
        self.assertIn("新空信号", card["title"])
        fields = {field["name"]: field["value"] for field in card["fields"]}
        self.assertEqual(fields["开仓位置（参考）"], "$45,041.70")
        self.assertEqual(fields["初始止损"], "$45,191.70")
        self.assertEqual(fields["止盈 1"], "$44,941.70")
        self.assertEqual(fields["止盈 2"], "$44,841.70")
        self.assertEqual(fields["止盈 3"], "$44,741.70")

    def test_open_routes_to_orders_and_risk_with_levels(self):
        raw = "🔥超短线开空 BTC 第一手8.7% @ $45,576.6｜补仓位 $45,665.4 再补6.1%｜限时60分钟"
        deliveries = dn.build_deliveries({"generated_at": "测试", "signals": [], "events": [raw]}, sample_state())
        self.assertEqual([route for route, _ in deliveries], ["ORDERS", "RISK"])
        for _, card in deliveries:
            values = " ".join(field["value"] for field in card["fields"])
            self.assertIn("$45,739.60", values)
            self.assertIn("$45,467.80", values)
            self.assertIn("$45,250.20", values)

    def test_stop_close_routes_to_orders_and_risk(self):
        state = sample_state()
        state["positions_scalp"]["BTC"] = None
        trade = state["trades"][0]
        trade.update({"exitPrice": 45739.6, "exitTime": "2026-12-21 13:53:28",
                      "pnl": -0.36, "reason": "触发止损"})
        raw = "🏁 BTC 超短线平仓 @ $45,739.6（触发止损，-0.36%）"
        deliveries = dn.build_deliveries({"generated_at": "测试", "events": [raw]}, state)
        self.assertEqual([route for route, _ in deliveries], ["ORDERS", "RISK"])

    def test_time_close_routes_only_to_orders(self):
        state = sample_state()
        state["positions_scalp"]["BTC"] = None
        trade = state["trades"][0]
        trade.update({"exitPrice": 45600.0, "pnl": -0.05, "reason": "超短线限时60分钟到点平仓"})
        raw = "🏁 BTC 超短线平仓 @ $45,600.0（超短线限时60分钟到点平仓，-0.05%）"
        deliveries = dn.build_deliveries({"generated_at": "测试", "events": [raw]}, state)
        self.assertEqual([route for route, _ in deliveries], ["ORDERS"])

    def test_stop_move_routes_only_to_risk(self):
        raw = "🪜 BTC 阶梯锁利：止损 $45,739.6 → $45,576.6（浮盈峰值 +0.50%）"
        deliveries = dn.build_deliveries({"generated_at": "测试", "events": [raw]}, sample_state())
        self.assertEqual([route for route, _ in deliveries], ["RISK"])

    def test_signal_capture_deduplicates_persistent_zone(self):
        state = {"arm": {"SW:BTC_z": "LONG"}}
        output = []
        capture_discord_signal(state, "FLAT", "波段", "SW", "BTC", 0.12, 45000, [], output, atr=100)
        self.assertEqual(len(output), 1)
        self.assertEqual(output[0]["levels"], {
            "entry": 45000.0, "stop": 44850.0, "tp1": 45100.0, "tp2": 45200.0, "tp3": 45300.0,
        })
        capture_discord_signal(state, "LONG", "波段", "SW", "BTC", 0.13, 45010, [], output, atr=100)
        self.assertEqual(len(output), 1)

    def test_signal_levels_use_structural_take_profits(self):
        state = {"arm": {"ID:BTC_z": "SHORT"}}
        output = []
        snap = {"resists": [], "supports": [(44880, "OB"), (44800, "FVG")]}
        capture_discord_signal(state, "FLAT", "日内", "ID", "BTC", -1.0, 45000, [], output,
                               atr=100, snap=snap)
        self.assertEqual(output[0]["levels"]["stop"], 45150)
        self.assertEqual(output[0]["levels"]["tp1"], 44890)
        self.assertEqual(output[0]["levels"]["tp2"], 44810)
        self.assertEqual(output[0]["levels"]["tp3"], 44700)

    def test_missing_secret_is_explicit(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DISCORD_WEBHOOK_TEST"):
                dn.DiscordSender(session=object()).send("TEST", dn.test_card())


class FakeResponse:
    def __init__(self, status):
        self.status_code = status
        self.ok = 200 <= status < 300
        self.text = ""

    def json(self):
        return {"retry_after": 0.2}


class FakeSession:
    def __init__(self):
        self.calls = 0

    def post(self, *args, **kwargs):
        self.calls += 1
        return FakeResponse(429 if self.calls == 1 else 204)


class DiscordRetryTests(unittest.TestCase):
    def test_rate_limit_is_retried(self):
        session = FakeSession()
        with patch.dict(os.environ, {"DISCORD_WEBHOOK_TEST": "https://discord.com/api/webhooks/test"}, clear=True), \
             patch("time.sleep", return_value=None):
            dn.DiscordSender(session=session).send("TEST", dn.test_card())
        self.assertEqual(session.calls, 2)


if __name__ == "__main__":
    unittest.main()
