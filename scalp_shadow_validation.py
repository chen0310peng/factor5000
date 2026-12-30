# -*- coding: utf-8 -*-
"""独立超短持仓规则影子验证。

只读当前候选库和 dynamic_factor_select.py 刚刷新的本地缓存，不联网、
不改生产池、不参与排序或转正。原生 5m/15m 候选统一在 5m 下一可成交
开盘执行；15m 因子只有在该 15m K 线收盘后才可用。

收益口径：首手标准化为 1；真实补仓开启时补仓为 0.7，P0 暂停后为 0。
gross/fee/net 均为首手的百分比，不复利。所有成交腿保守按 taker 收费，
另报每腿 2/5bp 滑点压力。历史研究结果不会因本开关变化而被改写。
"""
import argparse
import hashlib
import inspect
import json
import os
import sqlite3
import time
from collections import Counter

import numpy as np
import pandas as pd

import dynamic_factor_select as selector
import live_engine as production
from robust_validation import walk_forward_slices

DATA_DIR = os.environ.get("FACTOR_DATA_DIR", "data/factor5000")
CACHE = os.environ.get("FACTOR_CACHE_DIR", os.path.join(DATA_DIR, "cache"))
DEFAULT_CSV = os.path.join(DATA_DIR, "evolution", "scalp_shadow.csv")
DEFAULT_JSON = os.path.join(DATA_DIR, "evolution", "scalp_shadow_summary.json")

# 与 trade_engine_scalp 对齐的持仓常量。入场门槛固定 1.2 是标准化研究口径，
# 不模拟 ETH 1.35、趋势、追单、连亏或防御闸门，避免把因子与组合风控混在一起。
ENTRY_TH = 1.2
REVERSAL_TH = 0.6
FIRST_SIZE = 1.0
ADD_SIZE = 0.7 if production.SC_REAL_ADD_ON else 0.0
INITIAL_STOP_ATR = 1.5
ADD_ATR = 1.0
TP_ATR = (1.0, 2.0, 3.0)
TP1_LOCK = 0.001
BAR_MS = 5 * 60 * 1000
SLIP_BP = (2.0, 5.0)
FEE_TAKER_PCT = production.FEE_TAKER
HOLD_MIN = production.SC_HOLD_MIN
STALL_MIN = production.SC_STALL_MIN
STALL_STEP = production.SC_STALL_STEP
FEE_RT = production.SC_FEE_RT

# 生产函数任何变化都必须重新审查影子，不允许悄悄漂移。
# 2026-12-30 复核：仅新增手续费/资金费/滑点台账与净盈亏展示，入场和离场触发规则未变。
PRODUCTION_HASHES = {
    "trade_engine_scalp": "3fc86e95170f41f0cba7a6c18ab555a1367fcccef004d29653ce2c5bc940095d",
    "close_trade": "e706864fc85f37c3a4fc55815d79f197d52ed4f5e8af70cca4d428059afb556c",
}


def production_contract():
    return {
        "entry_threshold": ENTRY_TH,
        "reversal_threshold": REVERSAL_TH,
        "first_size": FIRST_SIZE,
        "real_add_enabled": production.SC_REAL_ADD_ON,
        "add_size": ADD_SIZE,
        "initial_stop_atr": INITIAL_STOP_ATR,
        "add_atr": ADD_ATR,
        "tp_atr": TP_ATR,
        "tp1_fraction_of_current": 0.5,
        "tp2_fraction_of_current": 0.5,
        "tp1_stop": "average_entry*(1+dir*0.001)",
        "tp2_stop": "fixed_tp1",
        "add_recalculates_average_only": True,
        "hold_minutes": HOLD_MIN,
        "stall_enabled": production.SC_STALL_ON,
        "stall_minutes": STALL_MIN,
        "stall_improvement_atr": STALL_STEP,
        "stall_mfe_floor": FEE_RT,
        "fee_pct_per_leg": FEE_TAKER_PCT,
        "slippage_bp_per_leg": SLIP_BP,
        "same_bar_priority": "open gap stop/tp3 > open reversal > stop > tp3 > time > stall > tp1 > tp2 > add",
        "return_denominator": "initial first size=1; no compounding",
    }


