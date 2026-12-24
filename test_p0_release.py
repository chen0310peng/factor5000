# -*- coding: utf-8 -*-
"""P0 上线前离线回归：不联网、不读写生产账本、不发送通知。"""
import copy
import unittest

import dynamic_factor_select as selector
import live_engine as engine
import scalp_shadow_validation as shadow_validation


class P0ReleaseTests(unittest.TestCase):
    def test_factor_dedup_keeps_scalp_specialist_result_only(self):
        rows = [
            {"id": "A", "cat": "超短线", "w": 0.0517},
            {"id": "A", "cat": "日内", "w": 0.2},
            {"id": "A", "cat": "超短线", "w": 0.0472},
            {"id": "B", "cat": "超短线", "w": 0.1},
        ]
        result = selector.dedupe_same_category(rows)
        self.assertEqual(len(result), 3)
        scalp_a = next(r for r in result if r["id"] == "A" and r["cat"] == "超短线")
        self.assertEqual(scalp_a["w"], 0.0472)
        self.assertTrue(any(r["id"] == "A" and r["cat"] == "日内" for r in result))

    def test_real_add_on_is_disabled(self):
        self.assertFalse(engine.SC_REAL_ADD_ON)
        self.assertTrue(engine.SC_ADD_SHADOW_ON)
        self.assertEqual(shadow_validation.ADD_SIZE, 0.0)
        shadow_validation.verify_production_contract()

    def test_scalp_uses_ticker_but_retains_signal_price(self):
        k5 = []
        for i in range(300):
            c = 100.0 + (i % 7) * 0.01
            k5.append({"t": i * 300000, "o": c - 0.02, "h": c + 0.5,
                       "l": c - 0.5, "c": c, "v": 1000.0 + i})
        h4 = {"c": [100.0 + i * 0.01 for i in range(60)],
              "h": [100.5 + i * 0.01 for i in range(60)],
              "l": [99.5 + i * 0.01 for i in range(60)]}
        d = {"k5": k5, "h4": h4, "now": 101.5}
        result = engine.compute_scalp(d, 0.5)
        self.assertEqual(result["price"], 101.5)
        self.assertEqual(result["signalPrice"], k5[-1]["c"])
        self.assertEqual(result["execSource"], "ticker")
        fallback = engine.compute_scalp({"k5": k5, "h4": h4}, 0.5)
        self.assertEqual(fallback["price"], k5[-1]["c"])
        self.assertEqual(fallback["execSource"], "k5_close")

    def test_execution_log_is_bounded_and_has_gap(self):
        state = {}
        original = engine.SC_EXEC_LOG_MAX
        engine.SC_EXEC_LOG_MAX = 2
        try:
            for px in (100.0, 101.0, 102.0):
                engine.scalp_execution_log(state, "BTC", {
                    "price": px, "signalPrice": 100.0,
                    "execSource": "ticker", "ssig": 1.25})
        finally:
            engine.SC_EXEC_LOG_MAX = original
        self.assertEqual(len(state["sc_exec_log"]), 2)
        self.assertEqual(state["sc_exec_log"][-1]["execPx"], 102.0)
        self.assertEqual(state["sc_exec_log"][-1]["diffBp"], 200.0)

    def test_direction_thresholds_are_shared(self):
        self.assertEqual(engine.scalp_dir_threshold("BTC", {"tStr": 0}, {}, -1), 1.2)
        self.assertEqual(engine.scalp_dir_threshold("ETH", {"tStr": 0}, {}, -1), 1.35)
        self.assertEqual(engine.scalp_dir_threshold("BTC", {"tStr": 0}, {"highVol": True}, -1), 1.5)
        self.assertEqual(engine.scalp_dir_threshold("BTC", {"tStr": -0.2}, {}, 1), 1.5)

    def test_existing_real_position_does_not_add(self):
        current = {"sym": "BTC", "dir": 1, "entry": 100.0, "entryTs": engine.now_ms(),
                   "sizePct": 10.0, "addPct": 7.0, "stop": 98.5, "add": 99.0,
                   "tp1": 101.0, "tp2": 102.0, "tp3": 103.0,
                   "addDone": False, "tp1Done": False, "tp2Done": False,
                   "peakMfe": 0.0, "lastImproveTs": engine.now_ms()}
        trade = {"id": 1, "sym": "BTC", "mode": "超短线", "dir": "多",
                 "entry": 100.0, "sizePct": 10.0, "exitPrice": None,
                 "status": "持仓中", "realized": 0.0}
        state = {"positions_scalp": {"BTC": copy.deepcopy(current)}, "trades": [trade]}
        ss = {"price": 99.0, "signalPrice": 99.0, "execSource": "ticker",
              "atr5": 1.0, "ssig": 1.5, "tStr": 0.0}
        engine.trade_engine_scalp("BTC", ss, state, {}, {}, {}, [])
        position = state["positions_scalp"]["BTC"]
        self.assertEqual(position["entry"], 100.0)
        self.assertEqual(position["sizePct"], 10.0)
        self.assertFalse(position["addDone"])
        self.assertNotIn("added", state["trades"][0])

    def test_add_shadow_always_and_conditional(self):
        state = {"trades": [{"id": 7, "entry": 100.0}]}
        events = []
        engine.mshadow_place(state, "BTC", 1, 100.0, 1.0, 7, events,
                             entry_th=1.2, high_vol=False,
                             signal_price=100.2, exec_source="ticker")
        self.assertEqual(state["trades"][0]["realAddEnabled"], False)
        self.assertAlmostEqual(state["trades"][0]["entrySignalPrice"], 100.2)
        active = state["sc_add_shadow"]["active"]
        self.assertEqual([a["mode"] for a in active], ["SC_ADD_ALWAYS", "SC_ADD_CONDITIONAL"])
        ss = {"price": 99.0, "ssig": 1.5, "tStr": 0.0}
        engine.addshadow_update("BTC", ss, state, {}, events)
        self.assertTrue(all(a["addDone"] for a in active))

        skipped_state = {}
        skipped_events = []
        engine.addshadow_place(skipped_state, "BTC", 1, 100.0, 1.0, 8, skipped_events)
        engine.addshadow_update("BTC", {"price": 99.0, "ssig": 0.5, "tStr": 0.0},
                                skipped_state, {}, skipped_events)
        rows = {a["mode"]: a for a in skipped_state["sc_add_shadow"]["active"]}
        self.assertTrue(rows["SC_ADD_ALWAYS"]["addDone"])
        self.assertFalse(rows["SC_ADD_CONDITIONAL"]["addDone"])
        self.assertTrue(rows["SC_ADD_CONDITIONAL"]["addEvaluated"])
        self.assertIn("当前入场阈值", rows["SC_ADD_CONDITIONAL"]["addSkipReason"])

    def test_discord_signal_capture_is_preserved(self):
        self.assertTrue(callable(engine.capture_discord_signal))
        state = {"arm": {"SC:BTC_z": "LONG"}}
        output = []
        engine.capture_discord_signal(state, "FLAT", "超短线", "SC", "BTC", 1.3, 100.0,
                                      ["🔥超短线开多 BTC 第一手10.0% @ $100.0"], output)
        self.assertEqual(len(output), 1)
        self.assertEqual(output[0]["direction"], "多")


if __name__ == "__main__":
    unittest.main(verbosity=2)
