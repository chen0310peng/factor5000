# -*- coding: utf-8 -*-
"""停用挂单影子后的历史记录归档回归：不伪造盈亏，不触碰真实账本。"""
import copy
import unittest
from unittest import mock

import live_engine as engine


class MakerShadowCleanupTest(unittest.TestCase):
    def setUp(self):
        self.state = {
            "sc_mshadow": {
                "pending": [],
                "active": [
                    {"sym": "ETH", "dir": -1, "realId": 299, "entry": 2330.83},
                    {"sym": "BTC", "dir": -1, "realId": 300, "entry": 80545.5},
                    {"sym": "BTC", "dir": 1, "realId": 301, "entry": 80300.0},
                    {"sym": "ETH", "dir": 1, "realId": 301, "entry": 2300.0},
                ],
                "done": [{"realId": 298, "reason": "止损", "net": -1.25}],
            },
            "trades": [{"id": 301, "status": "持仓中", "realized": 0.0}],
            "positions": {"BTC": {"dir": 1, "entry": 80000.0}},
            "positions_intra": {"ETH": {"dir": -1, "entry": 2400.0}},
            "positions_scalp": {},
        }

    def test_disabled_shadow_archives_active_without_touching_real_ledger(self):
        protected_before = {
            key: copy.deepcopy(self.state[key])
            for key in ("trades", "positions", "positions_intra", "positions_scalp")
        }
        done_before = copy.deepcopy(self.state["sc_mshadow"]["done"])
        events = []

        engine.mshadow_update("BTC", [], self.state, events)

        shadow = self.state["sc_mshadow"]
        self.assertEqual(shadow["active"], [])
        self.assertEqual(shadow["done"], done_before)
        self.assertEqual(len(shadow["archived"]), 4)
        self.assertEqual([r["realId"] for r in shadow["archived"]], [299, 300, 301, 301])
        self.assertTrue(all(r["researchInvalid"] is True for r in shadow["archived"]))
        self.assertTrue(all(r["archiveReason"] == "挂单影子已停用，历史未闭环记录不计算盈亏"
                            for r in shadow["archived"]))
        self.assertTrue(all(isinstance(r["archiveTs"], int) for r in shadow["archived"]))
        for key, expected in protected_before.items():
            self.assertEqual(self.state[key], expected)
        self.assertEqual(len(events), 1)
        self.assertIn("不计盈亏、不影响真实持仓", events[0])

    def test_second_tick_does_not_archive_or_emit_event_again(self):
        events = []
        engine.mshadow_update("BTC", [], self.state, events)
        state_after_first = copy.deepcopy(self.state)

        engine.mshadow_update("ETH", [], self.state, events)

        self.assertEqual(self.state, state_after_first)
        self.assertEqual(len(events), 1)

    def test_enabled_shadow_does_not_enter_cleanup_branch(self):
        active_before = copy.deepcopy(self.state["sc_mshadow"]["active"])
        events = []
        with mock.patch.object(engine, "SC_MAKER_SHADOW", True):
            engine.mshadow_update("BTC", [], self.state, events)

        self.assertEqual(self.state["sc_mshadow"]["active"], active_before)
        self.assertNotIn("archived", self.state["sc_mshadow"])
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