def verify_production_contract():
    assert HOLD_MIN == 60 and STALL_MIN == 10 and STALL_STEP == 0.2
    assert production.SC_STALL_ON is True and FEE_RT == 0.001
    assert FEE_TAKER_PCT == 0.05
    for name, expected in PRODUCTION_HASHES.items():
        actual = hashlib.sha256(inspect.getsource(getattr(production, name)).encode()).hexdigest()
        if actual != expected:
            raise RuntimeError(f"生产规则 {name} 已变化，影子暂停，需人工复核后更新指纹: {actual}")


def _arrays(bars):
    if isinstance(bars, pd.DataFrame):
        return {k: bars[k].to_numpy(dtype=float) for k in ("t", "o", "h", "l", "c")}
    if isinstance(bars, dict):
        return {k: np.asarray(bars[k], dtype=float) for k in ("t", "o", "h", "l", "c")}
    return {k: np.asarray([b[k] for b in bars], dtype=float) for k in ("t", "o", "h", "l", "c")}


def atr_at_open(bars):
    """5m ATR14 使用前一根及更早的已收盘 K 线，不读取当前入场 bar。"""
    b = _arrays(bars)
    n = len(b["t"])
    tr = np.empty(n)
    tr[0] = b["h"][0] - b["l"][0]
    tr[1:] = np.maximum.reduce((b["h"][1:] - b["l"][1:],
                                np.abs(b["h"][1:] - b["c"][:-1]),
                                np.abs(b["l"][1:] - b["c"][:-1])))
    out = np.full(n, np.nan)
    for i in range(1, n):
        out[i] = float(np.mean(tr[max(0, i - 14):i]))
    return out


def align_signal_at_open(base_t, factor_t, factor_z, tf):
    """按信息可用时间前向对齐；5m/15m 信号均在下一交易开盘可用。"""
    tf_ms = {"5m": BAR_MS, "15m": 3 * BAR_MS}.get(tf)
    if tf_ms is None:
        raise ValueError(f"首版影子只支持原生 5m/15m，收到 {tf}")
    base_t = np.asarray(base_t, dtype=np.int64)
    available = np.asarray(factor_t, dtype=np.int64) + tf_ms
    z = np.asarray(factor_z, dtype=float)
    idx = np.searchsorted(available, base_t, side="right") - 1
    out = np.full(len(base_t), np.nan)
    ok = idx >= 0
    out[ok] = z[idx[ok]]
    return out


def _new_position(direction, price, atr, ts):
    d = int(direction)
    return {
        "dir": d, "initial_entry": float(price), "entry": float(price), "atr": float(atr),
        "entry_ts": int(ts), "size": FIRST_SIZE, "add_size": ADD_SIZE,
        "stop": price - d * INITIAL_STOP_ATR * atr,
        "add": price - d * ADD_ATR * atr,
        "tp1": price + d * TP_ATR[0] * atr,
        "tp2": price + d * TP_ATR[1] * atr,
        "tp3": price + d * TP_ATR[2] * atr,
        "add_done": False, "tp1_done": False, "tp2_done": False,
        "peak_mfe": 0.0, "last_improve_ts": int(ts),
        "gross": 0.0, "fee": FIRST_SIZE * FEE_TAKER_PCT,
        "turnover": FIRST_SIZE, "legs": [{"leg": "open", "size": FIRST_SIZE, "price": float(price)}],
    }


def _fill(pos, price, size, leg):
    if size <= 1e-12:
        return
    pos["gross"] += size * ((price / pos["entry"] - 1) * pos["dir"] * 100)
    pos["fee"] += size * FEE_TAKER_PCT
    pos["turnover"] += size
    pos["size"] -= size
    pos["legs"].append({"leg": leg, "size": float(size), "price": float(price)})


