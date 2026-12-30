# -*- coding: utf-8 -*-
"""真实模拟账本的统一费用核算。

单位约定：
- grossPnl / netPnl / feePct / slippagePct：当前平仓腿的名义本金百分比；
- realized / grossRealized / feeRealized / slippageRealized / fundingRealized：权益百分比；
- sizePct：权益百分比仓位，因此 sizePct × 价格收益率即为权益百分比贡献；
- fundingRealized 带正负号，正值为资金费收入，负值为资金费支出。

只追加核算字段，不决定开平仓，也不修改历史交易。
"""


def _number(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _sync_net(last):
    last["netRealized"] = (
        last["grossRealized"] - last["feeRealized"]
        - last["slippageRealized"] + last["fundingRealized"]
    )
    # 新账本的主 realized 统一为净权益贡献；grossRealized 保留旧口径。
    last["realized"] = last["netRealized"]


def _ensure(cur, last):
    if not last.get("costInitialized"):
        # 旧仓没有逐腿事件，不能把缺失的开仓/补仓费用伪造成已精确核算。
        last.update({
            "grossRealized": _number(last.get("realized")),
            "feeRealized": 0.0,
            "slippageRealized": 0.0,
            "fundingRealized": 0.0,
            "costLegs": [],
            "fundingEvents": [],
            "costComplete": False,
            "costNote": "旧仓缺少逐腿费用记录，仅计入可见费用",
        })
        last["costInitialized"] = True
        _sync_net(last)
    cur.setdefault("fundingSettledTs", cur.get("entryTs"))


def init_trade_costs(cur, last, fee_pct, slippage_pct):
    """新仓建立完整费用台账，并立即计入开仓手续费与估算滑点。"""
    last.update({
        "grossRealized": 0.0,
        "feeRealized": 0.0,
        "slippageRealized": 0.0,
        "fundingRealized": 0.0,
        "realized": 0.0,
        "netRealized": 0.0,
        "costLegs": [],
        "fundingEvents": [],
        "costComplete": True,
        "costNote": "逐腿手续费+估算滑点+实际资金费率",
        "costInitialized": True,
        "fundingDataMissing": False,
    })
    cur["fundingSettledTs"] = cur.get("entryTs")
    record_trade_leg(last, "开仓", cur.get("sizePct"), cur.get("entry"), fee_pct, slippage_pct)


def record_trade_leg(last, leg, size_pct, price, fee_pct, slippage_pct):
    """记录一笔成交腿；费用字段均为权益百分比，费率为名义本金百分比。"""
    size = _number(size_pct)
    fee_equity = size * fee_pct / 100.0
    slip_equity = size * slippage_pct / 100.0
    last["feeRealized"] += fee_equity
    last["slippageRealized"] += slip_equity
    last["costLegs"].append({
        "leg": leg,
        "sizePct": size,
        "price": _number(price),
        "feePct": fee_pct,
        "slippagePct": slippage_pct,
        "feeRealized": fee_equity,
        "slippageRealized": slip_equity,
    })
    last["costLegs"] = last["costLegs"][-40:]
    _sync_net(last)


def accrue_trade_funding(cur, last, fund, upto_ts):
    """结算 (上次事件, 本次事件] 内的资金费，返回本次权益贡献增量。

    资金费率 r>0 时多付空收，r<0 时空付多收。无数据时不前推结算游标，
    后续数据恢复后仍可补算，并明确标记 fundingDataMissing。
    """
    _ensure(cur, last)
    start = cur.get("fundingSettledTs") or cur.get("entryTs")
    if start is None or upto_ts is None or upto_ts <= start:
        return 0.0
    if not fund:
        last["fundingDataMissing"] = True
        return 0.0
    before = last["fundingRealized"]
    direction = int(cur["dir"])
    size = _number(cur.get("sizePct"))
    for item in sorted(fund, key=lambda x: x.get("t", 0)):
        ts = item.get("t")
        if ts is None or ts <= start or ts > upto_ts:
            continue
        rate = _number(item.get("r"))
        signed_return = -direction * rate
        contribution = size * signed_return
        last["fundingRealized"] += contribution
        last["fundingEvents"].append({
            "t": int(ts), "rate": rate, "sizePct": size,
            "realized": contribution,
        })
    cur["fundingSettledTs"] = upto_ts
    last["fundingDataMissing"] = False
    last["fundingEvents"] = last["fundingEvents"][-100:]
    _sync_net(last)
    return last["fundingRealized"] - before


def record_partial_exit(cur, last, leg, price, closed_size_pct, gross_return,
                        fund, exit_ts, fee_pct, slippage_pct):
    """分批止盈：先按减仓前仓位结算资金费，再记毛收益和成交费用。"""
    _ensure(cur, last)
    accrue_trade_funding(cur, last, fund, exit_ts)
    closed_size = _number(closed_size_pct)
    last["grossRealized"] += closed_size * gross_return
    record_trade_leg(last, leg, closed_size, price, fee_pct, slippage_pct)
    _sync_net(last)


def settle_trade_close(cur, last, exit_price, reason, exit_time, fund, exit_ts,
                       fee_pct, slippage_pct):
    """最终平仓：保留 grossPnl/pnl 兼容字段，新增 netPnl，realized 为全单净贡献。"""
    _ensure(cur, last)
    gross_return = ((exit_price / cur["entry"] - 1) if cur["dir"] > 0
                    else (1 - exit_price / cur["entry"]))
    size = _number(cur.get("sizePct"))
    funding_delta = accrue_trade_funding(cur, last, fund, exit_ts)
    funding_pnl = funding_delta / size * 100.0 if size else 0.0
    gross_pnl = gross_return * 100.0
    net_pnl = gross_pnl - fee_pct - slippage_pct + funding_pnl

    last["status"] = "已平仓"
    last["exitPrice"] = exit_price
    last["exitTime"] = exit_time
    last["grossPnl"] = gross_pnl
    last["pnl"] = gross_pnl  # 旧报表/兼容字段；新报表优先使用 netPnl。
    last["netPnl"] = net_pnl
    last["feePct"] = fee_pct
    last["slippagePct"] = slippage_pct
    last["fundingPnlPct"] = funding_pnl
    last["reason"] = reason
    last["grossRealized"] += size * gross_return
    record_trade_leg(last, "平仓", size, exit_price, fee_pct, slippage_pct)
    _sync_net(last)
    return gross_return
