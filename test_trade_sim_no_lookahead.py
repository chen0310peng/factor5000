# -*- coding: utf-8 -*-
"""dynamic_factor_select.trade_sim 的无前视回归测试。"""
import unittest

import numpy as np

from dynamic_factor_select import trade_sim, trade_sim_robust


class TradeSimNoLookaheadTest(unittest.TestCase):
    def test_close_signal_earns_next_bar_return(self):
        # 仅第30根收盘出现一次信号，第31根才上涨10%。正确实现应在第31根持仓；
        # 旧的同根实现会在第30根持仓、第31根空仓，错过该收益。
        fac = np.zeros(60, dtype=float)
        fac[30] = 1.0
        close = np.full(60, 100.0)
        close[31:] = 110.0

        sharpe, _win, pnl, active = trade_sim(fac, close, 1, 1)

        self.assertTrue(np.isfinite(sharpe))
        # 脉冲样本不足50个活跃bar，胜率按函数契约返回NaN，不把它当通过条件。
        self.assertGreater(pnl, 0.09)
        self.assertGreater(active, 0.0)

    def test_regular_and_robust_paths_match(self):
        rng = np.random.default_rng(20261227)
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.003, 240)))
        fac = np.sin(np.arange(240) / 9) + rng.normal(0, 0.05, 240)
        regular = trade_sim(fac, close, 5, -1)
        robust = trade_sim_robust(fac, close, 5, -1)
        np.testing.assert_allclose(regular, robust, rtol=0, atol=1e-12)


if __name__ == "__main__":
    unittest.main()