def _finish(pos, price, reason, ts):
    _fill(pos, float(price), pos["size"], reason)
    return {
        "dir": pos["dir"], "entry": pos["initial_entry"], "average_entry": pos["entry"],
        "exit": float(price), "entry_ts": pos["entry_ts"], "exit_ts": int(ts),
        "hold_minutes": (int(ts) - pos["entry_ts"]) / 60000,
        "reason": reason, "gross": pos["gross"], "fee": pos["fee"],
        "net": pos["gross"] - pos["fee"], "turnover": pos["turnover"],
        "add_done": pos["add_done"], "tp1_done": pos["tp1_done"], "tp2_done": pos["tp2_done"],
        "legs": pos["legs"],
    }


def _gap_or_level(bar_open, level, direction, adverse):
    """开盘越过触发价则按开盘，否则按触发价；adverse=True 用于止损/补仓。"""
    if adverse:
        crossed = (bar_open <= level) if direction > 0 else (bar_open >= level)
    else:
        crossed = (bar_open >= level) if direction > 0 else (bar_open <= level)
    return float(bar_open if crossed else level)


def simulate(signals, bars, direction, start=0, end=None):
    """单因子单币单仓模拟；signals 已经是各 5m 开盘时可用的原始 z。"""
    b = _arrays(bars)
    n = len(b["t"])
    end = n if end is None else min(int(end), n)
    start = max(0, int(start))
    sig = np.asarray(signals, dtype=float)
    if len(sig) != n:
        raise ValueError("信号与5m执行K线长度不一致")
    atr = atr_at_open(b)
    pos, done = None, []

    for i in range(start, end):
        o, h, l, c, ts = (float(b[k][i]) for k in ("o", "h", "l", "c", "t"))
        close_ts = int(ts) + BAR_MS
        s = float(sig[i]) if np.isfinite(sig[i]) else np.nan
        ss = float(np.clip(direction * s, -3, 3)) if np.isfinite(s) else np.nan
        exited_at_open = False

        if pos is not None:
            d = pos["dir"]
            hit_stop = l <= pos["stop"] if d > 0 else h >= pos["stop"]
            hit_tp3 = h >= pos["tp3"] if d > 0 else l <= pos["tp3"]
            stop_gap = o <= pos["stop"] if d > 0 else o >= pos["stop"]
            tp3_gap = o >= pos["tp3"] if d > 0 else o <= pos["tp3"]
            # 开盘跳空先按可成交开盘价结算；同根止损永远优先于止盈。
            if hit_stop and stop_gap:
                done.append(_finish(pos, o, "stop_gap", ts)); pos = None; exited_at_open = True
            elif hit_tp3 and tp3_gap:
                done.append(_finish(pos, o, "tp3_gap", ts)); pos = None; exited_at_open = True
            elif np.isfinite(ss) and np.sign(ss) == -d and abs(ss) >= REVERSAL_TH:
                done.append(_finish(pos, o, "signal_reversal", ts)); pos = None; exited_at_open = True

        if pos is None and not exited_at_open:
            if np.isfinite(ss) and abs(ss) >= ENTRY_TH and np.isfinite(atr[i]) and atr[i] > 0:
                pos = _new_position(int(np.sign(ss)), o, atr[i], int(ts))

        if pos is None:
            continue
        d = pos["dir"]
        hit_stop = l <= pos["stop"] if d > 0 else h >= pos["stop"]
        hit_tp3 = h >= pos["tp3"] if d > 0 else l <= pos["tp3"]
        if hit_stop:
            px = _gap_or_level(o, pos["stop"], d, adverse=True)
            done.append(_finish(pos, px, "stop", ts)); pos = None; continue
        if hit_tp3:
            px = _gap_or_level(o, pos["tp3"], d, adverse=False)
            done.append(_finish(pos, px, "tp3", ts)); pos = None; continue

        mfe = (c / pos["entry"] - 1) * d
        if mfe > pos["peak_mfe"] + STALL_STEP * pos["atr"] / pos["entry"]:
            pos["peak_mfe"] = mfe
            pos["last_improve_ts"] = close_ts
        if close_ts - pos["entry_ts"] >= HOLD_MIN * 60000:
            done.append(_finish(pos, c, "time_limit", close_ts)); pos = None; continue
        if production.SC_STALL_ON and mfe > FEE_RT and close_ts - pos["last_improve_ts"] > STALL_MIN * 60000:
            done.append(_finish(pos, c, "profit_stall", close_ts)); pos = None; continue

        # 与生产顺序一致：tp1、tp2、补仓。补仓只改均价，不重算固定止损/止盈。
        if not pos["tp1_done"] and (h >= pos["tp1"] if d > 0 else l <= pos["tp1"]):
            px = _gap_or_level(o, pos["tp1"], d, adverse=False)
            _fill(pos, px, pos["size"] * 0.5, "tp1")
            pos["tp1_done"] = True
            pos["stop"] = pos["entry"] * (1 + d * TP1_LOCK)
        if pos["tp1_done"] and not pos["tp2_done"] and (h >= pos["tp2"] if d > 0 else l <= pos["tp2"]):
            px = _gap_or_level(o, pos["tp2"], d, adverse=False)
            _fill(pos, px, pos["size"] * 0.5, "tp2")
            pos["tp2_done"] = True
            pos["stop"] = pos["tp1"]
        if pos["add_size"] > 0 and not pos["add_done"] and (l <= pos["add"] if d > 0 else h >= pos["add"]):
            px = _gap_or_level(o, pos["add"], d, adverse=True)
            new_size = pos["size"] + pos["add_size"]
            pos["entry"] = (pos["entry"] * pos["size"] + px * pos["add_size"]) / new_size
            pos["size"] = new_size
            pos["fee"] += pos["add_size"] * FEE_TAKER_PCT
            pos["turnover"] += pos["add_size"]
            pos["legs"].append({"leg": "add", "size": pos["add_size"], "price": px})
            pos["add_done"] = True

    if pos is not None:
        done.append(_finish(pos, float(b["c"][end - 1]), "segment_end", int(b["t"][end - 1]) + BAR_MS))
    return done


def metrics(trades):
    nets = np.asarray([t["net"] for t in trades], dtype=float)
    gross = float(sum(t["gross"] for t in trades))
    fee = float(sum(t["fee"] for t in trades))
    turnover = float(sum(t["turnover"] for t in trades))
    pos = nets[nets > 0]
    neg = nets[nets < 0]
    curve = np.concatenate(([0.0], np.cumsum(nets))) if len(nets) else np.asarray([0.0])
    dd = float(np.max(np.maximum.accumulate(curve) - curve)) if len(curve) else 0.0
    return {
        "trades": int(len(nets)), "wins": int(np.sum(nets > 0)),
        "win_rate": float(np.mean(nets > 0)) if len(nets) else None,
        "gross_sum": gross, "fee_sum": fee, "net_sum": float(np.sum(nets)),
        "net_mean": float(np.mean(nets)) if len(nets) else None,
        "profit_factor": float(np.sum(pos) / abs(np.sum(neg))) if len(neg) else None,
        "net_slip2_sum": float(np.sum(nets) - turnover * SLIP_BP[0] / 100),
        "net_slip5_sum": float(np.sum(nets) - turnover * SLIP_BP[1] / 100),
        "turnover": turnover, "max_drawdown_sum": dd,
        "add_trades": int(sum(t["add_done"] for t in trades)),
        "tp1_trades": int(sum(t["tp1_done"] for t in trades)),
        "tp2_trades": int(sum(t["tp2_done"] for t in trades)),
        "exit_reasons": dict(Counter(t["reason"] for t in trades)),
    }


def aggregate(parts):
    trades = [t for part in parts for t in part]
    return metrics(trades)


def load_candidates(db_path):
    conn = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        lifecycle = ("JOIN factor_lifecycle l ON f.id=l.id AND l.status!='retired'"
                     if "factor_lifecycle" in tables else "")
        return conn.execute(f"""SELECT f.id,f.name,f.formula,f.tf,r.per_day
            FROM factors f JOIN runnable r ON f.id=r.id {lifecycle}
            WHERE r.per_day>=96 AND f.tf IN ('5m','15m') ORDER BY f.id""").fetchall()
    finally:
        conn.close()


def _read_csv(name):
    return pd.read_csv(os.path.join(CACHE, name + ".csv"))


def build_inputs(fid, name, formula, tf, per_day):
    """返回双币原始z及5m执行K线；只使用缓存，不触发网络。"""
    out = {}
    fund, oi = {}, {}
    for sym in ("BTCUSDT", "ETHUSDT"):
        base = _read_csv(f"bn_{sym}_5m")
        try:
            fs = _read_csv(f"bn_{sym}_fund")
            os_ = _read_csv(f"bn_{sym}_oi")
        except Exception:
            fs = pd.DataFrame({"t": [], "r": []}); os_ = pd.DataFrame({"t": [], "v": []})
        fund[sym], oi[sym] = fs, os_
        out[sym] = {"bars": base, "layout": walk_forward_slices(len(base), HOLD_MIN // 5)}
    if any(v["layout"] is None for v in out.values()):
        raise ValueError("5m样本不足，无法切分三段扩张验证")

    ratios = {}
    for source_tf in {tf}:
        kb, ke = _read_csv(f"bn_BTCUSDT_{source_tf}"), _read_csv(f"bn_ETHUSDT_{source_tf}")
        mb = kb[["t", "c"]].rename(columns={"c": "b"})
        me = ke[["t", "c"]].rename(columns={"c": "e"})
        rr = pd.merge_asof(mb.sort_values("t"), me.sort_values("t"), on="t")
        ratios[source_tf] = pd.DataFrame({"t": rr["t"], "r": rr["e"] / rr["b"]})

    for sym in out:
        df = _read_csv(f"bn_{sym}_{tf}")
        env = selector.build_env(df, fund[sym], oi[sym], ratios[tf])
        src = selector.compile_formula(formula, per_day)
        if "TODZ(" in src:
            raise ValueError("TODZ不支持")
        fac = selector.eval_factor(src, env)
        if fac is None or len(fac) != len(df) or np.isnan(fac).all():
            raise ValueError("因子无法计算")
        z = selector.roll_z(fac, 200)
        out[sym]["signal"] = align_signal_at_open(out[sym]["bars"]["t"].to_numpy(dtype=np.int64),
                                                   env["t"], z, tf)
    return out


def _clean(value):
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return None if not np.isfinite(value) else round(float(value), 8)
    return value


def _atomic_json(path, payload):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(_clean(payload), fp, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def run(csv_path=DEFAULT_CSV, json_path=DEFAULT_JSON):
    verify_production_contract()
    candidates = load_candidates(os.path.join(DATA_DIR, "factors.db"))
    rows, reports = [], []
    for number, (fid, name, formula, tf, per_day) in enumerate(candidates, 1):
        print(f"[{number}/{len(candidates)}] {fid} {name} {tf}", flush=True)
        try:
            inputs = build_inputs(fid, name, formula, tf, per_day)
            fold_dirs, fold_train, val_parts = [], [], []
            for fold_i in range(3):
                plus_train, minus_train = [], []
                fold_plus, fold_minus = [], []
                for sym, item in inputs.items():
                    fold = item["layout"]["folds"][fold_i]
                    tr0, tr1 = fold["train_start"], fold["train_end"]
                    plus = simulate(item["signal"], item["bars"], +1, tr0, tr1)
                    minus = simulate(item["signal"], item["bars"], -1, tr0, tr1)
                    plus_train.extend(plus); minus_train.extend(minus)
                    fold_plus.append(metrics(plus)); fold_minus.append(metrics(minus))
                plus_net = metrics(plus_train)["net_sum"]
                minus_net = metrics(minus_train)["net_sum"]
                direction = 1 if plus_net >= minus_net else -1
                fold_dirs.append(direction)
                fold_train.append({"plus_net": plus_net, "minus_net": minus_net})
                for sym_index, (sym, item) in enumerate(inputs.items()):
                    fold = item["layout"]["folds"][fold_i]
                    trades = simulate(item["signal"], item["bars"], direction,
                                      fold["val_start"], fold["val_end"])
                    val_parts.append(trades)
                    rows.append({"id": fid, "name": name, "tf": tf, "phase": "validation",
                                 "fold": fold_i + 1, "sym": sym, "direction": direction,
                                 "train_net_long_this_sym": fold_plus[sym_index]["net_sum"],
                                 "train_net_short_this_sym": fold_minus[sym_index]["net_sum"],
                                 "train_net_long_both": plus_net, "train_net_short_both": minus_net,
                                 **metrics(trades)})
            # 最终25%仅报告，方向固定采用第三折训练结果，绝不读取测试表现调方向。
            direction = fold_dirs[-1]
            test_parts = []
            for sym, item in inputs.items():
                start = item["layout"]["test_start"]
                trades = simulate(item["signal"], item["bars"], direction, start, len(item["bars"]))
                test_parts.append(trades)
                rows.append({"id": fid, "name": name, "tf": tf, "phase": "test_report_only",
                             "fold": 4, "sym": sym, "direction": direction, **metrics(trades)})
            validation = aggregate(val_parts)
            test = aggregate(test_parts)
            reports.append({"id": fid, "name": name, "tf": tf, "status": "evaluated",
                            "fold_directions": fold_dirs,
                            "direction_stable": len(set(fold_dirs)) == 1,
                            "fold_train": fold_train, "validation": validation, "test_report_only": test,
                            "all_six_validation_slices_positive": all(
                                metrics(p)["trades"] > 0 and metrics(p)["net_sum"] > 0 for p in val_parts)})
        except Exception as exc:
            rows.append({"id": fid, "name": name, "tf": tf, "phase": "error", "error": str(exc)})
            reports.append({"id": fid, "name": name, "tf": tf, "status": "error", "error": str(exc)})

    os.makedirs(os.path.dirname(csv_path) or ".", exist_ok=True)
    tmp_csv = csv_path + ".tmp"
    pd.DataFrame(rows).to_csv(tmp_csv, index=False, encoding="utf-8-sig")
    os.replace(tmp_csv, csv_path)
    evaluated = [r for r in reports if r["status"] == "evaluated"]
    summary = {
        "generated_at_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "research_only": True, "production_promotion": False,
        "scope": "未清退且runnable的原生5m/15m超短候选；不含SC15变体，不恢复僵尸因子",
        "candidate_count": len(candidates), "evaluated_count": len(evaluated),
        "error_count": len(reports) - len(evaluated), "csv_rows": len(rows),
        "validation_all_six_positive_count": sum(r["all_six_validation_slices_positive"] for r in evaluated),
        "holdout_positive_count": sum((r["test_report_only"]["trades"] > 0 and
                                       r["test_report_only"]["net_sum"] > 0) for r in evaluated),
        "direction_unstable_count": sum(not r["direction_stable"] for r in evaluated),
        "contract": production_contract(), "production_hashes": PRODUCTION_HASHES,
        "data_limitations": [
            "复用bn命名缓存；云端降级时它可能实际是OKX或Bybit，本影子不是独立双源验证。",
            "5m OHLC无法还原真实tick顺序；同根止损优先，跳空按开盘，属于保守近似而非逐tick复刻。",
            "只匹配持仓规则；不模拟ETH更高入场阈、趋势过滤、追单、连亏暂停、防御闸门和组合仓位。",
            "最终25%只读报告不得用于调方向、调参数、排序、入选或生产转正。",
        ],
        "factors": reports,
    }
    _atomic_json(json_path, summary)
    print(json.dumps({k: summary[k] for k in ("candidate_count", "evaluated_count", "error_count",
          "validation_all_six_positive_count", "holdout_positive_count", "direction_unstable_count")},
          ensure_ascii=False), flush=True)
    print(f"已保存 {csv_path} 和 {json_path}", flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", default=DEFAULT_CSV)
    parser.add_argument("--json", default=DEFAULT_JSON)
    args = parser.parse_args()
    run(args.csv, args.json)


if __name__ == "__main__":
    main()
