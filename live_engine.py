# -*- coding: utf-8 -*-
"""live_engine.py — 云端 24h 波段/日内交易引擎（GitHub Actions 每 15 分钟运行）

根治问题（2026-09-06）：
  旧架构三个引擎全部跑在浏览器里，页面关了策略就失明——止损/止盈/反转平仓都不会执行，
  8-29 追空开在全天最低点、浮盈回吐无人管，都是这个病根。
  本脚本把【波段 + 日内】两个引擎完整搬到云端：信号计算、仓位管理、止盈止损全部
  在 GitHub Actions 上每 15 分钟执行一次，状态持久化在 data/live_state.json 随仓库提交，
  网页只负责展示（超短线 5m 周期不适合 Actions 频率，仍留在浏览器端）。

与网页版完全一致的逻辑（逐行移植自 BTC_ETH实时策略信号.html）：
  computeSignal / computeIntraday / dynComputeAll / swingKelly / intraRegimeGate /
  computeDefense / macroGate / timeGate / defGate / tradeEngine / tradeEngineIntra /
  armUpdate / chaseCheck

新增（2026-09-06，根治"波段有利润不跑、持有过久"）：
  SW_TRAIL_ARM_ATR   浮盈 ≥ 0.5×ATR 激活回撤保护（此前 0~1×ATR 的浮盈完全裸奔）
  SW_TRAIL_GIVEBACK  浮盈从峰值回吐 ≥50% → 平仓落袋
  SW_TIME_STOP_DAYS  持仓 ≥5 天仍未达止盈1 → 止损上移至成本（日内早有此规则，波段漏加）
  SW_MAX_HOLD_DAYS   持仓 ≥15 天 → 市价强平（杜绝无限期僵尸持仓）
"""
import os, sys, json, time, math, argparse
import requests
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dsl  # noqa: E402  复用云端因子公式函数库（HMA/RSI/ATR...）
from trade_costs import (accrue_trade_funding, init_trade_costs, record_partial_exit,
                         record_trade_leg, settle_trade_close)  # noqa: E402
try:
    import structure as stmod   # noqa: E402  市场结构识别（OB订单块/FVG/摆动点）
except Exception:
    stmod = None

# ===================== 配置 =====================
STATE_PATH   = os.environ.get("LIVE_STATE", "data/live_state.json")
SELECT_PATH  = "data/factor5000/selected_top500.json"
SYMS         = ["BTC", "ETH"]
BN_SYMS      = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}
OKX_INST     = {"BTC": "BTC-USDT-SWAP", "ETH": "ETH-USDT-SWAP"}

BN_HOSTS = ["https://fapi.binance.com", "https://fapi1.binance.com", "https://fapi2.binance.com",
            "https://fapi3.binance.com", "https://fapi4.binance.com"]
OKX = "https://www.okx.com"
S = requests.Session(); S.headers.update({"User-Agent": "Mozilla/5.0"})

# —— 波段新增保护规则（见文件头注释） ——
SW_TRAIL_ARM_ATR   = 0.5   # 浮盈达到 0.5×ATR 激活回撤保护
SW_TRAIL_GIVEBACK  = 0.5   # 从峰值回吐 50% 平仓（TAPER_GIVEBACK 开启时被递减比例替代）
SW_TIME_STOP_DAYS  = 5     # ≥5 天未达止盈1 → 止损移成本
SW_MAX_HOLD_DAYS   = 15    # ≥15 天 → 强平

# —— 结构化止盈止损（2026-09-21，structure.py；根治"有盈利保护不住"） ——
STRUCT_ON        = False   # 开仓止损锚定结构位——2026-09-21回测否定（止损次数翻倍），保留代码备用
STRUCT_TP_ALIGN  = True    # 止盈位与前方反向结构区对齐（到结构位先落袋）
LADDER_LOCK_ON   = True    # 阶梯锁利：浮盈≥1/2/3×ATR → 止损→成本/锁1ATR/吊灯(峰值-1.5ATR)
TAPER_GIVEBACK   = True    # 递减回吐：峰值<1/2/3/≥3×ATR 允许回吐 60/45/35/25%（替代一刀切50%）
STRUCT_TRAIL_ON  = True    # 结构跟随：新的同向结构位形成时止损跟上（只向盈利方向）
STRUCT_SHADOW    = False   # 2026-09-28 用户定案转实盘：实盘9笔复盘+2.03pp、250天/近60天动量代理回测均优于旧规则
# —— 可调参数（回测扫参与生产微调共用） ——
STOP_MIN_ATR     = 0.8     # 结构止损最近距离（防噪声扫损）
STOP_MAX_ATR     = 2.5     # 结构止损最远距离（超过则回退1.5×ATR经典止损）
LAD_T1, LAD_T2, LAD_T3 = 1.0, 2.0, 3.0   # 阶梯触发档（×ATR）
LAD_LOCK2        = 1.0     # 第二档锁定利润（×ATR）
CHAND_K          = 1.5     # 吊灯：峰值价 - CHAND_K×ATR
GB_TIERS         = (0.60, 0.45, 0.35, 0.25)   # 峰值<1/<2/<3/≥3×ATR 的允许回吐比例
GB_ARM_ATR       = 1.5     # 回撤保护启动门槛（回测定案：0.5太敏感掐死小浮盈，1.5让阶梯锁利先干活）

# —— 超短线顺势回调通道（2026-09-22）：根治"单边市零开单"——4h单边趋势里，5m回踩VWAP/EMA20企稳时顺趋势开仓 ——
# 2026-10-29 关停定论：回调影子新版完整跟踪 29 笔胜率62%但净-1.58%（PF0.62），开头3连胜是趋势段假象，
# 样本量足够，不再观察。历史数据保留在 sc_pbshadow.done 供以后复盘。
SC_PULLBACK_ON     = False
SC_PULLBACK_SHADOW = True    # 影子模式：不真开仓；2026-10-12 起升级为完整持仓跟踪（sc_pbshadow.done 记录净盈亏）

# —— 双向权限与连亏保护（2026-09-22 用户定案：三模式双向开仓，因子定方向，不许连亏） ——
SC_TREND_FILTER    = "weaken"  # 单边市逆势单：block=硬拦截 / weaken=降权放行（更强信号+半仓）
SC_CT_MIN          = 2.5       # 逆势单信号强度下限（2026-09-23 用户从2.0上调；顺势单仍 1.2）
SC_CT_SIZE         = 0.5       # 逆势单仓位倍率
# —— 分模式连亏暂停（2026-09-23 用户定案：各模式独立计数、独立暂停时长） ——
SW_STREAK_N, SW_STREAK_H = 2, 12   # 波段：连续止损2次 → 暂停开新仓12小时
ID_STREAK_N, ID_STREAK_H = 3, 6    # 日内：连续止损3次 → 暂停开新仓6小时
SC_STREAK_N, SC_STREAK_H = 3, 2    # 超短线：连续止损3次 → 暂停开新仓2小时

# —— 利润巡航评估系统（仅超短线，2026-09-23 用户定案） ——
# 浮盈已覆盖往返手续费后，若 SC_STALL_MIN 分钟内浮盈没有再创新高（"明显利润"=再涨 SC_STALL_STEP×ATR5），
# 判定盈利停滞 → 直接平仓保护利润
SC_STALL_ON   = True
SC_FEE_RT     = 0.001   # 往返手续费约0.1%（按名义本金折算成价格涨跌比例）
LIVE_SLIPPAGE_PCT = 0.02  # 真实模拟账本每成交腿计2bp估算滑点；单独列示，不冒充实际滑点
SC_STALL_MIN  = 10      # 盈利停滞观察窗（分钟）
SC_STALL_STEP = 0.2     # "明显利润"阈值：浮盈峰值需再涨0.2×ATR5才重置计时
SC_HOLD_MIN   = 60      # 超短线限时（2026-09-28 用户定案改回60分钟：9-18~27二十五笔回测 60>45 约+0.8pp）

# —— 超短线补仓 P0（2026-12-21）：首单规则不变，真实自动补仓暂停 ——
# 近期补仓样本不足以为永久删除定论，因此同时保留 ALWAYS / CONDITIONAL 两条完整影子；
# 真实不补仓是第三组。条件组只在首次触及补价位时评估，失败后本回合不再追补。
SC_REAL_ADD_ON = False
SC_ADD_SHADOW_ON = True
SC_EXEC_LOG_MAX = 1500

# —— 反向单（2026-09-28 用户定案：可以开，但严格拦截把握低的） ——
# 逆势信号被趋势过滤器拦截时：把握高（4h趋势强度≥REV_TSTR_MIN×ATR）→ 顺趋势反向开，半仓+过追单检查；
# 把握低 → 严格只拦不开，继续记 🔮影子 供对照
REV_OPEN_ON   = True
REV_TSTR_MIN  = 2.5     # 把握高门槛：4h 趋势强度（×ATR）
REV_SIZE      = 0.5     # 反向单仓位倍率（半仓）
# ④上岗（2026-10-14 用户定案"让他上岗"）：中趋势带 [REV2_TSTR_MIN, REV_TSTR_MIN) 不再只拦不开，
# 逆势信号被拦时顺趋势轻仓开第一手，纪律（追单/闸门/连亏/冷静期）与高门槛带完全一致
REV2_ON       = True
REV2_TSTR_MIN = 1.8     # 中门槛带下沿（trending 判定是 1.5，留 0.3 缓冲避开趋势萌芽噪音）
REV2_SIZE     = 0.25    # 轻仓试单：1/4 仓（高门槛带的一半）

# —— 止损后再入场升门槛（2026-09-30 回测定案：12天重放 总盈亏-0.6pp噪声内、盈亏比1.08→1.14、盈利因子2.29→2.58） ——
# 超短线止损后 SC_REENTRY_H 小时内同方向再开仓，信号门槛 1.2 → SC_REENTRY_TH（专防治损后复仇式连环开仓）
SC_REENTRY_H  = 2
SC_REENTRY_TH = 1.618

# 防御层灵敏度（与网页 standard 档一致）
DEFTH = dict(nr7=0.14, fundZ=2.0, pinZ=2.5, pinVol=1.5, taker=0.03,
             crush=0.40, shift=0.25, corr=0.50, oi=-0.02)

# 宏观事件日历（与网页一致，有效期至 2026 年底，UTC 毫秒）
MACRO_EVENTS = [
    ("非农就业",        "2026-09-04T12:30:00Z"),
    ("CPI",             "2026-09-11T12:30:00Z"),
    ("FOMC利率决议+SEP", "2026-09-16T18:00:00Z"),
    ("非农就业",        "2026-10-02T12:30:00Z"),
    ("CPI",             "2026-10-14T12:30:00Z"),
    ("FOMC利率决议",    "2026-10-28T18:00:00Z"),
    ("非农就业",        "2026-11-06T13:30:00Z"),
    ("CPI",             "2026-11-10T13:30:00Z"),
    ("非农就业",        "2026-12-04T13:30:00Z"),
    ("FOMC利率决议+SEP", "2026-12-09T19:00:00Z"),
    ("CPI",             "2026-12-10T13:30:00Z"),
]

# ===================== 数学工具（与网页同定义） =====================
def mean(a): return float(np.mean(a)) if len(a) else float("nan")
def std(a):  return float(np.std(a)) if len(a) else float("nan")          # 总体std，同JS
def clamp(x, a, b): return min(b, max(a, x))

def z_last(s, w=60):
    x = [v for v in s if v is not None and np.isfinite(v)][-w:]
    if not x: return 0.0
    m, sd = mean(x), std(x)
    return (s[-1] - m) / (sd or 1e-12)

def roll_mean(a, w):
    return pd.Series(a, dtype=float).rolling(w).mean().tolist()

def atr14(h, l, c):
    t = []
    for i in range(1, len(c)):
        t.append(max(h[i]-l[i], abs(h[i]-c[i-1]), abs(l[i]-c[i-1])))
    return mean(t[-14:])

def corr(a, b):
    n = min(len(a), len(b))
    if n < 3: return 0.0
    a, b = np.asarray(a[-n:], float), np.asarray(b[-n:], float)
    sa, sb = a.std(), b.std()
    if sa == 0 or sb == 0: return 0.0
    return float(np.corrcoef(a, b)[0, 1])

def bj_str(ms=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime((ms or now_ms())/1000 + 8*3600))

def now_ms(): return int(time.time()*1000)

# ===================== 数据拉取（币安5镜像 + OKX全量兜底） =====================
def _get(base, path, params=None, retries=2, timeout=20):
    last = None
    for i in range(retries):
        try:
            r = S.get(base+path, params=params, timeout=timeout)
            if r.status_code == 200: return r.json()
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = e
        time.sleep(1.5*(i+1))
    raise RuntimeError(f"GET {base}{path} failed: {last}")

def bn_get(path, params=None):
    last = None
    for h in BN_HOSTS:
        try: return _get(h, path, params)
        except Exception as e: last = e
    raise RuntimeError(f"币安5镜像全部不可用: {path} ({last})")

def okx_candles(inst, bar, need):
    out, after = [], ""
    while len(out) < need:
        j = _get(OKX, f"/api/v5/market/candles?instId={inst}&bar={bar}&limit=300{after}", timeout=15)
        d = j.get("data") or []
        if not d: break
        out += d
        if len(d) < 300: break
        after = "&after=" + d[-1][0]
    out.reverse()
    return out

def fetch_binance(sym):
    s = BN_SYMS[sym]
    k    = bn_get("/fapi/v1/klines", {"symbol": s, "interval": "1d", "limit": 500})
    f    = bn_get("/fapi/v1/fundingRate", {"symbol": s, "limit": 1000})
    k1h  = bn_get("/fapi/v1/klines", {"symbol": s, "interval": "1h", "limit": 1500})
    k4h  = bn_get("/fapi/v1/klines", {"symbol": s, "interval": "4h", "limit": 1500})
    k15  = bn_get("/fapi/v1/klines", {"symbol": s, "interval": "15m", "limit": 1500})
    k5   = bn_get("/fapi/v1/klines", {"symbol": s, "interval": "5m", "limit": 1500})
    try: oi   = bn_get("/futures/data/openInterestHist", {"symbol": s, "period": "5m", "limit": 100})
    except Exception: oi = []
    try: oi1h = bn_get("/futures/data/openInterestHist", {"symbol": s, "period": "1h", "limit": 500})
    except Exception: oi1h = []
    # 2026-10-29 用户要求"做单位置与实盘对齐"：现价从1h K线收盘价改为合约实时ticker，
    # 消除 K 线收盘与盘口之间的时间差；ticker 不可达时回退 K 线收盘价
    try:
        now_px = float(bn_get("/fapi/v1/ticker/price", {"symbol": s})["price"])
    except Exception:
        now_px = float(k1h[-1][4])
    return {
        "close": [float(x[4]) for x in k], "high": [float(x[2]) for x in k],
        "low": [float(x[3]) for x in k],   "vol": [float(x[5]) for x in k],
        "open1d": [float(x[1]) for x in k], "tb1d": [float(x[9]) for x in k],
        "t1d": [int(x[0]) for x in k],
        "fund": [{"t": int(x["fundingTime"]), "r": float(x["fundingRate"])} for x in f],
        "h1": [{"t": int(x[0]), "c": float(x[4])} for x in k1h],
        "now": now_px,
        "k1h": {"t": [int(x[0]) for x in k1h], "o": [float(x[1]) for x in k1h],
                "h": [float(x[2]) for x in k1h], "l": [float(x[3]) for x in k1h],
                "c": [float(x[4]) for x in k1h], "v": [float(x[5]) for x in k1h],
                "tb": [float(x[9]) for x in k1h]},
        "h4": {"t": [int(x[0]) for x in k4h], "o": [float(x[1]) for x in k4h],
               "h": [float(x[2]) for x in k4h], "l": [float(x[3]) for x in k4h],
               "c": [float(x[4]) for x in k4h], "v": [float(x[5]) for x in k4h],
               "tb": [float(x[9]) for x in k4h]},
        "k15": [{"t": int(x[0]), "o": float(x[1]), "h": float(x[2]), "l": float(x[3]),
                 "c": float(x[4]), "v": float(x[5]), "tb": float(x[9])} for x in k15],
        "k5": [{"t": int(x[0]), "o": float(x[1]), "h": float(x[2]), "l": float(x[3]),
                "c": float(x[4]), "v": float(x[5]), "tb": float(x[9])} for x in k5],
        "oi":   [{"t": int(x["timestamp"]), "v": float(x["sumOpenInterest"])} for x in (oi or [])],
        "oi1h": [{"t": int(x["timestamp"]), "v": float(x["sumOpenInterest"])} for x in (oi1h or [])],
    }

def fetch_okx_full(sym):
    """币安全镜像不可达时的 OKX 兜底（tb 以 v/2 填充，taker 类因子降级中性）"""
    inst = OKX_INST[sym]; ccy = inst.split("-")[0]
    k   = okx_candles(inst, "1Dutc", 500)
    k1h = okx_candles(inst, "1H", 1500)
    k4h = okx_candles(inst, "4H", 1500)
    k15 = okx_candles(inst, "15m", 1500)
    k5  = okx_candles(inst, "5m", 1500)
    if not (k and k1h and k4h and k5): raise RuntimeError("OKX 兜底数据不完整")
    try: f = _get(OKX, f"/api/v5/public/funding-rate-history?instId={inst}&limit=100", timeout=15)
    except Exception: f = {"data": []}
    try: oi = _get(OKX, f"/api/v5/rubik/stat/contracts/open-interest-volume?ccy={ccy}&period=5m", timeout=15)
    except Exception: oi = {"data": []}
    try: oi1h = _get(OKX, f"/api/v5/rubik/stat/contracts/open-interest-volume?ccy={ccy}&period=1H", timeout=15)
    except Exception: oi1h = {"data": []}
    A = lambda a: [{"t": int(x[0]), "o": float(x[1]), "h": float(x[2]), "l": float(x[3]),
                    "c": float(x[4]), "v": float(x[5]), "tb": float(x[5])/2} for x in a]
    K1, K4, K15, K5 = A(k1h), A(k4h), A(k15), A(k5)
    # 兜底路径同样用实时ticker（OKX永续最新价），保持与币安路径口径一致
    try:
        now_okx = float(_get(OKX, f"/api/v5/market/ticker?instId={inst}", timeout=15)["data"][0]["last"])
    except Exception:
        now_okx = K1[-1]["c"] if K1 else 0
    return {
        "close": [float(x[4]) for x in k], "high": [float(x[2]) for x in k],
        "low": [float(x[3]) for x in k],   "vol": [float(x[5]) for x in k],
        "open1d": [float(x[1]) for x in k], "tb1d": [float(x[5])/2 for x in k],
        "t1d": [int(x[0]) for x in k],
        "fund": [{"t": int(x["fundingTime"]), "r": float(x["fundingRate"])}
                 for x in reversed(f.get("data") or [])],
        "h1": [{"t": x["t"], "c": x["c"]} for x in K1],
        "now": now_okx,
        "k1h": {kk: [x[kk] for x in K1] for kk in ("t","o","h","l","c","v","tb")},
        "h4":  {kk: [x[kk] for x in K4] for kk in ("t","o","h","l","c","v","tb")},
        "k15": K15, "k5": K5,
        "oi":   [{"t": int(x[0]), "v": float(x[1])} for x in reversed(oi.get("data") or [])],
        "oi1h": [{"t": int(x[0]), "v": float(x[1])} for x in reversed(oi1h.get("data") or [])],
        "srcOKX": True,
    }

def fetch_one(sym):
    try: return fetch_binance(sym)
    except Exception as e:
        print(f"  ⚠️ {sym} 币安不可达({e})，切 OKX 兜底", flush=True)
        return fetch_okx_full(sym)

# ===================== 动态因子层（移植 dynComputeAll） =====================
def asof_arr(t_arr, aux_t, aux_v):
    """移植 dynAsof：把 aux 序列按时间戳前向对齐到 t_arr"""
    out = np.full(len(t_arr), np.nan)
    if not len(aux_t): return out
    s = pd.Series(np.asarray(aux_v, float), index=pd.to_datetime(aux_t, unit="ms"))
    return s.reindex(pd.to_datetime(t_arr, unit="ms"), method="ffill").values

def resample_k(k, step):
    out = []
    for i in range(0, len(k)-step+1, step):
        seg = k[i:i+step]
        out.append({"t": seg[0]["t"], "o": seg[0]["o"],
                    "h": max(x["h"] for x in seg), "l": min(x["l"] for x in seg),
                    "c": seg[-1]["c"], "v": sum(x["v"] for x in seg),
                    "tb": sum(x.get("tb", x["v"]*0.5) for x in seg)})
    return out

def mk_env(k_arr, fund, oi1h, ratio_c):
    """移植 dynMkEnv"""
    n = len(k_arr)
    t  = np.array([x["t"] for x in k_arr], dtype=np.int64)
    c  = np.array([x["c"] for x in k_arr], float)
    o  = np.array([x.get("o", x["c"]) for x in k_arr], float)
    h  = np.array([x["h"] for x in k_arr], float)
    l  = np.array([x["l"] for x in k_arr], float)
    v  = np.array([x["v"] for x in k_arr], float)
    tb = np.array([x.get("tb", x["v"]*0.5) for x in k_arr], float)
    fund_a = asof_arr(t, [x["t"] for x in (fund or [])], [x["r"] for x in (fund or [])])
    oi_a   = asof_arr(t, [x["t"] for x in (oi1h or [])], [x["v"] for x in (oi1h or [])])
    ret = np.concatenate([[np.nan], c[1:]/c[:-1]-1])
    day = (t//86400000).astype(float)
    tod = ((t//60000) % 1440).astype(float)
    tp = (h+l+c)/3
    pv = pd.Series(tp*v).groupby(day).cumsum().values
    vv = pd.Series(v).groupby(day).cumsum().values
    with np.errstate(divide="ignore", invalid="ignore"):
        vwap = pv/vv
    ratio = np.array(ratio_c, float) if ratio_c is not None else np.full(n, np.nan)
    return dict(c=c, o=o, h=h, l=l, v=v, tb=tb, t=t, fund=fund_a, oi_=oi_a,
                ratio=ratio, ret=ret, vwap=vwap, tod=tod, day=day, ABS=np.abs)

def tf_key(tf):
    if "15m" in tf: return "m15"
    if "5m" in tf or "1m" in tf or "3m" in tf: return "m5"
    if "30m" in tf: return "m30"
    if "8h" in tf: return "h8"
    if "4h" in tf: return "h4"
    if "1d" in tf or "日" in tf: return "d1"
    return "h1"

def eval_factor(src, env):
    g = {k: getattr(dsl, k) for k in dir(dsl) if not k.startswith("_")}
    g.update(env); g["np"] = np
    exec(compile(src, "<f>", "exec"), g)
    out = g.get("OUT")
    if out is None: return None
    arr = np.asarray(out, dtype=float) if np.ndim(out) else np.full(len(env["c"]), float(out))
    return arr if len(arr) == len(env["c"]) else None

def roll_z200(arr):
    """移植 dynRollZ(arr,200)：滑窗200、最少30个有效值、总体std、截断±4"""
    s = pd.Series(arr, dtype=float)
    m = s.rolling(200, min_periods=30).mean()
    sd = s.rolling(200, min_periods=30).std(ddof=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        z = ((s-m)/sd).clip(-4, 4)
    return z.values

# ===================== 日内因子快速降权影子（2026-10-29，用户批"先挂影子"） =====================
# 背景：10月日内77个因子中59个近期IC与全期反号（regime切换快），每日05:56重选有最长1天滞后。
# 影子规则：每个15分钟tick，对日内每个因子现算近3日IC（dir调整、前向4根K线收益），
# 反号因子当日权重立即减半 → 合成"对照分" altScore。实盘合成一分不动，
# 只在 state["id_fastshadow"]["log"] 记录 生产分/对照分/价格，攒数据比较两条分的预测力。
ID_FASTSHADOW_ON = True

def _recent_ic(arr, c, ts, dirn, days=3, fw=4):
    """近 days 天窗口内 dir*因子值 与 前向fw根收益 的相关系数；样本不足返回None"""
    n = len(arr)
    if n < 40 or n != len(c) or n != len(ts): return None
    cutoff = ts[-1] - days*86400000
    xs, ys = [], []
    for i in range(n-fw):
        if ts[i] < cutoff: continue
        a = arr[i]
        if not np.isfinite(a) or c[i] <= 0: continue
        xs.append(dirn*a); ys.append(c[i+fw]/c[i]-1)
    if len(xs) < 20: return None
    x = np.asarray(xs); y = np.asarray(ys)
    if x.std() < 1e-12 or y.std() < 1e-12: return None
    return float(np.corrcoef(x, y)[0, 1])

def valid_factor_weight(f):
    """非法/非有限权重或方向不得参与合成；NaN绝不能经clamp变成-3强空信号。"""
    try:
        w, d = float(f.get("w")), float(f.get("dir"))
        return (w, d) if np.isfinite(w) and np.isfinite(d) and w > 0 and d != 0 else None
    except (TypeError, ValueError):
        return None

def dyn_compute_all(bn, dyn500):
    """移植 dynComputeAll：返回 {sym: {sw,id,os,sc:{score,live,total,top}, swSeries,idSeries, ns}}"""
    out = {}
    cat_key = {"波段": "sw", "日内": "id", "超跌超涨防护": "os", "超短线": "sc"}
    selected = (dyn500 or {}).get("selected", {})
    rB, rE = bn.get("BTC"), bn.get("ETH")
    for k in SYMS:
        d = bn.get(k)
        if not d: continue
        kD1 = [{"t": d["t1d"][i], "o": d["open1d"][i], "h": d["high"][i], "l": d["low"][i],
                "c": d["close"][i], "v": d["vol"][i], "tb": d["tb1d"][i]} for i in range(len(d["close"]))]
        kH4 = [{"t": d["h4"]["t"][i], "o": d["h4"]["o"][i], "h": d["h4"]["h"][i], "l": d["h4"]["l"][i],
                "c": d["h4"]["c"][i], "v": d["h4"]["v"][i], "tb": d["h4"]["tb"][i]} for i in range(len(d["h4"]["t"]))]
        kH1 = [{"t": d["k1h"]["t"][i], "o": d["k1h"]["o"][i], "h": d["k1h"]["h"][i], "l": d["k1h"]["l"][i],
                "c": d["k1h"]["c"][i], "v": d["k1h"]["v"][i], "tb": d["k1h"]["tb"][i]} for i in range(len(d["k1h"]["t"]))]
        k15, k5 = d["k15"], d["k5"]

        def ratio_for(k_arr, tfk):
            if not (rB and rE): return None
            def get_k(dd):
                if tfk == "d1": return [{"t": dd["t1d"][i], "c": dd["close"][i]} for i in range(len(dd["close"]))]
                if tfk == "h4": return [{"t": dd["h4"]["t"][i], "c": dd["h4"]["c"][i]} for i in range(len(dd["h4"]["t"]))]
                if tfk == "h1": return [{"t": dd["k1h"]["t"][i], "c": dd["k1h"]["c"][i]} for i in range(len(dd["k1h"]["t"]))]
                if tfk == "m15": return dd["k15"]
                return dd["k5"]
            mB = {x["t"]: x["c"] for x in get_k(rB)}
            mE = {x["t"]: x["c"] for x in get_k(rE)}
            return [ (mE[x["t"]]/mB[x["t"]]) if (x["t"] in mE and mB.get(x["t"])) else np.nan for x in k_arr ]

        envs = {}
        def mk(k_arr, tfk):
            if not len(k_arr): return None
            return mk_env(k_arr, d["fund"], d["oi1h"], ratio_for(k_arr, tfk))
        envs["d1"]  = mk(kD1, "d1");  envs["h4"] = mk(kH4, "h4")
        envs["h8"]  = mk(resample_k(kH4, 2), "h4") if len(kH4) else None
        envs["h1"]  = mk(kH1, "h1") if len(kH1) else None
        envs["m30"] = mk(resample_k(k15, 2), "m15") if len(k15) else None
        envs["m15"] = mk(k15, "m15") if len(k15) else None
        envs["m5"]  = mk(k5, "m5") if len(k5) else None
        out[k] = {"envs": envs}

        for cat in ("波段", "日内", "超跌超涨防护", "超短线"):
            pool = selected.get(cat, [])
            grid = envs["m15"] if cat == "日内" else envs["m5"] if cat == "超短线" else envs["d1"] if cat == "波段" else None
            ssum = wsum = 0.0; live = 0; top = []
            ssum2 = wsum2 = 0.0; derated = 0          # 快速降权影子累加器（仅日内）
            acc = wacc = None
            for f in pool:
                fw = valid_factor_weight(f)
                if fw is None: continue
                fw, fd = fw
                env = envs.get(tf_key(f.get("tf", "")))
                if env is None or len(env["c"]) < 60: continue
                try:
                    arr = eval_factor(f["src"], env)
                    if arr is None or not len(arr): continue
                    last = arr[-1]
                    if not np.isfinite(last): continue
                    tail = arr[np.isfinite(arr)][-200:]
                    if len(tail) < 30: continue
                    m, sd = float(np.mean(tail)), float(np.std(tail))
                    z = clamp((last-m)/(sd or 1e-12), -4, 4)
                    if not np.isfinite(z): continue
                except Exception:
                    continue
                contrib = fd*z*fw
                ssum += contrib; wsum += fw; live += 1
                if ID_FASTSHADOW_ON and cat == "日内":   # 影子：近3日IC反号 → 当日权重减半
                    w2 = fw
                    ic = _recent_ic(arr, env["c"], env["t"], fd)
                    if ic is not None and ic < 0:
                        w2 = fw*0.5; derated += 1
                    ssum2 += fd*z*w2; wsum2 += w2
                top.append({"id": f["id"], "name": f["name"], "contrib": contrib, "z": z})
                if grid is not None:
                    try:
                        al = asof_arr(grid["t"], env["t"], roll_z200(arr))
                        if acc is None:
                            acc = np.zeros(len(grid["t"])); wacc = np.zeros(len(grid["t"]))
                        msk = np.isfinite(al)
                        acc[msk] += fd*al[msk]*fw; wacc[msk] += fw
                    except Exception:
                        pass
            top.sort(key=lambda x: -abs(x["contrib"]))
            out[k][cat_key[cat]] = {"score": clamp(ssum/wsum, -3, 3) if wsum else 0.0,
                                    "live": live, "total": len(pool), "top": top[:5]}
            if ID_FASTSHADOW_ON and cat == "日内" and out[k].get("id"):
                out[k]["id"]["altScore"] = clamp(ssum2/wsum2, -3, 3) if wsum2 else out[k]["id"]["score"]
                out[k]["id"]["derated"] = derated
            if grid is not None and acc is not None:
                with np.errstate(divide="ignore", invalid="ignore"):
                    ser = np.where(wacc > 0, np.clip(acc/np.where(wacc == 0, 1, wacc), -3, 3), np.nan)
                s = {"t": grid["t"].tolist(), "c": grid["c"].tolist(), "s": ser.tolist()}
                if cat == "日内": out[k]["idSeries"] = s
                elif cat == "波段": out[k]["swSeries"] = s
                elif cat == "超短线": out[k]["scSeries"] = s

        # 消息面防护：布尔警报逐条求值，触发即冻结
        trig = []; ns_live = 0
        for f in selected.get("消息面防护", []):
            env = envs.get(tf_key(f.get("tf", "")))
            if env is None or len(env["c"]) < 60: continue
            try:
                arr = eval_factor(f["src"], env)
                if arr is None or not len(arr): continue
                ns_live += 1
                last = arr[-1]
            except Exception:
                continue
            if last == 1 or last is True:
                import re
                mm = re.search(r"冻结(?:新开仓)?(\d+)分钟", f.get("formula", ""))
                trig.append({"id": f["id"], "name": f["name"], "freeze": int(mm.group(1)) if mm else 30})
        out[k]["ns"] = {"triggered": trig, "live": ns_live,
                        "total": len(selected.get("消息面防护", []))}
    return out

# ===================== 波段信号（移植 computeSignal，日K） =====================
def compute_signal(d):
    c, v = d["close"], d["vol"]; n = len(c)
    ret = [None] + [c[i]/c[i-1]-1 for i in range(1, n)]
    v20 = roll_mean(v, 20)
    vshock = [ (v[i]/v20[i]) if (v20[i] is not None and np.isfinite(v20[i]) and v20[i] != 0) else None for i in range(n) ]
    fund_daily = {}
    for x in d["fund"]:
        day = time.strftime("%Y-%m-%d", time.gmtime(x["t"]/1000))
        fund_daily.setdefault(day, []).append(x["r"])
    fund30 = [m for m in roll_mean([mean(a) for a in fund_daily.values()], 30)
              if m is not None and np.isfinite(m)]   # JS rollMean 头部为 null 会被过滤；pandas 头部是 NaN，必须按 finite 过滤
    zV = -z_last([x for x in vshock if x is not None])
    zF = -z_last(fund30) if fund30 else 0.0
    S = clamp((zV+zF)/2, -3, 3)
    dyn = d.get("dynSW")
    if dyn is not None and np.isfinite(dyn):
        S = clamp(S*0.3 + dyn*1.0, -3, 3)   # 30%静态锚 + 100%动态层
    base = 1 if S >= 1 else 0.5 if S >= 0.5 else 0 if S > -0.5 else -0.5 if S > -1 else -1
    ma200 = mean(c[-200:])
    above = c[-1] > ma200
    if base > 0 and not above: base *= 0.3
    r20 = [x for x in ret[-21:-1] if x is not None]
    vol_ann = std(r20)*math.sqrt(365) if r20 else 1e-9
    vol_mult = 0.5 if vol_ann > 0.8 else 1
    vt = clamp(0.5/(vol_ann or 1e-9), 0.2, 1.5)
    final_pos = base*vol_mult*vt
    atr = atr14(d["high"], d["low"], c)
    fund_now = d["fund"][-1]["r"] if d["fund"] else 0
    risk = clamp(vol_ann/1.2, 0, 1)*45 + clamp(abs(fund_now)/0.0005, 0, 1)*20 \
         + (0 if above else 20) + clamp(atr/c[-1]/0.05, 0, 1)*15
    risk = round(clamp(risk, 0, 100))
    # 静态锚凯利回退值（与网页同：近120日模拟胜率/赔率）
    def z_series(s, w=60):
        out = []
        for i in range(len(s)):
            if i < w: out.append(None); continue
            win = s[i-w:i]
            out.append((s[i]-mean(win))/((std(win)) or 1e-12))
        return out
    vsz = z_series([x for x in vshock if x is not None and np.isfinite(x)])
    f30z = z_series(fund30) if fund30 else []
    off = n - len(vsz)
    sim = []; prev_pos = 0
    for i in range(max(60, off+60), n-1):
        j = i - off
        if j >= len(vsz) or not len(f30z): break
        # JS 语义：null 经一元负号强制为 -0 → 这里 None/NaN 一律按 0.0 处理（与网页一致且不炸）
        vj = vsz[j]; fj = f30z[min(j, len(f30z)-1)]
        V = -(vj if (vj is not None and np.isfinite(vj)) else 0.0)
        F = -(fj if (fj is not None and np.isfinite(fj)) else 0.0)
        s_ = clamp((V+F)/2, -3, 3)
        b = 1 if s_ >= 1 else 0.5 if s_ >= 0.5 else 0 if s_ > -0.5 else -0.5 if s_ > -1 else -1
        if b > 0 and c[i] <= mean(c[max(0, i-200):i]): b *= 0.3
        rv = std([x for x in ret[max(1, i-20):i] if x is not None])*math.sqrt(365)
        b *= (0.5 if rv > 0.8 else 1)*clamp(0.5/(rv or 1e-9), 0.2, 1.5)
        sim.append({"r": b*(c[i+1]/c[i]-1) - 0.0004*abs(b-prev_pos), "pos": b})
        prev_pos = b
    rs = [x["r"] for x in sim[-120:]]
    wins = [x for x in rs if x > 0]; losses = [x for x in rs if x < 0]
    p = len(wins)/(len(rs) or 1)
    b_ratio = mean(wins)/abs(mean(losses)) if wins and losses else 1
    kelly = clamp(p-(1-p)/(b_ratio or 1e-9), 0, 1)
    return {"S": S, "zV": zV, "zF": zF, "above": above, "ma200": ma200, "volAnn": vol_ann,
            "finalPos": final_pos, "atr": atr, "risk": risk, "winRate": p, "bRatio": b_ratio,
            "kelly": kelly, "halfKelly": kelly/2, "price": d.get("now") or c[-1],
            "dayClose": c[-1], "fundNow": fund_now, "dynSW": dyn,
            "hi": d["high"], "lo": d["low"]}

# ===================== 日内信号（移植 computeIntraday，4h） =====================
def compute_intraday(d, sym, state):
    h4 = d["h4"]; c, v = h4["c"], h4["v"]; n = len(c)
    ret4 = [None] + [c[i]/c[i-1]-1 for i in range(1, n)]
    v6 = roll_mean(v, 6)
    volr = [ (v[i]/v6[i]) if v6[i] else None for i in range(n) ]
    asym = [ (ret4[i]*volr[i]) if (ret4[i] is not None and volr[i]) else None for i in range(n) ]
    mom24 = [ (c[i]/c[i-6]-1) if i >= 6 else None for i in range(n) ]
    trs = [ h4["h"][0]-h4["l"][0] ] + [ max(h4["h"][i]-h4["l"][i],
          abs(h4["h"][i]-c[i-1]), abs(h4["l"][i]-c[i-1])) for i in range(1, n) ]
    atr4 = mean(trs[-14:])
    def zW(arr):
        a = [x for x in arr if x is not None and np.isfinite(x)]
        w = a[-42:]
        return (a[-1]-mean(w))/((std(w)) or 1e-12)
    sig = clamp((-zW(asym) - zW(mom24))/2, -3, 3)
    dyn = d.get("dynID")
    if dyn is not None and np.isfinite(dyn):
        sig = clamp(sig*0.3 + dyn*1.0, -3, 3)
    # EMA 平滑（α=0.3，持久化在 state）
    sema = state.setdefault("sema", {})
    prev = sema.get(sym, sig)
    sig = clamp(prev*0.7 + sig*0.3, -3, 3)
    sema[sym] = sig
    hour_utc = time.gmtime(h4["t"][-1]/1000).tm_hour
    return {"sig": sig, "atr4": atr4, "price": c[-1], "hourUTC": hour_utc,
            "dynID": dyn, "hi": h4["h"], "lo": h4["l"]}

# ===================== 消息面防御层（移植 computeDefense / macroGate / timeGate / defGate） =====================
def compute_defense(sym, d, state):
    K = d["k5"]; n = len(K)
    c = [x["c"] for x in K]; v = [x["v"] for x in K]
    ret = [None] + [c[i]/c[i-1]-1 for i in range(1, n)]
    win = 288
    base = [x for x in ret[-win-1:-1] if x is not None]
    mu, sd = mean(base), std(base) or 1e-9
    z_now = ((ret[-1] or 0)-mu)/sd
    vol_mean = mean(v[-win:]) or 1e-9
    vol_burst = v[-1]/vol_mean
    rv2h = std([x for x in ret[-24:] if x is not None])
    vol_comp = rv2h/(sd or 1e-9)
    vol1h = sum(v[-12:])
    vol_dry = vol1h/(vol_mean*12)
    h1 = [x["c"] for x in d["h1"]]
    r1 = [h1[i]/h1[i-1]-1 for i in range(1, len(h1))]
    rv_now = std(r1[-48:]) if len(r1) >= 48 else 0
    rv_pct = 0.5
    if len(r1) > 60:
        below = cnt = 0
        for i in range(48, len(r1)):
            if std(r1[i-48:i]) <= rv_now: below += 1
            cnt += 1
        rv_pct = below/cnt if cnt else 0.5
    high_vol = rv_pct > 0.7
    # 冲击记录（持久化在 state["defense"]）
    defst = state.setdefault("defense", {})
    st = defst.get(sym, {})
    shock_ts, shock_dir = st.get("shockTs", 0), st.get("shockDir", 0)
    shock_amp, shock_price = st.get("shockAmp", 0), st.get("shockPrice", 0)
    ms = now_ms()
    if abs(z_now) >= 4 and vol_burst >= 3 and ms-shock_ts > 30*60000:
        shock_ts, shock_dir, shock_amp, shock_price = ms, (1 if z_now > 0 else -1), abs(z_now), c[-1]
    cooldown_until = shock_ts + 30*60000
    in_cooldown = ms < cooldown_until
    mins_since = (ms-shock_ts)/60000 if shock_ts else float("inf")
    # NR7 窄幅区间压缩
    dr = [ (d["high"][i]-d["low"][i])/d["close"][i] for i in range(len(d["close"])) ]
    today_r = dr[-1]; past7 = dr[-8:-1]
    nr7_pct = (len([r for r in past7 if r <= today_r])/len(past7)) if past7 else 0.5
    tbv = [ (x["tb"]/x["v"] if x["v"] > 0 else 0.5) for x in K[-12:] ]
    taker_imb = mean(tbv)
    oi = d.get("oi") or []
    oi_chg4h = None
    if len(oi) > 50:
        ob = oi[-49]["v"]
        if ob > 0: oi_chg4h = oi[-1]["v"]/ob-1
    frs = [x["r"] for x in (d.get("fund") or [])]
    fund_z = None
    if len(frs) > 30:
        fm, fs = mean(frs), std(frs) or 1e-9
        fund_z = (frs[-1]-fm)/fs
    rv_hist = [x for x in st.get("rvHist", []) if ms-x["t"] < 3600000]
    past_pt = next((x for x in rv_hist if ms-x["t"] >= 12*60000), None)
    state_shift = bool(past_pt and abs(rv_pct-past_pt["v"]) > DEFTH["shift"])
    rv_hist.append({"t": ms, "v": rv_pct}); rv_hist = rv_hist[-60:]
    defst[sym] = {"shockTs": shock_ts, "shockDir": shock_dir, "shockAmp": shock_amp,
                  "shockPrice": shock_price, "rvHist": rv_hist}
    # 目标波动率仓位：0.8×历史中位RV / 当前RV
    rvs = sorted(std(r1[i-48:i]) for i in range(48, len(r1), 4))
    med_rv = rvs[len(rvs)//2] if rvs else rv_now
    tv_mult = clamp(0.8*(med_rv/(rv_now or 1e-9)), 0.4, 1)
    return {"z": z_now, "volBurst": vol_burst, "volComp": vol_comp, "volDry": vol_dry,
            "highVol": high_vol, "rvPct": rv_pct, "inCooldown": in_cooldown,
            "cooldownUntil": cooldown_until, "minsSince": mins_since,
            "nr7Pct": nr7_pct, "takerImb": taker_imb, "oiChg4h": oi_chg4h,
            "fundZ": fund_z, "tvMult": tv_mult, "stateShift": state_shift}

def macro_gate():
    ms = now_ms()
    nxt, mins_to = None, float("inf")
    for name, iso in MACRO_EVENTS:
        ts = int(pd.Timestamp(iso).timestamp()*1000)
        m = (ts-ms)/60000
        if -120 < m < mins_to:
            mins_to, nxt = m, (name, ts)
    block_pre  = 0 < mins_to < 60
    post_shock = -120 < mins_to <= 0
    event_day  = bool(nxt and 0 < mins_to < 24*60)
    return {"minsTo": mins_to, "blocked": block_pre,
            "sizeMult": (0.5 if event_day else 1)*(0.5 if post_shock else 1)}

def time_gate():
    g = time.gmtime()
    day, mins, date = g.tm_wday, g.tm_hour*60+g.tm_min, g.tm_mday
    # JS getUTCDay: 0=周日；python tm_wday: 0=周一 → 转换
    js_day = (day+1) % 7
    cme_block = (js_day == 0 and mins >= 22*60) or (js_day == 1 and mins < 2*60)
    dim = (pd.Timestamp(g.tm_year, g.tm_mon, 1) + pd.offsets.MonthEnd(0)).day
    month_end = date >= dim-1
    last_day = pd.Timestamp(g.tm_year, g.tm_mon, 1) + pd.offsets.MonthEnd(0)
    last_fri = last_day
    while last_fri.weekday() != 4: last_fri -= pd.Timedelta(days=1)
    is_expiry = (date == last_fri.day) and (js_day == 5)
    return {"cmeBlock": cme_block, "monthEnd": month_end,
            "expiryAM": is_expiry and 4*60 <= mins < 12*60,
            "expiryPost": is_expiry and 12*60 <= mins < 14*60}

def def_gate(sym, DEFG, DYNC, MACROG, TIMEG, state):
    D = DEFG.get(sym); M = MACROG; T = TIMEG
    frz = state.setdefault("freeze", {})
    dyn_blocked = bool(frz.get(sym, 0) > now_ms())
    os_r = (DYNC.get(sym) or {}).get("os")
    os_mult = 0.5 if (os_r and os_r["score"] < -1.2) else 1
    return {"blocked": bool((D and D["inCooldown"]) or M["blocked"] or T["cmeBlock"] or dyn_blocked),
            "sizeMult": (0.5 if (D and D["highVol"]) else 1) * M["sizeMult"]
                        * (D["tvMult"] if D and D.get("tvMult") is not None else 1) * os_mult}

# ===================== 凯利与行情准入（移植 swingKelly / intraRegimeGate） =====================
def swing_kelly(sym, fallback, DYNC):
    R = DYNC.get(sym)
    if not R or "swSeries" not in R: return fallback
    t, Ss, c = R["swSeries"]["t"], R["swSeries"]["s"], R["swSeries"]["c"]
    n = len(t)
    if n < 40: return fallback
    rs = []; prev = 0
    for i in range(max(2, n-32), n):
        Si = Ss[i-1]
        if not np.isfinite(Si) or not c[i] or not c[i-1]:
            prev = 0; continue
        b = clamp(Si, -1, 1)
        rs.append(b*(c[i]/c[i-1]-1) - 0.0004*abs(b-prev))
        prev = b
    if len(rs) < 15: return fallback
    wins = [x for x in rs if x > 0]; losses = [x for x in rs if x < 0]
    p = len(wins)/len(rs)
    b_ratio = mean(wins)/abs(mean(losses)) if wins and losses else 1
    return clamp(p-(1-p)/(b_ratio or 1e-9), 0, 1)/2

def intra_regime_gate(sym, d, DYNC):
    R = DYNC.get(sym)
    if not R or "idSeries" not in R or not d or not d["h4"]["c"]:
        return {"blocked": False, "pnl": None}
    t, comp, cc = R["idSeries"]["t"], R["idSeries"]["s"], R["idSeries"]["c"]
    if len(t) < 300: return {"blocked": False, "pnl": None}
    c4, v4 = d["h4"]["c"], d["h4"]["v"]; n4 = len(c4)
    v6 = roll_mean(v4, 6)
    ret4 = [None] + [c4[i]/c4[i-1]-1 for i in range(1, n4)]
    asym = [ (ret4[i]*(v4[i]/v6[i])) if (ret4[i] is not None and v6[i]) else None for i in range(n4) ]
    mom24 = [ (c4[i]/c4[i-6]-1) if i >= 6 else None for i in range(n4) ]
    def zW_at(arr, i):
        a = [arr[j] for j in range(max(0, i-41), i+1) if arr[j] is not None and np.isfinite(arr[j])]
        if len(a) < 20: return float("nan")
        m = mean(a)
        return (arr[i]-m)/((std(a)) or 1e-12)
    sta4 = [float("nan")]*n4
    for i in range(n4):
        a1 = zW_at(asym, i) if asym[i] is not None else float("nan")
        a2 = zW_at(mom24, i) if mom24[i] is not None else float("nan")
        if np.isfinite(a1) and np.isfinite(a2): sta4[i] = clamp((-a1-a2)/2, -3, 3)
    sta_g = asof_arr(t, d["h4"]["t"], sta4)
    S = [ (clamp(0.3*sta_g[i]+comp[i], -3, 3) if (np.isfinite(comp[i]) and np.isfinite(sta_g[i])) else float("nan"))
          for i in range(len(t)) ]
    spacing = (t[1]-t[0]) or 900000
    bars7d = min(len(t)-2, round(7*86400000/spacing))
    bars24h = max(1, round(86400000/spacing))
    pos_d = entry = held = 0; pnl = 0.0; trades = 0
    for i in range(len(t)-bars7d, len(t)-1):
        Si = S[i]
        if not np.isfinite(Si): continue
        if pos_d == 0:
            if abs(Si) >= 0.9:
                pos_d = 1 if Si > 0 else -1; entry = cc[i]; held = 0
                pnl -= 0.0004; trades += 1
        else:
            held += 1
            rev = (1 if Si > 0 else -1) == -pos_d and abs(Si) >= 1.0
            if rev or held >= bars24h:
                pnl += pos_d*(cc[i]/entry-1)-0.0004; pos_d = 0
    if pos_d != 0: pnl += pos_d*(cc[-1]/entry-1)-0.0004
    return {"blocked": pnl < 0 and trades >= 5, "pnl": pnl, "trades": trades}

# ===================== 追单保护（移植 armUpdate / chaseCheck） =====================
def gated_log(state, key, events, msg, hours=4):
    """静默拦截可见性（2026-09-30）：同一拦截原因每 hours 小时最多记一条事件，防刷屏"""
    lg = state.setdefault("gate_log", {})
    if now_ms()-lg.get(key, 0) > hours*3600000:
        lg[key] = now_ms(); events.append(msg)

def arm_update(state, mode, sym, zone, dir_, P, has_pos):
    arm = state.setdefault("arm", {})
    key, zkey = f"{mode}:{sym}", f"{mode}:{sym}_z"
    prev = arm.get(zkey)
    if has_pos:
        arm.pop(key, None); arm.pop(zkey, None); return
    if zone == "FLAT":
        arm.pop(key, None); arm[zkey] = "FLAT"; return
    if prev is not None and prev != zone:
        arm[key] = {"dir": dir_, "price": P, "ts": now_ms()}
    arm[zkey] = zone

def chase_check(state, mode, sym, dir_, P, A, highs, lows, max_ext=None):
    if not A: return {"pass": True}
    th = max_ext or 1.0
    rec = state.get("arm", {}).get(f"{mode}:{sym}")
    ref, proxy, arm_ts = None, False, None
    if rec and rec.get("dir") == dir_:
        ref = rec["price"]; arm_ts = rec.get("ts")
    elif highs and lows and len(highs) >= 3 and len(lows) >= 3:
        ref = max(highs[-3:]) if dir_ < 0 else min(lows[-3:])
        proxy = True
    if ref is None or not np.isfinite(ref): return {"pass": True}
    ext = (ref-P)/A if dir_ < 0 else (P-ref)/A
    if ext <= th: return {"pass": True, "ext": ext}
    wait_lv = ref-th*A if dir_ < 0 else ref+th*A
    age_h = (now_ms()-arm_ts)/3600000 if arm_ts else None   # 锚龄：挂多久了（2026-09-30 可见性）
    return {"pass": False, "ext": ext, "waitLv": wait_lv, "ref": ref, "proxy": proxy, "th": th, "age_h": age_h}

# ===================== 账本与仓位工具 =====================
def norm_pos(cur):
    """移植 normPos：补齐旧仓位缺省字段"""
    if not cur: return None
    if cur.get("dir") is None or cur.get("entry") is None: return None
    cur.setdefault("sizePct", 15)
    atr = (abs(cur["tp1"]-cur["entry"]) if cur.get("tp1") is not None
           else abs(cur["entry"]-(cur.get("stop") or cur["entry"]))/1.5 or cur["entry"]*0.015)
    d = cur["dir"]
    if cur.get("tp1") is None: cur["tp1"] = cur["entry"]+d*1.0*atr
    if cur.get("tp2") is None: cur["tp2"] = cur["entry"]+d*2.0*atr
    if cur.get("tp3") is None: cur["tp3"] = cur["entry"]+d*3.0*atr
    if cur.get("add") is None: cur["add"] = cur["entry"]-d*1.0*atr
    if cur.get("stop") is None: cur["stop"] = cur["entry"]-d*1.5*atr
    if cur.get("addPct") is None: cur["addPct"] = cur["sizePct"]
    if cur.get("addDone") is None: cur["addDone"] = bool(cur.get("added"))
    if cur.get("tp1Done") is None: cur["tp1Done"] = False
    if cur.get("tp2Done") is None: cur["tp2Done"] = False
    if cur.get("entryTs") is None: cur["entryTs"] = now_ms()
    if cur.get("atrEntry") is None: cur["atrEntry"] = atr
    if cur.get("peakMfe") is None: cur["peakMfe"] = 0.0
    return cur

def close_trade(cur, last, P, reason, fund=None, exit_ts=None):
    """最终平仓统一净核算；pnl保留毛收益，netPnl/realized供报表使用。"""
    return settle_trade_close(cur, last, P, reason, bj_str(), fund,
                              exit_ts if exit_ts is not None else now_ms(),
                              FEE_TAKER, LIVE_SLIPPAGE_PCT)

def new_trade_id(trades):
    return (trades[-1]["id"]+1) if trades else 1

def sym_consec_stops(sym, trades, mode=None):
    """同币种同模式最近连续“亏损止损”次数；盈利止损或任意其他出场都会打断连亏。
    2026-11-29 修复：旧版只看 reason=触发止损，盈利止损也被误算成连亏。"""
    n = 0
    for t in reversed(trades):
        if t["sym"] != sym or t.get("pnl") is None: continue
        if mode and t.get("mode", "波段") != mode: continue
        if t.get("reason") == "触发止损" and t.get("pnl") < 0: n += 1
        else: break
    return n

def scalp_dir_streak(sym, dir_, trades):
    """超短线同方向连续止损次数（2026-10-01 单向熔断用）：另一方向的交易不打断计数"""
    n = 0
    for t in reversed(trades):
        if t["sym"] != sym or t.get("mode") != "超短线" or t.get("pnl") is None: continue
        tdir = 1 if t.get("dir") == "多" else -1
        if tdir != dir_: continue
        if t.get("reason") == "触发止损": n += 1
        else: break
    return n

def scalp_dir_fused(sym, dir_, state, trades, last_stop_ts, n=2, hours=4):
    """单向熔断（2026-10-01 回测定案：净亏-24.9→-11.6%）：同方向连续n次止损且距上次止损<hours小时 → 该方向禁开"""
    return (last_stop_ts and now_ms()-last_stop_ts < hours*3600000
            and scalp_dir_streak(sym, dir_, trades) >= n)

def scalp_day_stops(sym, trades):
    """超短线当日（北京日）累计止损次数（全日熔断用）"""
    today = bj_str()[:10]
    return sum(1 for t in trades if t["sym"] == sym and t.get("mode") == "超短线"
               and t.get("reason") == "触发止损" and (t.get("exitTime") or "")[:10] == today)

def sym_streak_blocked(sym, state, trades, threshold, events, hours=2, mode=""):
    """连亏熔断：同币种同模式连续亏损止损≥threshold → 暂停开新仓 hours 小时。
    暂停到期且连亏数未增长时放行；盈利/非止损出场打断连亏后，历史计数必须归零，
    否则旧版 rec 永久保留历史高水位，新一轮连亏永远无法再次触发暂停。
    2026-11-29 同时迁移 rec>n 的旧状态，避免云端历史计数继续压制新暂停。"""
    key = f"{mode}|{sym}"
    pause = state.setdefault("sym_pause", {})
    if now_ms() < pause.get(key, 0): return True
    n = sym_consec_stops(sym, trades, mode or None)
    rec = state.setdefault("sym_pause_n", {})
    if n < threshold:
        # 连亏已结束或尚未达到门槛：清除旧高水位，下一轮从0重新计。
        rec[key] = 0
        pause[key] = 0
        return False
    if rec.get(key, 0) > n:
        # 旧版在连亏打断后没有清rec；当前连亏数低于历史高水位，说明已是新一轮。
        rec[key] = 0
        pause[key] = 0
    if key not in rec and pause.get(key):   # 旧暂停迁移：当前连亏已被上一轮暂停覆盖
        rec[key] = n
    if n > rec.get(key, 0):
        rec[key] = n
        pause[key] = now_ms()+hours*3600000
        events.append(f'⏸ {sym} {mode}连续{n}次止损，暂停开新仓{hours}小时（连亏保护）')
        return True
    return False

# ===================== 结构化止盈止损辅助（2026-09-21 阶段1/2） =====================
def struct_snap(ohlc, price):
    """从引擎的周期数据dict构造结构快照；数据不足或模块缺失返回 None"""
    if stmod is None or not ohlc or len(ohlc.get("c", [])) < 60: return None
    try:
        return stmod.structure_levels(np.array(ohlc["o"], float), np.array(ohlc["h"], float),
                                      np.array(ohlc["l"], float), np.array(ohlc["c"], float),
                                      np.array(ohlc["v"], float), price=price)
    except Exception:
        return None

def structural_stop(P, d, A, snap):
    """开仓止损锚定结构位：多头取最近支撑（OB底/摆动低/FVG底），止损=支撑-0.2×ATR。
    距离钳制在 [0.8, 2.5]×ATR：太近防噪声扫损，太远回退经典 1.5×ATR。
    返回 (stop, risk_scale, tag)；risk_scale 用于仓位缩放保持单笔风险一致。"""
    if not snap: return None, 1.0, ""
    lv = None
    if d > 0 and snap.get("supports"): lv = snap["supports"][0][0] - 0.2*A
    if d < 0 and snap.get("resists"):  lv = snap["resists"][0][0] + 0.2*A
    if lv is None: return None, 1.0, ""
    tag = (snap["supports"][0][1] if d > 0 else snap["resists"][0][1])
    dist = abs(P-lv)
    if dist < STOP_MIN_ATR*A: return P-d*STOP_MIN_ATR*A, 1.0, tag+"·近"
    if dist > STOP_MAX_ATR*A: return None, 1.0, ""          # 结构太远，回退 1.5×ATR
    return lv, clamp(1.5*A/dist, 0.5, 1.2), tag

def align_tp(P, d, A, snap, mults=(1.0, 2.0, 3.0)):
    """止盈位与前方反向结构区对齐：结构位落在该档 ATR 窗口内时，止盈设在结构位前 0.1×ATR。
    保持 tp1<tp2<tp3（多头）单调。返回 [tp1,tp2,tp3] 与对齐标记。"""
    tps = [P+d*m*A for m in mults]
    if not snap: return tps, ""
    zones = [p for p, _ in (snap["resists"] if d > 0 else snap["supports"])]
    tags = []
    windows = [(0.55, 1.7), (1.6, 2.7), (2.6, 4.5)]
    for k, m in enumerate(mults):
        lo, hi = windows[k]
        cand = [z for z in zones if lo*A < (z-P)*d < hi*A]
        if cand:
            z = min(cand, key=lambda p: abs(p-P))           # 最近的结构位
            zt = z-d*0.1*A                                   # 落在结构位之前，先落袋
            if (zt-P)*d > 0.3*A:
                tps[k] = zt; tags.append(f"tp{k+1}→结构位")
    for k in (1, 2):                                          # 强制单调
        if (tps[k]-tps[k-1])*d < 0.3*A: tps[k] = tps[k-1]+d*0.3*A
    return tps, ("🏹" + ",".join(tags) if tags else "")

def ladder_floor(cur, d):
    """阶梯锁利：按浮盈峰值档位返回止损下限（只向盈利方向使用）。
    档位由 LAD_T1/T2/T3、LAD_LOCK2、CHAND_K 控制。"""
    A0 = cur.get("atrEntry") or 0
    if A0 <= 0: return None
    atrp = A0/cur["entry"]; pk = cur.get("peakMfe", 0.0)
    if pk >= LAD_T3*atrp:
        peakP = cur["entry"]*(1+d*pk)
        return peakP-d*CHAND_K*A0, "吊灯锁利"
    if pk >= LAD_T2*atrp: return cur["entry"]+d*LAD_LOCK2*A0, f"锁{LAD_LOCK2:g}×ATR利润"
    if pk >= LAD_T1*atrp: return cur["entry"]+d*0.05*A0, "锁成本"
    return None

def taper_giveback(peak, atrp):
    """递减回吐比例：浮盈峰值越大，允许回吐越小（GB_TIERS 四档）"""
    x = peak/atrp if atrp > 0 else 0
    g = GB_TIERS
    return g[0] if x < 1 else g[1] if x < 2 else g[2] if x < 3 else g[3]

def trail_struct(cur, d, P, snap):
    """结构跟随：出现比当前止损更优的同向结构位时返回新止损（只向盈利方向）"""
    if not snap: return None
    A0 = cur.get("atrEntry") or 0
    if A0 <= 0: return None
    if d > 0:
        cands = [p for p, _ in snap.get("supports", []) if cur["stop"]+0.2*A0 < p < P]
        return (max(cands)-0.2*A0) if cands else None
    cands = [p for p, _ in snap.get("resists", []) if P < p < cur["stop"]-0.2*A0]
    return (min(cands)+0.2*A0) if cands else None

# ===================== 波段P0趋势闸门 + 方向失效影子 =====================
# P0实盘：仅限制波段逆势“新开仓”。多头在已收盘4h EMA20<EMA50时拦截，空头完全镜像。
# 2026-12-02新增样本外：6笔逆势波段多单费后合计-6.725%，严格规则全部拦截；不自动反向、不强平旧仓。
# 旧均衡影子仍按“EMA20/50逆势且24h动量<0”记录，保留对照，不参与真实开平仓。
SW_TREND_SHADOW = True

def sw_trend_filter_eval(h4, d):
    if not h4 or len(h4.get("c", [])) < 60: return None
    # Binance最后一根通常尚未收盘；无条件剔除，严禁使用未完成4h棒。
    c = [float(x) for x in h4["c"][:-1] if np.isfinite(float(x))]
    if len(c) < 60: return None
    def ema_last(n):
        e = c[0]; k = 2/(n+1)
        for v in c[1:]: e = v*k+e*(1-k)
        return e
    e20, e50 = ema_last(20), ema_last(50)
    roc6 = c[-1]/c[-7]-1
    return {"e20": e20, "e50": e50, "roc6": roc6,
            "regimeBlocked": d*(e20-e50) < 0,
            "blocked": d*(e20-e50) < 0 and d*roc6 < 0,
            "barTs": h4.get("t", [0]*len(h4["c"]))[-2]}

def sw_trend_shadow(sym, h4, sig, state, events, had_pos=False, real_id=None):
    if not SW_TREND_SHADOW or had_pos: return
    zone = "LONG" if sig["finalPos"] > 0.05 else "SHORT" if sig["finalPos"] < -0.05 else "FLAT"
    if zone == "FLAT": return
    d = 1 if zone == "LONG" else -1
    f = sw_trend_filter_eval(h4, d)
    if not f: return
    sh = state.setdefault("sw_trendshadow", {"log": [], "mark": {}})
    key = f'{sym}|{f["barTs"]}|{d}'
    if sh["mark"].get(sym) == key:
        if real_id is not None:
            for rec in reversed(sh["log"]):
                if rec.get("key") == key:
                    rec["realId"] = real_id; break
        return
    rec = {"key": key, "t": now_ms(), "sym": sym, "dir": d, "px": sig["price"],
           "blocked": f["blocked"], "regimeBlocked": f["regimeBlocked"],
           "e20": round(f["e20"], 6), "e50": round(f["e50"], 6),
           "roc6": round(f["roc6"], 8), "realId": real_id}
    sh["log"].append(rec); sh["log"] = sh["log"][-2000:]; sh["mark"][sym] = key
    if f["blocked"]:
        events.append(f'🔮波段方向影子 {sym} {"多" if d>0 else "空"}：4h EMA20/50逆势且24h动量'
                      f'{f["roc6"]*100:+.2f}%，均衡规则本应拦截（仅观察，不影响实盘）'
                      + (f'｜实盘#{real_id}' if real_id is not None else ""))

# ===================== 波段引擎（移植 tradeEngine + 2026-09-06 新增保护规则） =====================
def trade_engine(sym, sig, state, gate, DYNC, events, snap=None, h4=None, fund=None):
    pos = state.setdefault("positions", {})
    trades = state.setdefault("trades", [])
    P, A, S = sig["price"], sig["atr"], sig["S"]
    cur = norm_pos(pos.get(sym)); pos[sym] = cur
    zone = "LONG" if sig["finalPos"] > 0.05 else "SHORT" if sig["finalPos"] < -0.05 else "FLAT"
    # P0只进入无持仓的新开仓分支；已有仓位继续走原持仓管理，绝不由趋势闸门强平。
    if not cur and zone != "FLAT" and h4 is not None:
        d = 1 if zone == "LONG" else -1
        tf = sw_trend_filter_eval(h4, d)
        if tf and tf["regimeBlocked"]:
            gated_log(state, f"sw_regime|{sym}|{d}", events,
                      f'🧭 {sym} 波段{"多" if d > 0 else "空"}新开仓被P0趋势闸门拦截：'
                      f'已收盘4h EMA20 ${tf["e20"]:,.1f} {"<" if d > 0 else ">"} '
                      f'EMA50 ${tf["e50"]:,.1f}；不自动反向开仓')
            return None
    arm_update(state, "SW", sym, zone, 1 if zone == "LONG" else -1, P, bool(cur))

    if not cur:
        if zone != "FLAT" and not gate["blocked"]:
            d = 1 if zone == "LONG" else -1
            cg = chase_check(state, "SW", sym, d, P, A, sig["hi"], sig["lo"])
            if not cg["pass"]:
                age = f'·锚{cg["age_h"]/24:.1f}天前' if cg.get("age_h") else ""
                events.append(f'🕐 {sym} 波段{"多" if d > 0 else "空"}信号已走出 {cg["ext"]:.1f}×ATR'
                              f'（参考{"近3日极值" if cg.get("proxy") else "信号触发价"} ${cg["ref"]:,.1f}{age}）'
                              f'→ 不追单，{"回落至" if d > 0 else "反弹至"} ${cg["waitLv"]:,.1f} '
                              f'{"下方" if d > 0 else "上方"}自动开第一手')
                return None
            k_cap = clamp(swing_kelly(sym, sig["halfKelly"], DYNC), 0, 0.5)*100
            target = min(abs(sig["finalPos"])*100, k_cap)*gate["sizeMult"]
            # 2026-09-23 波段连亏保护（用户定案）：连续2次止损 → 暂停开新仓12小时
            if sym_streak_blocked(sym, state, trades, SW_STREAK_N, events, hours=SW_STREAK_H, mode="波段"):
                return None
            if target < 1:
                gated_log(state, f"sw_kelly0|{sym}", events,
                          f'📉 {sym} 波段{"多" if d > 0 else "空"}信号达标（finalPos {sig["finalPos"]:+.2f}）但凯利仓位≈0'
                          f'（静态halfKelly {sig["halfKelly"]:.3f}，动态封顶 {k_cap:.1f}%）→ 不开仓；'
                          f'波段因子近期模拟盘亏损，转正后自动放行')
                return None   # 凯利上限≈0 不开僵尸单
            # —— 结构化止损/止盈（2026-09-21）：结构位锚定 + 止盈对齐反向结构区 ——
            stop0, tps, risk_scale, s_note, tp_note = P-d*1.5*A, None, 1.0, "", ""
            if STRUCT_ON and snap:
                s_stop, risk_scale, s_tag = structural_stop(P, d, A, snap)
                if s_stop is not None:
                    if STRUCT_SHADOW:
                        s_note = f'｜🔮影子:结构止损应 ${s_stop:,.1f}({s_tag},仓位×{risk_scale:.2f})'
                        risk_scale = 1.0
                    else:
                        stop0 = s_stop; s_note = f"｜🏗结构止损({s_tag})"
            if STRUCT_TP_ALIGN and snap:
                tps, tp_note = align_tp(P, d, A, snap)
                if STRUCT_SHADOW and tp_note: tp_note = f'｜🔮影子:止盈应对齐 {[round(t,1) for t in tps]}'
            if STRUCT_SHADOW: tps = None                 # 影子模式不动实际止盈位
            if tps is None: tps = [P+d*1.0*A, P+d*2.0*A, P+d*3.0*A]
            first_pct = target/2*risk_scale
            cur = {"sym": sym, "dir": d, "entry": P, "entryTime": bj_str(), "entryTs": now_ms(),
                   "sizePct": first_pct, "targetPct": target*risk_scale, "addPct": target*risk_scale-first_pct,
                   "stop": stop0, "add": P-d*1.0*A,
                   "tp1": tps[0], "tp2": tps[1], "tp3": tps[2],
                   "addDone": False, "tp1Done": False, "tp2Done": False,
                   "atrEntry": A, "peakMfe": 0.0}
            pos[sym] = cur
            trades.append({"id": new_trade_id(trades), "sym": sym, "dir": "多" if d > 0 else "空",
                           "entryTime": bj_str(), "entry": P, "sizePct": round(first_pct, 1),
                           "stop": cur["stop"], "tp1": cur["tp1"], "tp2": cur["tp2"], "tp3": cur["tp3"],
                           "status": "持仓中", "exitPrice": None, "exitTime": None,
                           "pnl": None, "reason": "", "mode": "波段", "realized": 0})
            init_trade_costs(cur, trades[-1], FEE_TAKER, LIVE_SLIPPAGE_PCT)
            events.append(f'🆕 开{"多" if d > 0 else "空"} {sym} 第一手 {first_pct:.1f}% @ ${P:,.1f}'
                          f'｜补仓位 ${cur["add"]:,.1f} 再补 {cur["addPct"]:.1f}%'
                          f'｜止损 ${cur["stop"]:,.1f}｜止盈 {cur["tp1"]:,.0f}/{cur["tp2"]:,.0f}/{cur["tp3"]:,.0f}'
                          + s_note + tp_note
                          + ('｜🛡 高波动态：仓位减半' if gate["sizeMult"] < 1 else ''))
        elif zone != "FLAT":
            gated_log(state, f"sw_gate|{sym}", events,
                      f'🔒 {sym} 波段{"多" if zone == "LONG" else "空"}信号达标但防御/宏观/时段闸门关闭 → 不开仓')
        return cur

    # —— 持仓管理 ——
    d = cur["dir"]
    last = next((t for t in reversed(trades)   # 排除 local 合并单：只认引擎自己开的仓
                 if t["sym"] == sym and t.get("mode", "波段") == "波段" and t["exitPrice"] is None
                 and not t.get("local")), None)
    if last is None:
        pos[sym] = None; return None
    if cur["sizePct"] <= 0.05:   # 僵尸单自愈
        close_trade(cur, last, P, "仓位异常自愈平仓", fund=fund)
        pos[sym] = None
        events.append(f"🩹 {sym} 检测到仓位≈0 的僵尸持仓，已市价平仓 @ ${P:,.1f}，波段开仓已解除阻塞")
        return None
    hit   = lambda lv: P <= lv if d > 0 else P >= lv
    hit_up = lambda lv: P >= lv if d > 0 else P <= lv
    mfe = (P/cur["entry"]-1) if d > 0 else (1-P/cur["entry"])
    cur["peakMfe"] = max(cur.get("peakMfe", 0.0), mfe)

    if hit(cur["stop"]):
        pnl = close_trade(cur, last, P, "触发止损", fund=fund); pos[sym] = None
        events.append(f"🛑 {sym} 止损 @ ${P:,.1f}（{last['netPnl']:+.2f}%）")
    elif hit_up(cur["tp3"]):
        pnl = close_trade(cur, last, P, "止盈3清仓", fund=fund); pos[sym] = None
        events.append(f"💰 {sym} 止盈3清仓 @ ${P:,.1f}（{last['netPnl']:+.2f}%）")
    else:
        # ★ 阶梯锁利 + 结构跟随（2026-09-21 阶段1）：止损只向盈利方向移动
        if LADDER_LOCK_ON or STRUCT_TRAIL_ON:
            new_stop, how = None, ""
            if LADDER_LOCK_ON:
                lf = ladder_floor(cur, d)
                if lf: new_stop, how = lf
            if STRUCT_TRAIL_ON and snap:
                ts = trail_struct(cur, d, P, snap)
                if ts is not None and (new_stop is None or (ts-new_stop)*d > 0):
                    new_stop, how = ts, "结构跟随"
            if new_stop is not None and (new_stop-cur["stop"])*d > 0:
                if STRUCT_SHADOW:
                    mark = f"{how}@{round(new_stop,1)}"
                    if cur.get("_shadowStop") != mark:
                        cur["_shadowStop"] = mark
                        events.append(f"🔮影子 {sym} 阶梯/结构锁利：止损 {cur['stop']:,.1f} 本应上移至 "
                                      f"${new_stop:,.1f}（{how}，浮盈峰值 {cur['peakMfe']*100:+.2f}%）")
                else:
                    old = cur["stop"]; cur["stop"] = new_stop
                    events.append(f"🪜 {sym} {how}：止损 ${old:,.1f} → ${new_stop:,.1f}"
                                  f"（浮盈峰值 {cur['peakMfe']*100:+.2f}%）")
        # ★ 浮盈回撤保护（2026-09-21 改为递减回吐：峰值越大允许回吐越小；不再限 tp1 前）
        atr_pct = cur["atrEntry"]/cur["entry"] if cur.get("atrEntry") else 0
        gb = taper_giveback(cur["peakMfe"], atr_pct) if TAPER_GIVEBACK else SW_TRAIL_GIVEBACK
        arm = GB_ARM_ATR if TAPER_GIVEBACK else SW_TRAIL_ARM_ATR
        if (atr_pct > 0 and cur["peakMfe"] >= arm*atr_pct
                and mfe <= cur["peakMfe"]*gb
                and (TAPER_GIVEBACK or not cur["tp1Done"])):
            if STRUCT_SHADOW:
                if not cur.get("_shadowGb"):
                    cur["_shadowGb"] = True
                    events.append(f"🔮影子 {sym} 回撤保护：浮盈峰值 {cur['peakMfe']*100:+.2f}% 回吐至 "
                                  f"{mfe*100:+.2f}%（阈值{gb*100:.0f}%），本应平仓落袋 @ ${P:,.1f}")
            else:
                pnl = close_trade(cur, last, P,
                                  f"浮盈回撤保护（峰值{cur['peakMfe']*100:+.2f}%→{mfe*100:+.2f}%，阈值{gb*100:.0f}%）",
                                  fund=fund)
                pos[sym] = None
                events.append(f"🛡 {sym} 浮盈回撤保护平仓 @ ${P:,.1f}：浮盈峰值 {cur['peakMfe']*100:+.2f}% "
                              f"回吐至 {mfe*100:+.2f}%（净{last['netPnl']:+.2f}%）——不再让利润坐过山车")
                return None
        # ★ 新增②：波段时间止损——≥5天未达止盈1，止损上移成本（日内早有，波段补上）
        hold_days = (now_ms()-cur["entryTs"])/86400000
        if (hold_days >= SW_TIME_STOP_DAYS and not cur["tp1Done"]
                and ((d > 0 and cur["stop"] < cur["entry"]) or (d < 0 and cur["stop"] > cur["entry"]))):
            cur["stop"] = cur["entry"]
            events.append(f"⏰ {sym} 波段持仓 {hold_days:.1f} 天未达止盈1，止损上移至成本 ${cur['entry']:,.1f}")
        # ★ 新增③：波段最长持有——≥15天市价强平，杜绝无限期僵尸持仓
        if hold_days >= SW_MAX_HOLD_DAYS:
            pnl = close_trade(cur, last, P, f"波段超时强平（≥{SW_MAX_HOLD_DAYS}天）", fund=fund)
            pos[sym] = None
            events.append(f"⏰ {sym} 波段持仓 {hold_days:.1f} 天到达上限，市价平仓 @ ${P:,.1f}（{last['netPnl']:+.2f}%）")
            return None
        if not cur["tp1Done"] and hit_up(cur["tp1"]):
            closed_size = cur["sizePct"]/3
            record_partial_exit(cur, last, "止盈1", P, closed_size, mfe, fund, now_ms(),
                                FEE_TAKER, LIVE_SLIPPAGE_PCT)
            cur["tp1Done"] = True; cur["sizePct"] = cur["sizePct"]*2/3
            if (cur["entry"]-cur["stop"])*d > 0: cur["stop"] = cur["entry"]   # 单调上移：不覆盖阶梯/结构的更优止损
            last["status"] = "止盈1减1/3"; last["tp1Hit"] = bj_str()
            events.append(f"💰 {sym} 止盈1平1/3 @ ${P:,.1f}，止损已移至成本｜累计净权益 {last['realized']:+.3f}%")
        if cur["tp1Done"] and not cur["tp2Done"] and hit_up(cur["tp2"]):
            closed_size = cur["sizePct"]/2
            record_partial_exit(cur, last, "止盈2", P, closed_size, mfe, fund, now_ms(),
                                FEE_TAKER, LIVE_SLIPPAGE_PCT)
            cur["tp2Done"] = True; cur["sizePct"] = cur["sizePct"]/2
            if (cur["tp1"]-cur["stop"])*d > 0: cur["stop"] = cur["tp1"]       # 单调上移
            last["status"] = "止盈2再减半"; last["tp2Hit"] = bj_str()
            events.append(f"💰 {sym} 止盈2再减半 @ ${P:,.1f}，止损上移至止盈1 ${cur['tp1']:,.1f}｜累计净权益 {last['realized']:+.3f}%")
        if not cur["addDone"] and hit(cur["add"]):
            cur["addDone"] = True
            accrue_trade_funding(cur, last, fund, now_ms())
            add_pct = cur["addPct"]; new_size = cur["sizePct"]+add_pct
            record_trade_leg(last, "补仓", add_pct, P, FEE_TAKER, LIVE_SLIPPAGE_PCT)
            cur["entry"] = (cur["entry"]*cur["sizePct"] + P*add_pct)/new_size
            cur["sizePct"] = new_size
            last["sizePct"] = round(new_size, 1); last["entry"] = cur["entry"]
            last["added"] = bj_str() + f" @ ${P:,.1f}"
            events.append(f"➕ {sym} 补仓 {add_pct:.1f}% @ ${P:,.1f}，均价 ${cur['entry']:,.1f}")
        reverse = (d > 0 and S <= -1) or (d < 0 and S >= 1)
        if pos.get(sym) and reverse:
            pnl = close_trade(cur, last, P, "信号强反转", fund=fund); pos[sym] = None
            events.append(f"🔄 {sym} 信号反转平仓 @ ${P:,.1f}（{last['netPnl']:+.2f}%）")
    return pos.get(sym)

# ===================== 日内引擎（移植 tradeEngineIntra） =====================
def trade_engine_intra(sym, isig, state, gate, intra_gate, events, snap=None, fund=None):
    pos = state.setdefault("positions_intra", {})
    trades = state.setdefault("trades", [])
    P, A, S = isig["price"], isig["atr4"], isig["sig"]
    hour_utc = time.gmtime().tm_hour
    cur = norm_pos(pos.get(sym)); pos[sym] = cur
    zone = "LONG" if S >= 0.9 else "SHORT" if S <= -0.9 else "FLAT"
    arm_update(state, "ID", sym, zone, 1 if zone == "LONG" else -1, P, bool(cur))
    FIRST, ADD = 6, 4

    if not cur:
        pause_until = state.get("intra_pause_until", 0)
        flip_cd = state.setdefault("intra_flip_cd", {}).get(sym, 0)
        if now_ms() < pause_until or now_ms() < flip_cd or gate["blocked"]:
            return None
        if intra_gate["blocked"]:
            if zone != "FLAT":   # 有信号但被日内闸门拦住 → 可见性日志（2026-09-30）
                pnl, nt = intra_gate.get("pnl"), intra_gate.get("trades")
                gated_log(state, f"id_gate|{sym}", events,
                          f'🔒 {sym} 日内{"多" if zone == "LONG" else "空"}信号 {abs(S):.2f} 被日内闸门拦截：'
                          f'日内因子近7日模拟 {nt} 笔盈亏 {pnl*100:+.2f}% → 不开仓，模拟盘转正后自动放行')
            return None
        # 2026-09-23 日内连亏保护（用户定案）：同币种日内连续止损3次 → 暂停开新仓6小时
        if zone != "FLAT" and sym_streak_blocked(sym, state, trades, ID_STREAK_N, events, hours=ID_STREAK_H, mode="日内"):
            return None
        # 2026-09-16 修复：开仓窗口排除 UTC 0 点小时（该小时同时是"日界强平"窗口，
        # 云端24h运行后暴露——08:45北京开的单08:56就被日界强平，来回空转+邮件轰炸）
        if zone != "FLAT" and 0 < hour_utc < 20:
            d = 1 if zone == "LONG" else -1
            cg = chase_check(state, "ID", sym, d, P, A, isig["hi"], isig["lo"])
            if not cg["pass"]:
                age = f'（锚{cg["age_h"]:.0f}小时前）' if cg.get("age_h") else ""
                events.append(f'🕐 {sym} 日内{"多" if d > 0 else "空"}信号已走出 {cg["ext"]:.1f}×ATR4h{age}'
                              f' → 不追单，{"回落至" if d > 0 else "反弹至"} ${cg["waitLv"]:,.1f} '
                              f'{"下方" if d > 0 else "上方"}自动开第一手')
                return None
            f_size, a_size = FIRST*gate["sizeMult"], ADD*gate["sizeMult"]
            # —— 结构化止损/止盈（2026-09-21，与波段同规则） ——
            stop0, tps, risk_scale, s_note, tp_note = P-d*1.5*A, None, 1.0, "", ""
            if STRUCT_ON and snap:
                s_stop, risk_scale, s_tag = structural_stop(P, d, A, snap)
                if s_stop is not None:
                    if STRUCT_SHADOW:
                        s_note = f'｜🔮影子:结构止损应 ${s_stop:,.1f}({s_tag},仓位×{risk_scale:.2f})'
                        risk_scale = 1.0
                    else:
                        stop0 = s_stop; s_note = f"｜🏗结构止损({s_tag})"
            if STRUCT_TP_ALIGN and snap:
                tps, tp_note = align_tp(P, d, A, snap)
                if STRUCT_SHADOW and tp_note: tp_note = f'｜🔮影子:止盈应对齐 {[round(t,1) for t in tps]}'
            if STRUCT_SHADOW: tps = None
            if tps is None: tps = [P+d*1.0*A, P+d*2.0*A, P+d*3.0*A]
            f_size *= risk_scale; a_size *= risk_scale
            cur = {"sym": sym, "dir": d, "entry": P, "entryTime": bj_str(), "entryTs": now_ms(),
                   "sizePct": f_size, "addPct": a_size,
                   "stop": stop0, "add": P-d*1.0*A,
                   "tp1": tps[0], "tp2": tps[1], "tp3": tps[2],
                   "addDone": False, "tp1Done": False, "tp2Done": False, "intra": True,
                   "atrEntry": A, "peakMfe": 0.0}
            pos[sym] = cur
            trades.append({"id": new_trade_id(trades), "sym": sym, "dir": "多" if d > 0 else "空",
                           "entryTime": bj_str(), "entry": P, "sizePct": round(f_size, 1),
                           "stop": cur["stop"], "tp1": cur["tp1"], "tp2": cur["tp2"], "tp3": cur["tp3"],
                           "status": "持仓中", "exitPrice": None, "exitTime": None,
                           "pnl": None, "reason": "", "mode": "日内", "realized": 0})
            init_trade_costs(cur, trades[-1], FEE_TAKER, LIVE_SLIPPAGE_PCT)
            events.append(f'⚡日内开{"多" if d > 0 else "空"} {sym} 第一手{f_size:.1f}% @ ${P:,.1f}'
                          f'｜补仓位 ${cur["add"]:,.1f} 再补{a_size:.1f}%'
                          f'｜止损 ${cur["stop"]:,.1f}｜止盈 {cur["tp1"]:,.0f}/{cur["tp2"]:,.0f}/{cur["tp3"]:,.0f}'
                          + s_note + tp_note
                          + ('｜🛡高波动态减半' if gate["sizeMult"] < 1 else ''))
        return cur

    d = cur["dir"]
    last = next((t for t in reversed(trades)   # 排除 local 合并单：只认引擎自己开的仓
                 if t["sym"] == sym and t.get("mode") == "日内" and t["exitPrice"] is None
                 and not t.get("local")), None)
    if last is None:
        pos[sym] = None; return None
    hold_h = (now_ms()-cur["entryTs"])/3600000
    hit   = lambda lv: P <= lv if d > 0 else P >= lv
    hit_up = lambda lv: P >= lv if d > 0 else P <= lv
    reason = None
    if hit(cur["stop"]): reason = "触发止损"
    elif hit_up(cur["tp3"]): reason = "止盈3清仓"
    elif hold_h >= 24: reason = "持仓满24h强平"
    elif hour_utc == 0: reason = "UTC日界强平（不隔夜）"
    else:
        opp_key = state.setdefault("intra_opp", {})
        opp = (1 if S > 0 else -1 if S < 0 else 0) == -d and abs(S) >= 1.0
        opp_n = (opp_key.get(sym, 0)+1) if opp else 0
        opp_key[sym] = opp_n
        if opp and hold_h >= 4 and opp_n >= 3: reason = "日内信号反转（持续强反转确认）"
    if reason:
        pnl = close_trade(cur, last, P, reason, fund=fund); pos[sym] = None
        events.append(f"🏁 {sym} 日内平仓 @ ${P:,.1f}（{reason}，{last['netPnl']:+.2f}%）")
        if "反转" in reason:
            state.setdefault("intra_flip_cd", {})[sym] = now_ms()+45*60000
            state.setdefault("intra_opp", {})[sym] = 0
            events.append(f"⏸ {sym} 日内反手冷却 45 分钟，等趋势明朗再进")
        if reason == "触发止损":
            consec = 0
            for t in reversed(trades):
                if t.get("mode") != "日内" or t.get("pnl") is None: continue
                if t.get("reason") == "触发止损": consec += 1
                else: break
            if consec >= 3:
                state["intra_pause_until"] = now_ms()+2*3600000
                events.append(f"⏸ 日内连续{consec}次止损，暂停开新仓2小时，冷静一下")
    else:
        mfe = (P/cur["entry"]-1) if d > 0 else (1-P/cur["entry"])
        cur["peakMfe"] = max(cur.get("peakMfe", 0.0), mfe)
        # ★ 阶梯锁利 + 结构跟随（2026-09-21 阶段1，日内同步接入）
        if LADDER_LOCK_ON or STRUCT_TRAIL_ON:
            new_stop, how = None, ""
            if LADDER_LOCK_ON:
                lf = ladder_floor(cur, d)
                if lf: new_stop, how = lf
            if STRUCT_TRAIL_ON and snap:
                ts = trail_struct(cur, d, P, snap)
                if ts is not None and (new_stop is None or (ts-new_stop)*d > 0):
                    new_stop, how = ts, "结构跟随"
            if new_stop is not None and (new_stop-cur["stop"])*d > 0:
                if STRUCT_SHADOW:
                    mark = f"{how}@{round(new_stop,1)}"
                    if cur.get("_shadowStop") != mark:
                        cur["_shadowStop"] = mark
                        events.append(f"🔮影子 {sym} 日内阶梯/结构锁利：止损 {cur['stop']:,.1f} 本应上移至 "
                                      f"${new_stop:,.1f}（{how}，浮盈峰值 {cur['peakMfe']*100:+.2f}%）")
                else:
                    old = cur["stop"]; cur["stop"] = new_stop
                    events.append(f"🪜 {sym} 日内{how}：止损 ${old:,.1f} → ${new_stop:,.1f}"
                                  f"（浮盈峰值 {cur['peakMfe']*100:+.2f}%）")
        # ★ 日内浮盈回撤保护（2026-09-21 新增：日内此前没有回撤保护）
        atr_pct = cur["atrEntry"]/cur["entry"] if cur.get("atrEntry") else 0
        gb = taper_giveback(cur["peakMfe"], atr_pct) if TAPER_GIVEBACK else SW_TRAIL_GIVEBACK
        arm = GB_ARM_ATR if TAPER_GIVEBACK else SW_TRAIL_ARM_ATR
        if (atr_pct > 0 and cur["peakMfe"] >= arm*atr_pct and mfe <= cur["peakMfe"]*gb):
            if STRUCT_SHADOW:
                if not cur.get("_shadowGb"):
                    cur["_shadowGb"] = True
                    events.append(f"🔮影子 {sym} 日内回撤保护：峰值 {cur['peakMfe']*100:+.2f}% 回吐至 "
                                  f"{mfe*100:+.2f}%（阈值{gb*100:.0f}%），本应平仓落袋 @ ${P:,.1f}")
            else:
                pnl = close_trade(cur, last, P,
                                  f"日内浮盈回撤保护（峰值{cur['peakMfe']*100:+.2f}%→{mfe*100:+.2f}%）",
                                  fund=fund)
                pos[sym] = None
                events.append(f"🛡 {sym} 日内浮盈回撤保护平仓 @ ${P:,.1f}（净{last['netPnl']:+.2f}%）")
                return None
        if (hold_h >= 12 and not cur["tp1Done"]
                and ((d > 0 and cur["stop"] < cur["entry"]) or (d < 0 and cur["stop"] > cur["entry"]))):
            cur["stop"] = cur["entry"]
            events.append(f"⏰ {sym} 日内持仓 {hold_h:.1f}h 未达止盈1，止损上移至成本 ${cur['entry']:,.1f}")
        if not cur["tp1Done"] and hit_up(cur["tp1"]):
            closed_size = cur["sizePct"]/3
            record_partial_exit(cur, last, "止盈1", P, closed_size, mfe, fund, now_ms(),
                                FEE_TAKER, LIVE_SLIPPAGE_PCT)
            cur["tp1Done"] = True; cur["sizePct"] = cur["sizePct"]*2/3
            if (cur["entry"]-cur["stop"])*d > 0: cur["stop"] = cur["entry"]   # 单调上移
            last["status"] = "止盈1减1/3"
            events.append(f"💰 {sym} 日内止盈1平1/3 @ ${P:,.1f}，止损移至成本｜累计净权益 {last['realized']:+.3f}%")
        if cur["tp1Done"] and not cur["tp2Done"] and hit_up(cur["tp2"]):
            closed_size = cur["sizePct"]/2
            record_partial_exit(cur, last, "止盈2", P, closed_size, mfe, fund, now_ms(),
                                FEE_TAKER, LIVE_SLIPPAGE_PCT)
            cur["tp2Done"] = True; cur["sizePct"] = cur["sizePct"]/2
            if (cur["tp1"]-cur["stop"])*d > 0: cur["stop"] = cur["tp1"]       # 单调上移
            last["status"] = "止盈2再减半"
            events.append(f"💰 {sym} 日内止盈2再减半 @ ${P:,.1f}，止损上移至止盈1｜累计净权益 {last['realized']:+.3f}%")
        if not cur["addDone"] and hit(cur["add"]):
            cur["addDone"] = True
            accrue_trade_funding(cur, last, fund, now_ms())
            add_pct = cur["addPct"]
            new_size = cur["sizePct"]+add_pct
            record_trade_leg(last, "补仓", add_pct, P, FEE_TAKER, LIVE_SLIPPAGE_PCT)
            cur["entry"] = (cur["entry"]*cur["sizePct"] + P*add_pct)/new_size
            cur["sizePct"] = new_size
            last["sizePct"] = round(new_size, 1); last["entry"] = cur["entry"]
            last["added"] = bj_str() + f" @ ${P:,.1f}"
            events.append(f"➕ {sym} 日内补仓 {add_pct:.1f}% @ ${P:,.1f}，均价 ${cur['entry']:,.1f}")
    return pos.get(sym)

# ===================== 超短线引擎（2026-09-18 移植自网页 computeScalp/tradeEngineScalp，云端5分钟巡航） =====================
def compute_scalp(d, dyn_sc):
    """移植 computeScalp：动态因子池为主导，静态6均值回复因子兜底；含4h趋势过滤"""
    K = d["k5"]; n = len(K)
    o = np.array([x["o"] for x in K], float)
    c = np.array([x["c"] for x in K], float)
    h = np.array([x["h"] for x in K], float)
    l = np.array([x["l"] for x in K], float)
    v = np.array([x["v"] for x in K], float)

    def zs(a):
        w = [x for x in a[-288:] if x is not None and np.isfinite(x)]
        if len(w) < 30: return 0.0
        m, s = mean(w), std(w) or 1e-12
        return clamp((a[-1]-m)/s, -4, 4)

    # 日内 VWAP 偏离（UTC日重置；day_open 记录当天第一根收盘价，与JS一致供日内动量使用）
    cum_pv = cum_v = 0.0; cur_day = ""; day_open = c[0]
    vwap_arr = []
    for i in range(n):
        day = time.strftime("%Y-%m-%d", time.gmtime(K[i]["t"]/1000))
        if day != cur_day:
            cur_day = day; cum_pv = cum_v = 0.0; day_open = c[i]
        tp = (h[i]+l[i]+c[i])/3; cum_pv += tp*v[i]; cum_v += v[i]
        vwap_arr.append(cum_pv/cum_v if cum_v > 0 else None)
    z_vwap = zs([(c[i]-vwap_arr[i])/vwap_arr[i] if vwap_arr[i] else None for i in range(n)])
    # ATR 倍数偏离
    ema20 = []; e = c[0]; k20 = 2/21
    for p in c:
        e = p*k20+e*(1-k20); ema20.append(e)
    tr5 = [h[0]-l[0]] + [max(h[i]-l[i], abs(h[i]-c[i-1]), abs(l[i]-c[i-1])) for i in range(1, n)]
    atr5 = mean(tr5[-14:])
    z_atr = zs([(c[i]-ema20[i])/(mean(tr5[max(0, i-13):i+1]) or 1e-9) for i in range(n)])
    # RSI-14
    rsi = [None]*n
    for i in range(15, n):
        up = dn = 0.0
        for j in range(i-13, i+1):
            ch = c[j]-c[j-1]
            if ch > 0: up += ch
            else: dn -= ch
        rsi[i] = 100 if dn == 0 else 100-100/(1+up/dn)
    z_rsi = zs(rsi)
    # 布林 %B
    pctb = [None]*n
    for i in range(19, n):
        w = c[i-19:i+1]; m = mean(w); s = std(w)
        pctb[i] = (c[i]-(m-2*s))/(4*s) if s > 0 else 0.5
    z_pctb = zs(pctb)
    # 均线 Z-Score
    pz = [None]*n
    for i in range(49, n):
        w = c[i-49:i+1]
        pz[i] = (c[i]-mean(w))/(std(w) or 1e-9)
    z_pz = zs(pz)
    # 日内累计动量
    z_mom = zs([p/day_open-1 if day_open else None for p in c])
    F = [(z_vwap, 0.070), (z_atr, 0.063), (z_rsi, 0.063), (z_pctb, 0.060), (z_pz, 0.063), (z_mom, 0.060)]
    wsum = sum(w for _, w in F)
    ssig = clamp(sum(-w*z for z, w in F)/wsum, -3, 3)   # 6因子全部反向(dir=-1)
    if dyn_sc is not None and np.isfinite(dyn_sc):
        ssig = clamp(dyn_sc, -3, 3)
    # 4h 趋势过滤：|tStr|>1.5 单边市禁止逆势单
    c4 = np.array(d["h4"]["c"], float); h4h, h4l = d["h4"]["h"], d["h4"]["l"]
    e4 = c4[0]; k4 = 2/21; ema4 = []
    for p in c4:
        e4 = p*k4+e4*(1-k4); ema4.append(e4)
    tr4 = [h4h[0]-h4l[0]] + [max(h4h[i]-h4l[i], abs(h4h[i]-c4[i-1]), abs(h4l[i]-c4[i-1])) for i in range(1, len(c4))]
    atr4v = mean(tr4[-14:])
    t_str = (c4[-1]-ema4[-1])/(atr4v or 1e-9)
    signal_price = float(c[-1])
    exec_price = float(d.get("now") or signal_price)
    return {"ssig": ssig, "atr5": atr5, "price": exec_price, "signalPrice": signal_price,
            "execSource": "ticker" if d.get("now") else "k5_close", "tStr": t_str,
            "trending": abs(t_str) > 1.5, "trendDir": (1 if t_str > 0 else -1),
            "hi": h.tolist(), "lo": l.tolist(),
            "zVwap": float(z_vwap), "ema20": float(ema20[-1]),
            "lastBull": bool(c[-1] > o[-1])}

def scalp_execution_log(state, sym, ss):
    """记录闭合K线信号价与本轮实际执行价的差异，不用止损价伪造成交价。"""
    signal_px = float(ss.get("signalPrice") or ss["price"])
    exec_px = float(ss["price"])
    log = state.setdefault("sc_exec_log", [])
    log.append({"t": now_ms(), "sym": sym, "signalPx": signal_px, "execPx": exec_px,
                "diffBp": round((exec_px/signal_px-1)*10000, 6) if signal_px else None,
                "src": ss.get("execSource", "unknown"), "sig": round(float(ss["ssig"]), 6)})
    state["sc_exec_log"] = log[-SC_EXEC_LOG_MAX:]

def scalp_dir_threshold(sym, ss, defg, direction):
    """超短某方向当前入场阈值；真实开仓和条件补仓影子共用同一口径。"""
    th = 1.5 if (defg or {}).get("highVol") else 1.2
    if sym == "ETH": th = max(th, 1.35)
    if direction > 0 and ss.get("tStr", 0) < 0: th = max(th, 1.5)
    return th

def scalp_regime_gate(sym, dync):
    """移植 scalpRegimeGate：sc动态池近7日模拟（|S|≥1.2进、反向1.2或60分钟出、万4费），亏损且≥5笔→暂停"""
    R = (dync or {}).get(sym) or {}
    S = R.get("scSeries")
    if not S: return {"blocked": False, "pnl": None}
    t, comp, cc = S["t"], S["s"], S["c"]
    if len(t) < 600: return {"blocked": False, "pnl": None}
    spacing = (t[1]-t[0]) or 300000
    bars7d = min(len(t)-2, round(7*86400000/spacing))
    bars60m = max(1, round(3600000/spacing))
    pos_d = 0; entry = 0.0; held = 0; pnl = 0.0; trades = 0
    for i in range(len(t)-bars7d, len(t)-1):
        Si = comp[i]
        if not np.isfinite(Si): continue
        if pos_d == 0:
            if abs(Si) >= 1.2:
                pos_d = 1 if Si > 0 else -1; entry = cc[i]; held = 0
                pnl -= 0.0004; trades += 1
        else:
            held += 1
            rev = (1 if Si > 0 else -1) == -pos_d and abs(Si) >= 1.2
            if rev or held >= bars60m:
                pnl += pos_d*(cc[i]/entry-1)-0.0004; pos_d = 0
    if pos_d != 0: pnl += pos_d*(cc[-1]/entry-1)-0.0004
    return {"blocked": pnl < 0 and trades >= 5, "pnl": pnl, "trades": trades}

# ===================== 挂单入场影子（2026-10-02 L2方案，用户批"开干"） =====================
# 影子规则：实盘超短每开一单，影子以信号价挂限价（30分钟不成交撤单），止损2.5×ATR5、
# 止盈=止损距离×1/2/3R三档各平50%+保本锁；费率按腿：挂单0.02%/市价0.05%。
# 2026-10-04 加双轨道（用户批"加"）：同一成交拆 L2(固定限时45分钟) 与 FREE(巡航主导：
# 浮盈>0.1%后10分钟无进展平仓，硬顶240分钟) 两条影子，周日复盘三向对照。
# 只记录🔮事件与 sc_mshadow.done，绝不影响实盘。
SC_MAKER_SHADOW = False   # 2026-10-29 关停定论：66对配对样本排序稳定 实盘(-5.22%)>F2(-7.77%)>FREE(-11.25%)，
                          # 挂单等回踩入场方式被判死，L2/FREE/F2 三轨道全部停止记录（历史数据保留）
SC_MS_L2_ON     = False   # 2026-10-12 用户拍板关停：L2轨道55对样本稳定跑输实盘-3.35%（PF0.91），只留FREE巡航轨道继续观察
SC_MS_WAIT_MS   = 30*60000
SC_MS_STOP_A    = 2.5
SC_MS_HOLD_MS   = 45*60000
SC_MS_FREE_CAP_MS = 240*60000
SC_MS_CRUISE_MS = 10*60000
FEE_MAKER, FEE_TAKER = 0.02, 0.05   # % 单边

# ===================== 超短双底线锁盈影子（2026-11-01，用户批"挂"） =====================
# 旧版58笔扣费-6.828%，51笔严格配对跑输现行0.674%，不转正。
# 2026-11-14 微调成单变量对照：初始止损、1A/2A/3A止盈、止盈1平50%、限时和巡航均与现行一致；
# 唯一差异是止盈1后，剩余仓止损=max(入场+0.30A, 入场+0.125%费用保护线)（空头镜像），现行只锁0.1%。
# 所有成交腿均保守按吃单0.05%计费；另记每腿2/5bp滑点后的净盈亏，不碰实盘持仓与参数。
SC_LOCKSHADOW_ON = True
SC_LS_TP1_A = 1.0
SC_LS_TP1_FRAC = 0.50
SC_LS_LOCK_A = 0.30
SC_LS_FEE_FLOOR = 0.00125
SC_LS_SLIP2 = 0.02                  # %，每条成交腿2bp
SC_LS_SLIP5 = 0.05                  # %，每条成交腿5bp

def lockshadow_place(state, sym, d, px, A, real_id):
    if not SC_LOCKSHADOW_ON or not A or A <= 0: return
    sh = state.setdefault("sc_lockshadow", {"active": [], "done": []})
    if any(a.get("realId") == real_id for a in sh["active"]): return
    ts = now_ms()
    sh["active"].append({
        "sym": sym, "dir": d, "entry": px, "A": A, "fillTs": ts, "realId": real_id,
        "stop": px-d*1.5*A, "stopInitial": px-d*1.5*A,
        "tp1": px+d*SC_LS_TP1_A*A, "tp2": px+d*2*A, "tp3": px+d*3*A,
        "size": 1.0, "realized": 0.0, "fee": FEE_TAKER,
        "slip2": SC_LS_SLIP2, "slip5": SC_LS_SLIP5,
        "feeLegs": [{"leg": "开仓", "size": 1.0, "feePct": FEE_TAKER}],
        "tp1Done": False, "tp2Done": False, "lastBarTs": ts,
        "peakMfe": 0.0, "lastImpTs": ts})
    events_text = (f'🔮双底线锁盈影子 {sym} {"多" if d > 0 else "空"} 建仓 @ ${px:,.1f}'
                   f'｜止盈1={SC_LS_TP1_A:.2f}A平{SC_LS_TP1_FRAC*100:.0f}%'
                   f'｜锁盈=max({SC_LS_LOCK_A:.2f}A,{SC_LS_FEE_FLOOR*100:.3f}%)｜实盘#{real_id}')
    return events_text

def _lockshadow_fill(a, px, frac, leg):
    d = a["dir"]
    a["realized"] += frac*((px/a["entry"]-1)*d*100)
    a["fee"] += frac*FEE_TAKER
    a["slip2"] += frac*SC_LS_SLIP2
    a["slip5"] += frac*SC_LS_SLIP5
    a["feeLegs"].append({"leg": leg, "size": round(frac, 6), "feePct": round(frac*FEE_TAKER, 6)})
    a["size"] -= frac

def _lockshadow_finish(sh, a, exit_px, reason, ts, events):
    _lockshadow_fill(a, exit_px, a["size"], reason)
    net = a["realized"]-a["fee"]
    d = a["dir"]
    rec = {"sym": a["sym"], "dir": d,
           "entry": a["entry"], "exit": exit_px, "realId": a.get("realId"),
           "reason": reason, "gross": round(a["realized"], 6), "fee": round(a["fee"], 6),
           "net": round(net, 6), "netSlip2": round(net-a["slip2"], 6),
           "netSlip5": round(net-a["slip5"], 6), "feeLegs": a["feeLegs"],
           "postTp1Stop": bool(a["tp1Done"] and reason == "止损"),
           "tp1Done": a["tp1Done"], "tp2Done": a["tp2Done"],
           "fillTs": a["fillTs"], "exitTs": ts, "mode": "SC_LOCK_ONLY_0.30A"}
    sh["done"].append(rec); sh["done"] = sh["done"][-600:]
    events.append(f'🔮双底线锁盈影子 {a["sym"]} {"多" if d > 0 else "空"} {reason} @ ${exit_px:,.1f}'
                  f'｜毛{a["realized"]:+.3f}% 费-{a["fee"]:.3f}% 净{net:+.3f}%'
                  f'｜滑点2bp后{rec["netSlip2"]:+.3f}%｜实盘#{a.get("realId")}')
    sh["active"].remove(a)

def lockshadow_update(sym, k5, state, events):
    if not SC_LOCKSHADOW_ON: return
    sh = state.setdefault("sc_lockshadow", {"active": [], "done": []})
    for a in list(sh["active"]):
        if a["sym"] != sym: continue
        d = a["dir"]
        for b in k5:
            if b["t"] <= a["lastBarTs"]: continue
            a["lastBarTs"] = b["t"]
            if a["tp1Done"]:
                lk = a["entry"]+d*max(SC_LS_LOCK_A*a["A"], SC_LS_FEE_FLOOR*a["entry"])
                a["stop"] = max(a["stop"], lk) if d > 0 else min(a["stop"], lk)
            hit_sl = (b["l"] <= a["stop"]) if d > 0 else (b["h"] >= a["stop"])
            hit_tp3 = (b["h"] >= a["tp3"]) if d > 0 else (b["l"] <= a["tp3"])
            if hit_sl:  # 开盘已越价则按开盘价，禁止虚构为止损价成交
                xp = b["o"] if ((d > 0 and b["o"] < a["stop"]) or (d < 0 and b["o"] > a["stop"])) else a["stop"]
                _lockshadow_finish(sh, a, xp, "止损", b["t"], events); break
            if hit_tp3:
                _lockshadow_finish(sh, a, a["tp3"], "止盈3", b["t"], events); break
            mfe = (b["c"]/a["entry"]-1)*d
            if mfe > a["peakMfe"]+SC_STALL_STEP*a["A"]/a["entry"]:
                a["peakMfe"] = mfe; a["lastImpTs"] = b["t"]
            if b["t"]-a["fillTs"] >= SC_HOLD_MIN*60000:
                _lockshadow_finish(sh, a, b["c"], f"限时{SC_HOLD_MIN}m", b["t"], events); break
            if mfe > SC_FEE_RT and b["t"]-a["lastImpTs"] > SC_STALL_MIN*60000:
                _lockshadow_finish(sh, a, b["c"], "巡航停滞", b["t"], events); break
            for key, tp in (("tp1Done", a["tp1"]), ("tp2Done", a["tp2"])):
                if not a[key] and ((b["h"] >= tp) if d > 0 else (b["l"] <= tp)):
                    frac = a["size"]*(SC_LS_TP1_FRAC if key == "tp1Done" else 0.5)
                    _lockshadow_fill(a, tp, frac, "止盈1" if key == "tp1Done" else "止盈2")
                    a[key] = True
                    if key == "tp1Done":
                        lk = a["entry"]+d*max(SC_LS_LOCK_A*a["A"], SC_LS_FEE_FLOOR*a["entry"])
                        a["stop"] = max(a["stop"], lk) if d > 0 else min(a["stop"], lk)

# ===================== 超短补仓三组对照影子（2026-12-21 P0） =====================
# 真实首单照常但不补仓；这里用相同ticker和信号同步跟踪 ALWAYS / CONDITIONAL。
# 首手标准化为1、补仓0.7，规避真实仓位倍率差异；净收益均按首手百分比，不复利。
def addshadow_place(state, sym, d, px, A, real_id, events=None,
                    entry_th=None, high_vol=False, signal_price=None, exec_source="ticker"):
    if not SC_ADD_SHADOW_ON or not A or A <= 0: return
    sh = state.setdefault("sc_add_shadow", {"active": [], "done": []})
    if any(a.get("realId") == real_id for a in sh["active"]): return
    ts = now_ms()
    for mode in ("SC_ADD_ALWAYS", "SC_ADD_CONDITIONAL"):
        sh["active"].append({
            "sym": sym, "dir": d, "mode": mode, "realId": real_id,
            "initialEntry": px, "entry": px, "A": A, "fillTs": ts,
            "signalPrice": signal_price if signal_price is not None else px,
            "execSource": exec_source, "entryTh": entry_th, "highVolAtEntry": bool(high_vol),
            "stop": px-d*1.5*A, "stopInitial": px-d*1.5*A, "add": px-d*1.0*A,
            "tp1": px+d*1.0*A, "tp2": px+d*2*A, "tp3": px+d*3*A,
            "size": 1.0, "addSize": 0.7, "realized": 0.0,
            "fee": FEE_TAKER, "turnover": 1.0, "slip2": 0.02, "slip5": 0.05,
            "feeLegs": [{"leg": "开仓", "size": 1.0, "price": px, "feePct": FEE_TAKER}],
            "addDone": False, "addEvaluated": False, "addSkipReason": None,
            "tp1Done": False, "tp2Done": False,
            "peakMfe": 0.0, "lastImproveTs": ts})
    if events is not None:
        events.append(f'🔮补仓对照影子 {sym} {"多" if d > 0 else "空"} 建仓 @ ${px:,.1f}'
                      f'｜ALWAYS=触及补价位必补｜CONDITIONAL=首次触及才检查同向信号/当前阈值/非高波动'
                      f'｜真实不补仓为第三组｜实盘#{real_id}')

def _addshadow_fill(a, px, frac, leg):
    d = a["dir"]
    a["realized"] += frac*((px/a["entry"]-1)*d*100)
    a["fee"] += frac*FEE_TAKER
    a["turnover"] += frac
    a["slip2"] += frac*0.02
    a["slip5"] += frac*0.05
    a["feeLegs"].append({"leg": leg, "size": round(frac, 6), "price": px,
                         "feePct": round(frac*FEE_TAKER, 6)})
    a["size"] -= frac

def _addshadow_finish(sh, a, exit_px, reason, ts, events):
    _addshadow_fill(a, exit_px, a["size"], reason)
    net = a["realized"]-a["fee"]
    rec = {"sym": a["sym"], "dir": a["dir"], "mode": a["mode"], "realId": a.get("realId"),
           "entry": a["initialEntry"], "averageEntry": a["entry"], "exit": exit_px,
           "reason": reason, "gross": round(a["realized"], 6), "fee": round(a["fee"], 6),
           "net": round(net, 6), "netSlip2": round(net-a["slip2"], 6),
           "netSlip5": round(net-a["slip5"], 6), "turnover": round(a["turnover"], 6),
           "feeLegs": a["feeLegs"], "addDone": a["addDone"],
           "addEvaluated": a["addEvaluated"], "addSkipReason": a.get("addSkipReason"),
           "addSignal": a.get("addSignal"), "addThreshold": a.get("addThreshold"),
           "addHighVol": a.get("addHighVol"), "addEvalTs": a.get("addEvalTs"),
           "entryTh": a.get("entryTh"), "signalPrice": a.get("signalPrice"),
           "execSource": a.get("execSource"),
           "tp1Done": a["tp1Done"], "tp2Done": a["tp2Done"],
           "postTp1Stop": bool(a["tp1Done"] and reason == "触发止损"),
           "fillTs": a["fillTs"], "exitTs": ts,
           "holdMinutes": round((ts-a["fillTs"])/60000, 3)}
    sh["done"].append(rec); sh["done"] = sh["done"][-600:]
    events.append(f'🔮补仓影子[{a["mode"]}] {a["sym"]} {"多" if a["dir"] > 0 else "空"} {reason}'
                  f' @ ${exit_px:,.1f}｜毛{a["realized"]:+.3f}% 费-{a["fee"]:.3f}% 净{net:+.3f}%'
                  f'｜滑点2/5bp后{rec["netSlip2"]:+.3f}/{rec["netSlip5"]:+.3f}%'
                  f'｜补仓={"是" if a["addDone"] else "否"}｜实盘#{a.get("realId")}')
    sh["active"].remove(a)

def addshadow_update(sym, ss, state, defg, events):
    """用与真实引擎相同的ticker逐tick推进；条件组首次触及补价位只评估一次。"""
    if not SC_ADD_SHADOW_ON: return
    sh = state.setdefault("sc_add_shadow", {"active": [], "done": []})
    P, S, ts = ss["price"], ss["ssig"], now_ms()
    high_vol = bool((defg or {}).get("highVol"))
    for a in list(sh["active"]):
        if a["sym"] != sym: continue
        d = a["dir"]
        hit_dn = lambda lv: P <= lv if d > 0 else P >= lv
        hit_up = lambda lv: P >= lv if d > 0 else P <= lv
        mfe = (P/a["entry"]-1)*d
        step = SC_STALL_STEP*a["A"]/a["entry"]
        if mfe > a.get("peakMfe", 0.0)+step:
            a["peakMfe"] = mfe; a["lastImproveTs"] = ts
        stall = (SC_STALL_ON and mfe > SC_FEE_RT
                 and ts-a.get("lastImproveTs", a["fillTs"]) > SC_STALL_MIN*60000)
        reason = None
        if hit_dn(a["stop"]): reason = "触发止损"
        elif hit_up(a["tp3"]): reason = "止盈3清仓"
        elif ts-a["fillTs"] >= SC_HOLD_MIN*60000: reason = f"超短线限时{SC_HOLD_MIN}分钟到点平仓"
        elif stall: reason = f"利润巡航评估：盈利停滞{SC_STALL_MIN}分钟，平仓保护利润"
        elif (1 if S > 0 else -1) == -d and abs(S) >= 0.6: reason = "超短线信号反转"
        if reason:
            _addshadow_finish(sh, a, P, reason, ts, events)
            continue
        if not a["tp1Done"] and hit_up(a["tp1"]):
            _addshadow_fill(a, P, a["size"]/2, "止盈1")
            a["tp1Done"] = True; a["stop"] = a["entry"]*(1+d*0.001)
        if a["tp1Done"] and not a["tp2Done"] and hit_up(a["tp2"]):
            _addshadow_fill(a, P, a["size"]/2, "止盈2")
            a["tp2Done"] = True; a["stop"] = a["tp1"]
        if not a["addDone"] and not a["addEvaluated"] and hit_dn(a["add"]):
            a["addEvaluated"] = True
            a["addEvalTs"] = ts; a["addSignal"] = S; a["addHighVol"] = high_vol
            allow = True
            if a["mode"] == "SC_ADD_CONDITIONAL":
                sig_dir = 1 if S > 0 else (-1 if S < 0 else 0)
                th = scalp_dir_threshold(sym, ss, defg, d)
                a["addThreshold"] = th
                failed = []
                if sig_dir != d: failed.append(f"信号方向不一致(S={S:+.2f})")
                elif abs(S) < th: failed.append(f"信号{abs(S):.2f}<当前入场阈值{th:.2f}")
                if high_vol: failed.append("当前高波动")
                allow = not failed
                if not allow: a["addSkipReason"] = "；".join(failed)
            if not allow:
                events.append(f'🔮条件补仓影子 {sym} 首次触及补价位但跳过：{a["addSkipReason"]}'
                              f'｜本回合不再追补｜实盘#{a.get("realId")}')
                continue
            new_size = a["size"]+a["addSize"]
            a["entry"] = (a["entry"]*a["size"]+P*a["addSize"])/new_size
            a["size"] = new_size; a["addDone"] = True
            a["fee"] += a["addSize"]*FEE_TAKER
            a["turnover"] += a["addSize"]
            a["slip2"] += a["addSize"]*0.02; a["slip5"] += a["addSize"]*0.05
            a["feeLegs"].append({"leg": "补仓", "size": a["addSize"], "price": P,
                                 "feePct": round(a["addSize"]*FEE_TAKER, 6)})
            events.append(f'🔮补仓影子[{a["mode"]}] {sym} 补仓0.7 @ ${P:,.1f}'
                          f'，均价 ${a["entry"]:,.1f}｜实盘#{a.get("realId")}')

def mshadow_place(state, sym, d, px, A, real_id, events=None,
                  entry_th=None, high_vol=False, signal_price=None, exec_source="ticker"):
    signal_price = signal_price if signal_price is not None else px
    trade = next((t for t in reversed(state.get("trades", [])) if t.get("id") == real_id), None)
    if trade is not None:
        trade["entrySignalPrice"] = signal_price
        trade["entryExecGapBp"] = round((px/signal_price-1)*10000, 6) if signal_price else None
        trade["execSource"] = exec_source
        trade["realAddEnabled"] = SC_REAL_ADD_ON
    note = lockshadow_place(state, sym, d, px, A, real_id)
    if note and events is not None: events.append(note)
    addshadow_place(state, sym, d, px, A, real_id, events, entry_th, high_vol,
                    signal_price, exec_source)
    if not SC_MAKER_SHADOW: return
    sh = state.setdefault("sc_mshadow", {"pending": [], "active": [], "done": []})
    if len(sh["pending"]) >= 20: return
    sh["pending"].append({"sym": sym, "dir": d, "px": px, "A": A,
                          "placedTs": now_ms(), "realId": real_id})

def _mshadow_finish(sh, a, exit_px, reason, ts, events):
    d = a["dir"]
    a["realized"] += a["size"]*((exit_px/a["entry"]-1)*d*100)
    a["fee"] += a["size"]*(FEE_MAKER if reason.startswith("止盈") else FEE_TAKER)
    net = a["realized"] - a["fee"]
    mode = a.get("mode", "L2")
    sh["done"].append({"sym": a["sym"], "dir": d, "entry": a["entry"], "exit": exit_px,
                       "realId": a.get("realId"), "reason": reason, "net": round(net, 4),
                       "mode": mode, "fillTs": a["fillTs"], "exitTs": ts})
    sh["done"] = sh["done"][-400:]
    events.append(f'🔮挂单影子[{mode}] {a["sym"]} {"多" if d>0 else "空"} {reason} @ ${exit_px:,.1f}'
                  f'｜影子净盈亏 {net:+.3f}%（对照实盘#{a.get("realId")}）')
    sh["active"].remove(a)

def mshadow_update(sym, k5, state, events):
    """每个引擎tick用5m K线推进挂单影子：成交检测→持仓管理（同根K线止损优先，保守口径）"""
    sh = state.setdefault("sc_mshadow", {"pending": [], "active": [], "done": []})
    if not SC_MAKER_SHADOW:
        # 停用后旧 active 不会再被 K 线推进。单独归档，禁止伪造平仓价/盈亏或写入 done；
        # 只改影子研究状态，绝不触碰 trades 与三类真实持仓。
        legacy = list(sh.get("active", []))
        if not legacy: return
        archived = sh.setdefault("archived", [])
        for a in legacy:
            rec = dict(a)
            rec.update({
                "archiveTs": now_ms(),
                "archiveReason": "挂单影子已停用，历史未闭环记录不计算盈亏",
                "researchInvalid": True,
            })
            archived.append(rec)
        sh["active"] = []
        sh["archived"] = archived[-400:]
        events.append(f"🗄 挂单影子已归档 {len(legacy)} 条历史研究记录，不计盈亏、不影响真实持仓")
        return
    now = now_ms()
    for p in list(sh["pending"]):
        if p["sym"] != sym: continue
        fill_ts = None; expired = now - p["placedTs"] > SC_MS_WAIT_MS + 10*60000
        for b in k5:
            if b["t"] <= p["placedTs"]: continue
            if b["t"] - p["placedTs"] > SC_MS_WAIT_MS: expired = True; break
            if (p["dir"] > 0 and b["l"] <= p["px"]) or (p["dir"] < 0 and b["h"] >= p["px"]):
                fill_ts = b["t"]; break
        if fill_ts:
            d = p["dir"]
            for mode in (("L2", "FREE", "F2") if SC_MS_L2_ON else ("FREE", "F2")):
                # F2 轨道（2026-10-14 用户批改造）：入场不变（挂单等回踩），离场与实盘超短完全对齐——
                # 止损1.5A、止盈1/2/3A、限时SC_HOLD_MIN分钟。FREE 的 2.5A 远止盈够不着是跑输主因，
                # F2 只改离场 → 隔离出"挂单入场"本身的 alpha，与 FREE 互为对照
                sd = (1.5 if mode == "F2" else SC_MS_STOP_A)*p["A"]
                tpu = (p["A"], p["A"]*2, p["A"]*3) if mode == "F2" else (sd, sd*2, sd*3)
                hold = SC_MS_HOLD_MS if mode == "L2" else (SC_HOLD_MIN*60000 if mode == "F2" else SC_MS_FREE_CAP_MS)
                sh["active"].append({"sym": sym, "dir": d, "entry": p["px"], "A": p["A"],
                                     "fillTs": fill_ts, "realId": p["realId"], "stop": p["px"]-d*sd,
                                     "tp1": p["px"]+d*tpu[0], "tp2": p["px"]+d*tpu[1], "tp3": p["px"]+d*tpu[2],
                                     "size": 1.0, "realized": 0.0, "fee": FEE_MAKER,
                                     "tp1Done": False, "tp2Done": False, "lastBarTs": fill_ts,
                                     "mode": mode, "holdMs": hold, "cruise": mode != "L2",
                                     "peakMfe": 0.0, "lastImpTs": fill_ts})
            events.append(f'🔮挂单影子 {sym} {"多" if d>0 else "空"} 限价 ${p["px"]:,.1f} 已成交'
                          f'｜FREE(2.5A/1-3R)+F2(1.5A/1-3A,与实盘对齐)双轨道｜对照实盘#{p["realId"]}')
            sh["pending"].remove(p)
        elif expired:
            sh["pending"].remove(p)
            sh["done"].append({"sym": sym, "dir": p["dir"], "entry": p["px"], "exit": None,
                               "realId": p["realId"], "reason": "撤单未成交", "net": 0.0,
                               "fillTs": None, "exitTs": now})
            events.append(f'🔮挂单影子 {sym} {"多" if p["dir"]>0 else "空"} 限价 ${p["px"]:,.1f} '
                          f'30分钟未成交撤单（实盘#{p["realId"]}市价成交，成交率对照记1漏单）')
    for a in list(sh["active"]):
        if a["sym"] != sym: continue
        d = a["dir"]
        for b in k5:
            if b["t"] <= a["lastBarTs"]: continue
            a["lastBarTs"] = b["t"]
            hit_sl = (b["l"] <= a["stop"]) if d > 0 else (b["h"] >= a["stop"])
            hit_tp3 = (b["h"] >= a["tp3"]) if d > 0 else (b["l"] <= a["tp3"])
            if hit_sl:                                   # 保守：同根K线止损优先
                _mshadow_finish(sh, a, a["stop"], "止损", b["t"], events); break
            if hit_tp3:
                _mshadow_finish(sh, a, a["tp3"], "止盈3", b["t"], events); break
            # 进展跟踪（FREE巡航用）：收盘价口径，与回测一致
            mfe_c = (b["c"]/a["entry"]-1)*d
            if mfe_c > a.get("peakMfe", 0.0) + 0.2*a["A"]/a["entry"]:
                a["peakMfe"] = mfe_c; a["lastImpTs"] = b["t"]
            # 通用限时/巡航（2026-10-14 F2改造）：每轨道带自己的 holdMs 与 cruise 标记；
            # 旧记录无字段时按 mode 回退（FREE→240m巡航，其余→45m限时），历史仓位不受影响
            hold = a.get("holdMs") or (SC_MS_FREE_CAP_MS if a.get("mode") == "FREE" else SC_MS_HOLD_MS)
            cruise = a.get("cruise", a.get("mode") == "FREE")
            if b["t"] - a["fillTs"] >= hold:
                _mshadow_finish(sh, a, b["c"], f"限时{int(hold/60000)}m", b["t"], events); break
            if cruise and mfe_c > 0.001 and b["t"] - a["lastImpTs"] > SC_MS_CRUISE_MS:
                _mshadow_finish(sh, a, b["c"], "巡航停滞", b["t"], events); break
            for tp_key, tp_lv in (("tp1Done", a["tp1"]), ("tp2Done", a["tp2"])):
                if not a[tp_key] and ((b["h"] >= tp_lv) if d > 0 else (b["l"] <= tp_lv)):
                    frac = a["size"]*0.5
                    a["realized"] += frac*((tp_lv/a["entry"]-1)*d*100)
                    a["fee"] += frac*FEE_MAKER
                    a["size"] -= frac; a[tp_key] = True
                    if tp_key == "tp1Done":              # 保本锁
                        lk = a["entry"]+d*0.001*a["entry"]
                        a["stop"] = max(a["stop"], lk) if d > 0 else min(a["stop"], lk)

# ===================== 顺势回调影子·完整持仓跟踪（2026-10-12 改造，用户批"改造"） =====================
# 旧版只记 🔮 开仓事件不跟踪结果，每次评估都要人工拿外部K线回算。
# 改造：信号触发即建影子仓（市价口径），每 tick 用 5m K 线推进——同根K线止损优先（保守），
# tp1/tp2 各平50%+保本锁，tp3 清仓，限时 SC_HOLD_MIN 分钟；吃单 0.05%×双腿计费。
# 规则与实盘超短对齐，done 净盈亏可直接对照，周日复盘不再手工回算。
SC_PBSHADOW_ON = False   # 2026-10-29 关停：29笔 PF0.62 定论淘汰

def pbshadow_place(state, sym, td, px, A, tstr, events):
    if not SC_PBSHADOW_ON: return
    sh = state.setdefault("sc_pbshadow", {"active": [], "done": []})
    if any(a["sym"] == sym for a in sh["active"]): return   # 同币只持一条影子仓
    if len(sh["active"]) >= 6: return
    sh["active"].append({"sym": sym, "dir": td, "entry": px, "A": A, "tStrIn": tstr,
                         "entryTs": now_ms(), "stop": px-td*1.5*A,
                         "tp1": px+td*1.0*A, "tp2": px+td*2.0*A, "tp3": px+td*3.0*A,
                         "size": 1.0, "realized": 0.0, "fee": FEE_TAKER,
                         "tp1Done": False, "tp2Done": False, "lastBarTs": now_ms()})
    events.append(f'🔮回调影子 {sym} {"多" if td>0 else "空"} 建仓 @ ${px:,.1f}'
                  f'｜趋势{tstr:+.1f}×ATR｜止损 ${px-td*1.5*A:,.1f}（1.5A）止盈1/2/3A｜限时{SC_HOLD_MIN}分钟')

def _pb_finish(sh, a, exit_px, reason, ts, events):
    d = a["dir"]
    a["realized"] += a["size"]*((exit_px/a["entry"]-1)*d*100)
    a["fee"] += a["size"]*FEE_TAKER
    net = a["realized"] - a["fee"]
    sh["done"].append({"sym": a["sym"], "dir": d, "entry": a["entry"], "exit": exit_px,
                       "reason": reason, "net": round(net, 4), "tStrIn": a.get("tStrIn"),
                       "entryTs": a["entryTs"], "exitTs": ts})
    sh["done"] = sh["done"][-400:]
    events.append(f'🔮回调影子 {a["sym"]} {"多" if d>0 else "空"} {reason} @ ${exit_px:,.1f}'
                  f'｜影子净盈亏 {net:+.3f}%（tStr入场{(a.get("tStrIn") or 0):+.1f}）')
    sh["active"].remove(a)

def pbshadow_update(sym, k5, state, events):
    """每 tick 用 5m K 线推进回调影子持仓（口径与挂单影子一致：同根K线止损优先）"""
    if not SC_PBSHADOW_ON: return
    sh = state.setdefault("sc_pbshadow", {"active": [], "done": []})
    for a in list(sh["active"]):
        if a["sym"] != sym: continue
        d = a["dir"]
        for b in k5:
            if b["t"] <= a["lastBarTs"]: continue
            a["lastBarTs"] = b["t"]
            hit_sl = (b["l"] <= a["stop"]) if d > 0 else (b["h"] >= a["stop"])
            hit_tp3 = (b["h"] >= a["tp3"]) if d > 0 else (b["l"] <= a["tp3"])
            if hit_sl:
                _pb_finish(sh, a, a["stop"], "止损", b["t"], events); break
            if hit_tp3:
                _pb_finish(sh, a, a["tp3"], "止盈3", b["t"], events); break
            if b["t"] - a["entryTs"] >= SC_HOLD_MIN*60000:
                _pb_finish(sh, a, b["c"], f"限时{SC_HOLD_MIN}m", b["t"], events); break
            for tp_key, tp_lv in (("tp1Done", a["tp1"]), ("tp2Done", a["tp2"])):
                if not a[tp_key] and ((b["h"] >= tp_lv) if d > 0 else (b["l"] <= tp_lv)):
                    frac = a["size"]*0.5
                    a["realized"] += frac*((tp_lv/a["entry"]-1)*d*100)
                    a["fee"] += frac*FEE_TAKER
                    a["size"] -= frac; a[tp_key] = True
                    if tp_key == "tp1Done":              # 保本锁
                        lk = a["entry"]+d*0.001*a["entry"]
                        a["stop"] = max(a["stop"], lk) if d > 0 else min(a["stop"], lk)

# ===================== 日内离场影子（2026-10-14，账本分析③，用户批"开干"） =====================
# 痛点：日内近7日7笔全部止损出场、远止盈永远够不着（PF0.68，与L2挂单影子同死因）。
# 影子规则：日内实盘开仓即镜像建仓（不占资金不交易），止盈拉近到 1.4×止损距离一次全平
# + 巡航（浮盈覆盖手续费后30分钟无进展离场）+ 24h强平；实盘平仓时影子同步结算。
# done 同时记录影子净盈亏与实盘净盈亏，直接对照两种离场规则谁优。吃单往返0.1%计费。
ID_ALT_ON = False   # 2026-10-29 关停定论：6对配对 影子离场+0.91% vs 实盘离场+1.51%（PF3.71），
                    # 现行日内离场规则已是最优，止盈拉近1.4R+巡航方案不再考虑

def idalt_update(sym, k1h, state, events):
    if not ID_ALT_ON or not k1h or not k1h.get("t"): return
    sh = state.setdefault("id_altshadow", {"track": {}, "done": [], "lastExit": {}})
    trades = state.get("trades", [])
    pos = state.get("positions_intra", {}).get(sym)
    tr = sh["track"].get(sym)
    bars = [{"t": k1h["t"][i], "h": k1h["h"][i], "l": k1h["l"][i], "c": k1h["c"][i]}
            for i in range(len(k1h["t"]))]
    last_c = k1h["c"][-1]

    def settle(tk, xp, reason, ts, real_net=None):
        d = tk["dir"]
        net = (xp/tk["entry"]-1)*d*100 - 0.10          # 吃单往返0.1%
        sh["done"].append({"sym": sym, "dir": d, "entry": tk["entry"], "exit": xp,
                           "reason": reason, "altNet": round(net, 4), "realNet": real_net,
                           "entryTs": tk["entryTs"], "exitTs": ts})
        sh["done"] = sh["done"][-200:]
        sh["lastExit"][sym] = tk["entryTs"]            # 防止影子先离场后对同一实盘仓重复镜像
        events.append(f'🔮日内离场影子 {sym} {"多" if d>0 else "空"} {reason} @ ${xp:,.1f}'
                      f'｜影子净{net:+.3f}%' + (f' vs 实盘{real_net:+.3f}%' if real_net is not None else ''))
        sh["track"].pop(sym, None)

    if pos and tr is None:                              # 实盘日内开仓 → 镜像建仓
        if sh["lastExit"].get(sym) == pos.get("entryTs"): return
        d = pos["dir"]; e = pos["entry"]; sd = abs(e-pos["stop"])
        if sd > 0:
            ets = pos.get("entryTs") or now_ms()
            sh["track"][sym] = {"dir": d, "entry": e, "stop": pos["stop"],
                                "tp": e+d*1.4*sd, "entryTs": ets,
                                "lastBarTs": ets, "peak": 0.0, "lastImp": ets}
        return
    if pos is None and tr is not None:                  # 实盘已平 → 影子同步结算 + 抓实盘净盈亏对照
        real = next((t for t in reversed(trades)
                     if t["sym"] == sym and t.get("mode") == "日内" and t.get("pnl") is not None
                     and abs(t["entry"]-tr["entry"])/tr["entry"] < 0.001), None)
        settle(tr, last_c, "实盘平仓同步", now_ms(), real["pnl"] if real else None)
        return
    if tr is None: return
    d = tr["dir"]
    for b in bars:
        if b["t"] <= tr["lastBarTs"]: continue
        tr["lastBarTs"] = b["t"]
        mfe = (b["c"]/tr["entry"]-1)*d
        if mfe > tr["peak"] + 0.0002: tr["peak"] = mfe; tr["lastImp"] = b["t"]   # 1h级别进展阈值0.02%
        hit_sl = (b["l"] <= tr["stop"]) if d > 0 else (b["h"] >= tr["stop"])
        hit_tp = (b["h"] >= tr["tp"]) if d > 0 else (b["l"] <= tr["tp"])
        if hit_sl: settle(tr, tr["stop"], "止损", b["t"]); return
        if hit_tp: settle(tr, tr["tp"], "止盈1.4R", b["t"]); return
        if mfe > 0.001 and (b["t"]-tr["lastImp"])/60000 > 30: settle(tr, b["c"], "巡航30m", b["t"]); return
        if (b["t"]-tr["entryTs"])/3600000 >= 24: settle(tr, b["c"], "24h强平", b["t"]); return

# ===================== 日内强趋势影子（2026-10-07，用户批"有用就加"） =====================
# 回测依据（bt2_trendproto+单边门）：|tStr|≥2.0 且同向开单的顺势策略全期 ETH PF3.85/BTC PF1.39，
# 但7-8月震荡段亏损 → 只记影子不开仓，等下一个单边段用实盘数据定案。
# 规则复刻回测：止损1.5×ATR4h，止盈1/2/3×ATR4h（平1/3→成本锁、再减半→tp1锁），
# UTC0日界强平，24h强平，tStr反向≥1.0平，12h未达tp1止损移成本。吃单0.1%计费。
ID_TSHADOW_ON = False   # 2026-10-29 关停定论：v1 12笔-2.28% + v2(顺势棒+连亏冷却) 7笔全灭-8.35%，
                        # 4h顺势策略两个版本都被证伪，影子挡灾避免实盘-10.6%亏损
ID_TS_TH = 2.0

def _h4_tstr(h4):
    c = h4["c"]; hh = h4["h"]; ll = h4["l"]
    e = c[0]
    for p in c: e = p*2/21 + e*19/21
    tr = [hh[0]-ll[0]] + [max(hh[i]-ll[i], abs(hh[i]-c[i-1]), abs(ll[i]-c[i-1])) for i in range(1, len(c))]
    atr4 = mean(tr[-14:])
    return (c[-1]-e)/(atr4 or 1e-9), atr4

def _idt_finish(sh, a, exit_px, reason, ts, events):
    d = a["dir"]
    a["realized"] += a["size"]*((exit_px/a["entry"]-1)*d*100)
    a["fee"] += a["size"]*0.05
    net = a["realized"] - a["fee"]
    sh["done"].append({"sym": a["sym"], "dir": d, "entry": a["entry"], "exit": exit_px,
                       "reason": reason, "net": round(net, 4), "entryTs": a["entryTs"], "exitTs": ts,
                       "ver": a.get("ver", 1)})
    sh["done"] = sh["done"][-100:]
    events.append(f'🔮趋势影子[ID] {a["sym"]} {"多" if d>0 else "空"} {reason} @ ${exit_px:,.1f}'
                  f'｜影子净盈亏 {net:+.3f}%（tStr入场{a["tStrIn"]:+.1f}）')
    sh["active"].pop(a["sym"], None)

def idtshadow_update(sym, h4, state, events):
    """每tick用4h K线推进强趋势影子：|tStr|>=2.0开（每币同时只持一笔），新4h棒推进管理"""
    if not ID_TSHADOW_ON or not h4 or not h4.get("t"): return
    sh = state.setdefault("id_tshadow", {"active": {}, "done": []})
    tstr, atr4 = _h4_tstr(h4)
    bars = [{"t": h4["t"][i], "h": h4["h"][i], "l": h4["l"][i], "c": h4["c"][i]}
            for i in range(len(h4["t"]))]
    last_c = h4["c"][-1]
    a = sh["active"].get(sym)
    if a is None:
        if abs(tstr) >= ID_TS_TH:
            d = 1 if tstr > 0 else -1
            # v2 改造（2026-10-14 用户批）：v1 的死因是"趋势结束还连续接刀"（10-12/13 四连止损）。
            # 两道入场健康检查：
            #  1) 顺势棒确认：最近一根4h棒必须收在趋势方向，衰竭反转棒上不开仓；
            #  2) 连亏冷却：同币最近2笔全亏且距今<12h → 暂停（沿用波段连亏纪律）。
            fresh = (h4["c"][-1]-h4["c"][-2])*d > 0
            recent2 = [r for r in sh["done"] if r["sym"] == sym][-2:]
            cooled = (len(recent2) == 2 and all(r["net"] <= 0 for r in recent2)
                      and now_ms()-max(r["exitTs"] for r in recent2) < 12*3600000)
            if not fresh or cooled:
                return
            sh["active"][sym] = {"sym": sym, "dir": d, "entry": last_c, "entryTs": h4["t"][-1],
                                 "stop": last_c-d*1.5*atr4,
                                 "tp1": last_c+d*atr4, "tp2": last_c+d*2*atr4, "tp3": last_c+d*3*atr4,
                                 "size": 1.0, "realized": -0.05, "fee": 0.0,   # 入场腿费已扣
                                 "tp1Done": False, "tp2Done": False,
                                 "lastBarTs": h4["t"][-1], "tStrIn": tstr, "ver": 2}
            events.append(f'🔮趋势影子[ID] {sym} 强单边{"多" if d>0 else "空"}（tStr {tstr:+.1f}≥{ID_TS_TH}）'
                          f'假设开仓 @ ${last_c:,.1f}｜止损 ${last_c-d*1.5*atr4:,.1f}｜止盈1/2/3×ATR4h')
        return
    d = a["dir"]
    # 反向强信号平仓（tick级，用当前tStr）
    if (1 if tstr > 0 else -1 if tstr < 0 else 0) == -d and abs(tstr) >= 1.0:
        _idt_finish(sh, a, last_c, "tStr反转", now_ms(), events); return
    for b in bars:
        if b["t"] <= a["lastBarTs"]: continue
        a["lastBarTs"] = b["t"]
        hit_sl = (b["l"] <= a["stop"]) if d > 0 else (b["h"] >= a["stop"])
        hit_tp3 = (b["h"] >= a["tp3"]) if d > 0 else (b["l"] <= a["tp3"])
        if hit_sl:
            _idt_finish(sh, a, a["stop"], "止损", b["t"], events); return
        if hit_tp3:
            _idt_finish(sh, a, a["tp3"], "止盈3", b["t"], events); return
        if b["t"] - a["entryTs"] >= 24*3600000:
            _idt_finish(sh, a, b["c"], "24h强平", b["t"], events); return
        if time.gmtime(b["t"]/1000).tm_hour == 0:
            _idt_finish(sh, a, b["c"], "UTC日界强平", b["t"], events); return
        if not a["tp1Done"] and ((b["h"] >= a["tp1"]) if d > 0 else (b["l"] <= a["tp1"])):
            a["realized"] += (a["size"]/3)*((a["tp1"]/a["entry"]-1)*d*100)
            a["fee"] += (a["size"]/3)*0.05
            a["size"] *= 2/3; a["tp1Done"] = True
            if (a["entry"]-a["stop"])*d > 0: a["stop"] = a["entry"]
        elif a["tp1Done"] and not a["tp2Done"] and ((b["h"] >= a["tp2"]) if d > 0 else (b["l"] <= a["tp2"])):
            a["realized"] += (a["size"]/2)*((a["tp2"]/a["entry"]-1)*d*100)
            a["fee"] += (a["size"]/2)*0.05
            a["size"] /= 2; a["tp2Done"] = True
            if (a["tp1"]-a["stop"])*d > 0: a["stop"] = a["tp1"]
        if b["t"] - a["entryTs"] >= 12*3600000 and not a["tp1Done"] and (a["entry"]-a["stop"])*d > 0:
            a["stop"] = a["entry"]

def trade_engine_scalp(sym, ss, state, gate, sc_gate, defg, events, fund=None):
    """超短首手10%；真实补仓由SC_REAL_ADD_ON控制（当前暂停），止损1.5×ATR5、三档止盈、60分钟限时与利润巡航。"""
    pos = state.setdefault("positions_scalp", {})
    trades = state.setdefault("trades", [])
    P, A, S = ss["price"], ss["atr5"], ss["ssig"]
    cur = norm_pos(pos.get(sym))
    pos[sym] = cur
    # ETH最低1.35；4h偏空时多单最低1.5；高波动最低1.5。条件补仓影子复用同一函数。
    th = scalp_dir_threshold(sym, ss, defg, -1)
    th_l = scalp_dir_threshold(sym, ss, defg, 1)
    zone = "LONG" if S >= th_l else ("SHORT" if S <= -th else "FLAT")
    arm_update(state, "SC", sym, zone, 1 if zone == "LONG" else -1, P, cur is not None)
    FIRST, ADD = 10, 7
    if cur is None:
        dir0 = 1 if zone == "LONG" else -1
        pause_until = state.setdefault("scalp_pause", {}).get(sym, 0)
        # 止损后2小时内同方向再开仓 → 信号门槛升至1.618（2026-09-30 回测定案：防治损后复仇式连环开仓）
        re_key = f"{sym}|{dir0}"
        last_stop_ts = state.get("sc_last_stop", {}).get(re_key, 0)
        if zone != "FLAT" and now_ms()-last_stop_ts < SC_REENTRY_H*3600000 and abs(S) < SC_REENTRY_TH:
            lg = state.setdefault("sc_reentry_log", {})
            if lg.get(re_key) != last_stop_ts:      # 每个止损回合只记一次，防刷屏
                lg[re_key] = last_stop_ts
                events.append(f'🚧 {sym} 超短线{"多" if dir0 > 0 else "空"}信号{abs(S):.1f}未达再入场门槛{SC_REENTRY_TH}'
                              f'（该方向{SC_REENTRY_H}小时内刚止损，防复仇式连环开仓）')
            zone = "FLAT"
        # 单向熔断 + 当日止损全日熔断（2026-10-01 回测定案：净亏 -24.9→-11.6%，专治单边被同一方向反复止损）
        if zone != "FLAT" and scalp_dir_fused(sym, dir0, state, trades, last_stop_ts):
            gated_log(state, f"sc_dfuse|{re_key}", events,
                      f'🧯 {sym} 超短线{"多" if dir0 > 0 else "空"}方向连续止损≥2次，该方向熔断4小时中（反方向不受影响）', hours=2)
            zone = "FLAT"
        if zone != "FLAT" and scalp_day_stops(sym, trades) >= 4:
            gated_log(state, f"sc_dayfuse|{sym}", events,
                      f'🧯 {sym} 超短线当日已累计4次止损，今日停止开新仓，明天再战', hours=6)
            zone = "FLAT"
        # 单边市逆势单（2026-09-22 改降权制）：信号≥2.0 且半仓可开，否则拦截
        ct = zone != "FLAT" and ss["trending"] and dir0 != ss["trendDir"]
        if ct and (SC_TREND_FILTER == "block" or abs(S) < SC_CT_MIN):
            events.append(f'🚫 {sym} 超短线{"多" if dir0 > 0 else "空"}信号被趋势过滤器拦截：'
                          f'4h 单边{"多" if ss["trendDir"] > 0 else "空"}市（{ss["tStr"]:+.1f}×ATR），'
                          f'逆势单需信号强度≥{SC_CT_MIN}（当前{abs(S):.1f}）+半仓')
            # 🔁 反向单（2026-09-28 用户定案：可以开，但严格拦截把握低的）：
            #    把握高（趋势≥REV_TSTR_MIN×ATR 且过连亏/闸门/追单检查）→ 顺趋势反向开，半仓；
            #    把握低 → 严格只拦不开，记 🔮影子 供对照
            td = ss["trendDir"]
            rev_ok = (REV_OPEN_ON and abs(ss["tStr"]) >= REV_TSTR_MIN
                      and not gate["blocked"] and not sc_gate["blocked"]
                      and now_ms() >= pause_until
                      and not sym_streak_blocked(sym, state, trades, SC_STREAK_N, events, hours=SC_STREAK_H, mode="超短线"))
            if rev_ok:
                cg2 = chase_check(state, "SC", sym, td, P, A, ss["hi"], ss["lo"], 0.6)
                if cg2["pass"]:
                    f_size, a_size = FIRST*gate["sizeMult"]*REV_SIZE, ADD*gate["sizeMult"]*REV_SIZE
                    cur = {"sym": sym, "dir": td, "entry": P, "entryTime": bj_str(), "entryTs": now_ms(),
                           "sizePct": f_size, "addPct": a_size, "stop": P-td*1.5*A, "add": P-td*1.0*A,
                           "tp1": P+td*1.0*A, "tp2": P+td*2.0*A, "tp3": P+td*3.0*A,
                           "addDone": False, "tp1Done": False, "tp2Done": False,
                           "peakMfe": 0.0, "lastImproveTs": now_ms()}   # 利润巡航评估系统跟踪字段
                    pos[sym] = cur
                    trades.append({"id": new_trade_id(trades), "sym": sym, "dir": "多" if td > 0 else "空",
                                   "entryTime": bj_str(), "entry": P, "sizePct": round(f_size, 1),
                                   "stop": cur["stop"], "tp1": cur["tp1"], "tp2": cur["tp2"], "tp3": cur["tp3"],
                                   "status": "持仓中", "exitPrice": None, "exitTime": None,
                                   "pnl": None, "reason": "", "mode": "超短线", "realized": 0, "sig": round(S, 2)})
                    init_trade_costs(cur, trades[-1], FEE_TAKER, LIVE_SLIPPAGE_PCT)
                    events.append(f'🔁超短线·反向开{"多" if td > 0 else "空"} {sym} 第一手{f_size:.1f}% @ ${P:,.1f}'
                                  f'｜逆势信号被拦+强趋势{ss["tStr"]:+.1f}×ATR｜半仓｜限时{SC_HOLD_MIN}分钟'
                                  + ('｜🛡高波动态减半' if gate["sizeMult"] < 1 else ''))
                    mshadow_place(state, sym, td, P, A, trades[-1]["id"], events,
                              entry_th=scalp_dir_threshold(sym, ss, defg, td),
                              high_vol=bool((defg or {}).get("highVol")),
                              signal_price=ss.get("signalPrice", P),
                              exec_source=ss.get("execSource", "unknown"))
                else:
                    events.append(f'🕐 {sym} 反向开单价位已延伸 {cg2["ext"]:.1f}×ATR5 → 不追单，'
                                  f'{"回落至" if td > 0 else "反弹至"} ${cg2["waitLv"]:,.1f} 再评估')
            else:
                # ④上岗（2026-10-14 用户定案）：中趋势带不再只拦不开——顺势轻仓（1/4仓）开第一手，
                # 追单/闸门/连亏/冷静期纪律与高门槛带一致；仓位减半再减半，亏损冲击可控
                rev2_ok = (REV2_ON and abs(ss["tStr"]) >= REV2_TSTR_MIN
                           and not gate["blocked"] and not sc_gate["blocked"]
                           and now_ms() >= pause_until
                           and not sym_streak_blocked(sym, state, trades, SC_STREAK_N, events, hours=SC_STREAK_H, mode="超短线"))
                if rev2_ok:
                    cg3 = chase_check(state, "SC", sym, td, P, A, ss["hi"], ss["lo"], 0.6)
                    if cg3["pass"]:
                        f_size, a_size = FIRST*gate["sizeMult"]*REV2_SIZE, ADD*gate["sizeMult"]*REV2_SIZE
                        cur = {"sym": sym, "dir": td, "entry": P, "entryTime": bj_str(), "entryTs": now_ms(),
                               "sizePct": f_size, "addPct": a_size, "stop": P-td*1.5*A, "add": P-td*1.0*A,
                               "tp1": P+td*1.0*A, "tp2": P+td*2.0*A, "tp3": P+td*3.0*A,
                               "addDone": False, "tp1Done": False, "tp2Done": False,
                               "peakMfe": 0.0, "lastImproveTs": now_ms()}   # 利润巡航评估系统跟踪字段
                        pos[sym] = cur
                        trades.append({"id": new_trade_id(trades), "sym": sym, "dir": "多" if td > 0 else "空",
                                       "entryTime": bj_str(), "entry": P, "sizePct": round(f_size, 1),
                                       "stop": cur["stop"], "tp1": cur["tp1"], "tp2": cur["tp2"], "tp3": cur["tp3"],
                                       "status": "持仓中", "exitPrice": None, "exitTime": None,
                                       "pnl": None, "reason": "", "mode": "超短线", "realized": 0, "sig": round(S, 2), "src": "REV2"})
                        init_trade_costs(cur, trades[-1], FEE_TAKER, LIVE_SLIPPAGE_PCT)
                        events.append(f'🔁超短线·顺势补位开{"多" if td > 0 else "空"} {sym} 第一手{f_size:.1f}% @ ${P:,.1f}'
                                      f'｜逆势信号被拦+中趋势{ss["tStr"]:+.1f}×ATR｜¼仓试单｜限时{SC_HOLD_MIN}分钟'
                                      + ('｜🛡高波动态减半' if gate["sizeMult"] < 1 else ''))
                        mshadow_place(state, sym, td, P, A, trades[-1]["id"], events,
                              entry_th=scalp_dir_threshold(sym, ss, defg, td),
                              high_vol=bool((defg or {}).get("highVol")),
                              signal_price=ss.get("signalPrice", P),
                              exec_source=ss.get("execSource", "unknown"))
                    else:
                        events.append(f'🕐 {sym} 顺势补位价位已延伸 {cg3["ext"]:.1f}×ATR5 → 不追单，'
                                      f'{"回落至" if td > 0 else "反弹至"} ${cg3["waitLv"]:,.1f} 再评估')
                else:
                    mark = f"rev{td}:{round(P/(A or 1))}"
                    if state.setdefault("sc_rev_mark", {}).get(sym) != mark:
                        state["sc_rev_mark"][sym] = mark
                        events.append(f'🔮影子 {sym} 反向单把握不足（趋势{abs(ss["tStr"]):.1f}<{REV2_TSTR_MIN}×ATR），'
                                      f'严格只拦不开；若开则是{"多" if td > 0 else "空"} @ ${P:,.1f}（对照用）')
        elif now_ms() < pause_until:
            pass   # 同币种连续2次止损后的60分钟冷静期
        elif zone != "FLAT" and sym_streak_blocked(sym, state, trades, SC_STREAK_N, events, hours=SC_STREAK_H, mode="超短线"):
            pass   # 超短线连亏3次保护中（暂停2小时）
        elif zone != "FLAT" and (gate["blocked"] or sc_gate["blocked"]):
            # 闸门关闭静默拦截 → 可见性日志（2026-09-30）
            if sc_gate["blocked"]:
                pnl, nt = sc_gate.get("pnl"), sc_gate.get("trades")
                detail = (f'超短因子近7日模拟 {nt} 笔盈亏 {pnl*100:+.2f}%' if pnl is not None else '超短闸门关闭')
            else:
                detail = '防御/宏观/时段闸门关闭'
            gated_log(state, f"sc_gate|{sym}", events,
                      f'🔒 {sym} 超短线{"多" if dir0 > 0 else "空"}信号 {abs(S):.2f} 被闸门拦截：{detail} → 不开仓，放行条件恢复后自动开仓')
        elif zone != "FLAT" and not gate["blocked"] and not sc_gate["blocked"]:
            cg = chase_check(state, "SC", sym, dir0, P, A, ss["hi"], ss["lo"], 0.6)
            if not cg["pass"]:
                age = f'（锚{cg["age_h"]:.1f}小时前）' if cg.get("age_h") else ""
                events.append(f'🕐 {sym} 超短线{"多" if dir0 > 0 else "空"}信号已走出 {cg["ext"]:.1f}×ATR5'
                              f'（参考{"近3根5m极值" if cg["proxy"] else "信号触发价"} ${cg["ref"]:,.1f}{age}）→ 不追单，'
                              f'{"回落至" if dir0 > 0 else "反弹至"} ${cg["waitLv"]:,.1f} {"下方" if dir0 > 0 else "上方"}自动开第一手')
            else:
                f_size, a_size = FIRST*gate["sizeMult"], ADD*gate["sizeMult"]
                ct_note = ""
                if ct:                       # 逆势单半仓
                    f_size *= SC_CT_SIZE; a_size *= SC_CT_SIZE
                    ct_note = "｜⚠️逆势单半仓"
                cur = {"sym": sym, "dir": dir0, "entry": P, "entryTime": bj_str(), "entryTs": now_ms(),
                       "sizePct": f_size, "addPct": a_size, "stop": P-dir0*1.5*A, "add": P-dir0*1.0*A,
                       "tp1": P+dir0*1.0*A, "tp2": P+dir0*2.0*A, "tp3": P+dir0*3.0*A,
                       "addDone": False, "tp1Done": False, "tp2Done": False,
                       "peakMfe": 0.0, "lastImproveTs": now_ms()}   # 利润巡航评估系统跟踪字段
                pos[sym] = cur
                trades.append({"id": new_trade_id(trades), "sym": sym, "dir": "多" if dir0 > 0 else "空",
                               "entryTime": bj_str(), "entry": P, "sizePct": round(f_size, 1),
                               "stop": cur["stop"], "tp1": cur["tp1"], "tp2": cur["tp2"], "tp3": cur["tp3"],
                               "status": "持仓中", "exitPrice": None, "exitTime": None,
                               "pnl": None, "reason": "", "mode": "超短线", "realized": 0, "sig": round(S, 2)})
                init_trade_costs(cur, trades[-1], FEE_TAKER, LIVE_SLIPPAGE_PCT)
                events.append(f'🔥超短线开{"多" if dir0 > 0 else "空"} {sym} 第一手{f_size:.1f}% @ ${P:,.1f}'
                              + (f'｜补仓位 ${cur["add"]:,.1f} 再补{a_size:.1f}%' if SC_REAL_ADD_ON
                                 else f'｜真实补仓暂停｜补位仅影子 ${cur["add"]:,.1f}')
                              + f'｜限时{SC_HOLD_MIN}分钟' + ct_note
                              + ('｜🛡高波动态减半' if gate["sizeMult"] < 1 else ''))
                mshadow_place(state, sym, dir0, P, A, trades[-1]["id"], events,
                              entry_th=scalp_dir_threshold(sym, ss, defg, dir0),
                              high_vol=bool((defg or {}).get("highVol")),
                              signal_price=ss.get("signalPrice", P),
                              exec_source=ss.get("execSource", "unknown"))
        # —— 顺势回调通道（2026-09-22）：4h单边市里只拦逆势单却从不顺势开 → 全天零开单的根因。
        #    规则：趋势方向上，5m回踩日内VWAP/EMA20（短线超卖/超买）且最新K线企稳时开第一手 ——
        if (pos.get(sym) is None and SC_PULLBACK_ON and ss.get("trending")
                and now_ms() >= pause_until
                and now_ms() >= state.get("sym_pause", {}).get(f"超短线|{sym}", 0)   # 尊重超短线连亏保护
                and not gate["blocked"] and not sc_gate["blocked"]):
            td = ss["trendDir"]
            if scalp_dir_fused(sym, td, state, trades, state.get("sc_last_stop", {}).get(f"{sym}|{td}", 0)) \
                    or scalp_day_stops(sym, trades) >= 4:
                return pos.get(sym)   # 回调通道同样尊重单向/全日熔断（2026-10-01）
            ema20 = ss.get("ema20") or P
            zv = ss.get("zVwap") or 0.0
            pull = (td > 0 and (zv <= -0.5 or P <= ema20*1.001) and ss.get("lastBull")) or \
                   (td < 0 and (zv >= 0.5 or P >= ema20*0.999) and not ss.get("lastBull"))
            if pull:
                f_size, a_size = FIRST*gate["sizeMult"], ADD*gate["sizeMult"]
                stop0 = P-td*1.5*A
                note = (f'4h单边{"多" if td > 0 else "空"}（{ss["tStr"]:+.1f}×ATR）+5m回踩'
                        f'{"VWAP" if abs(zv) >= 0.5 else "EMA20"}企稳')
                if SC_PULLBACK_SHADOW:
                    mark = f"{td}:{round(P/(A or 1))}"      # 价格每移动1×ATR5才允许再开影子仓，防刷屏
                    if state.setdefault("sc_shadow_mark", {}).get(sym) != mark:
                        state["sc_shadow_mark"][sym] = mark
                        pbshadow_place(state, sym, td, P, A, ss["tStr"], events)   # 完整持仓跟踪（2026-10-12改造）
                else:
                    cur = {"sym": sym, "dir": td, "entry": P, "entryTime": bj_str(), "entryTs": now_ms(),
                           "sizePct": f_size, "addPct": a_size, "stop": stop0, "add": P-td*1.0*A,
                           "tp1": P+td*1.0*A, "tp2": P+td*2.0*A, "tp3": P+td*3.0*A,
                           "addDone": False, "tp1Done": False, "tp2Done": False,
                           "peakMfe": 0.0, "lastImproveTs": now_ms()}   # 利润巡航评估系统跟踪字段
                    pos[sym] = cur
                    trades.append({"id": new_trade_id(trades), "sym": sym, "dir": "多" if td > 0 else "空",
                                   "entryTime": bj_str(), "entry": P, "sizePct": round(f_size, 1),
                                   "stop": cur["stop"], "tp1": cur["tp1"], "tp2": cur["tp2"], "tp3": cur["tp3"],
                                   "status": "持仓中", "exitPrice": None, "exitTime": None,
                                   "pnl": None, "reason": "", "mode": "超短线", "realized": 0, "sig": round(S, 2)})
                    init_trade_costs(cur, trades[-1], FEE_TAKER, LIVE_SLIPPAGE_PCT)
                    events.append(f'🌊超短线·顺势回调开{"多" if td > 0 else "空"} {sym} 第一手{f_size:.1f}% @ ${P:,.1f}'
                                  + f'｜{note}'
                                  + (f'｜补仓位 ${cur["add"]:,.1f} 再补{a_size:.1f}%' if SC_REAL_ADD_ON
                                     else f'｜真实补仓暂停｜补位仅影子 ${cur["add"]:,.1f}')
                                  + f'｜限时{SC_HOLD_MIN}分钟'
                                  + ('｜🛡高波动态减半' if gate["sizeMult"] < 1 else ''))
                    mshadow_place(state, sym, td, P, A, trades[-1]["id"], events,
                              entry_th=scalp_dir_threshold(sym, ss, defg, td),
                              high_vol=bool((defg or {}).get("highVol")),
                              signal_price=ss.get("signalPrice", P),
                              exec_source=ss.get("execSource", "unknown"))
        return pos.get(sym)

    d = cur["dir"]
    last = next((t for t in reversed(trades)   # 排除 local 合并单：只认引擎自己开的仓
                 if t["sym"] == sym and t.get("mode") == "超短线" and t["exitPrice"] is None
                 and not t.get("local")), None)
    if last is None:
        pos[sym] = None; return None
    hold_m = (now_ms()-cur["entryTs"])/60000
    hit_dn = lambda lv: P <= lv if d > 0 else P >= lv
    hit_up = lambda lv: P >= lv if d > 0 else P <= lv
    # —— 利润巡航评估系统（仅超短线，2026-09-23）：已赚手续费后盈利停滞 → 平仓保护利润 ——
    mfe = (P/cur["entry"]-1) if d > 0 else (1-P/cur["entry"])
    stall = False
    if SC_STALL_ON:
        step = SC_STALL_STEP*A/cur["entry"]                     # "明显利润"=峰值再涨0.2×ATR5
        if mfe > cur.get("peakMfe", 0.0)+step:                  # 有明显利润增长 → 重置停滞计时
            cur["peakMfe"] = mfe; cur["lastImproveTs"] = now_ms()
        stall = (mfe > SC_FEE_RT                                # 前提：浮盈已覆盖往返手续费
                 and now_ms()-cur.get("lastImproveTs", cur["entryTs"]) > SC_STALL_MIN*60000)
    reason = None
    if hit_dn(cur["stop"]): reason = "触发止损"
    elif hit_up(cur["tp3"]): reason = "止盈3清仓"
    elif hold_m >= SC_HOLD_MIN: reason = f"超短线限时{SC_HOLD_MIN}分钟到点平仓"
    elif stall: reason = f"利润巡航评估：盈利停滞{SC_STALL_MIN}分钟，平仓保护利润"
    elif (1 if S > 0 else -1) == -d and abs(S) >= 0.6: reason = "超短线信号反转"
    if reason:
        last["signalPriceAtExit"] = ss.get("signalPrice", P)
        last["execSource"] = ss.get("execSource", "unknown")
        if reason == "触发止损":
            # 保留止损触发价与真实执行价的偏差；exitPrice仍是P，绝不伪为止损价。
            last["stopSignalPrice"] = cur["stop"]
            last["stopExecGapPct"] = round((P/cur["stop"]-1)*100, 8) if cur["stop"] else None
        pnl = close_trade(cur, last, P, reason, fund=fund)
        pos[sym] = None
        events.append(f"🏁 {sym} 超短线平仓 @ ${P:,.1f}（{reason}，{last['netPnl']:+.2f}%）")
        if reason == "触发止损":   # 记录本方向止损时间（止损后2h内同方向再开仓需信号≥SC_REENTRY_TH）
            state.setdefault("sc_last_stop", {})[f"{sym}|{d}"] = now_ms()
            consec = 0
            for t in reversed(trades):
                if t.get("mode") != "超短线" or t["sym"] != sym or t.get("pnl") is None: continue
                if t.get("reason") == "触发止损": consec += 1
                else: break
            if consec >= 2:
                state.setdefault("scalp_pause", {})[sym] = now_ms()+60*60000
                events.append(f"⏸ {sym} 超短线连续{consec}次止损，暂停开新仓60分钟，震荡市不反复挨刀")
        return None
    if not cur["tp1Done"] and hit_up(cur["tp1"]):   # 止盈1落袋1/2，止损移到成本+0.1%费用缓冲
        closed_size = cur["sizePct"]/2
        record_partial_exit(cur, last, "止盈1", P, closed_size, mfe, fund, now_ms(),
                            FEE_TAKER, LIVE_SLIPPAGE_PCT)
        cur["tp1Done"] = True; cur["sizePct"] = cur["sizePct"]/2; cur["stop"] = cur["entry"]*(1+d*0.001)
        last["status"] = "止盈1减1/2"
        events.append(f'💰 {sym} 超短线止盈1平1/2 @ ${P:,.1f}，止损移至成本+费用 ${cur["stop"]:,.1f}（已锁定微盈）｜累计净权益 {last["realized"]:+.3f}%')
    if cur["tp1Done"] and not cur["tp2Done"] and hit_up(cur["tp2"]):
        closed_size = cur["sizePct"]/2
        record_partial_exit(cur, last, "止盈2", P, closed_size, mfe, fund, now_ms(),
                            FEE_TAKER, LIVE_SLIPPAGE_PCT)
        cur["tp2Done"] = True; cur["sizePct"] = cur["sizePct"]/2; cur["stop"] = cur["tp1"]
        last["status"] = "止盈2再减半"
        events.append(f"💰 {sym} 超短线止盈2再减半 @ ${P:,.1f}，止损上移至止盈1｜累计净权益 {last['realized']:+.3f}%")
    if SC_REAL_ADD_ON and not cur["addDone"] and hit_dn(cur["add"]):
        cur["addDone"] = True
        accrue_trade_funding(cur, last, fund, now_ms())
        add_pct = cur["addPct"]
        new_size = cur["sizePct"]+add_pct
        record_trade_leg(last, "补仓", add_pct, P, FEE_TAKER, LIVE_SLIPPAGE_PCT)
        cur["entry"] = (cur["entry"]*cur["sizePct"] + P*add_pct)/new_size
        cur["sizePct"] = new_size
        last["sizePct"] = round(new_size, 1); last["entry"] = cur["entry"]
        last["added"] = bj_str() + f" @ ${P:,.1f}"
        events.append(f"➕ {sym} 超短线补仓 {add_pct:.1f}% @ ${P:,.1f}，均价 ${cur['entry']:,.1f}")
    return pos.get(sym)

# ===================== 状态读写与主流程 =====================
def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"positions": {}, "positions_intra": {}, "positions_scalp": {}, "trades": [], "events": [],
                "arm": {}, "defense": {}, "sema": {}, "freeze": {}, "scalp_pause": {},
                "intra_flip_cd": {}, "intra_opp": {}, "intra_pause_until": 0}

def save_state(path, state):
    state["trades"] = state.get("trades", [])[-500:]
    state["events"] = state.get("events", [])[-100:]
    state["updated_at"] = bj_str()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)

DISCORD_SIGNAL_PREFIXES = ("🧭", "🔒", "🚧", "🚫", "🕐", "📉", "🧯")

def signal_zone(state, mode, sym):
    return (state.get("arm") or {}).get(f"{mode}:{sym}_z")

def discord_signal_levels(P, d, A, snap=None):
    """DC 新信号卡片的初始参考位；公式与对应模式的真实开仓分支保持一致。"""
    try:
        P, A = float(P), float(A)
        if A <= 0: return None
    except (TypeError, ValueError):
        return None
    stop0, tps = P-d*1.5*A, None
    if snap is not None:
        if STRUCT_ON:
            s_stop, _, _ = structural_stop(P, d, A, snap)
            if s_stop is not None and not STRUCT_SHADOW: stop0 = s_stop
        if STRUCT_TP_ALIGN:
            tps, _ = align_tp(P, d, A, snap)
            if STRUCT_SHADOW: tps = None
    if tps is None: tps = [P+d*1.0*A, P+d*2.0*A, P+d*3.0*A]
    return {"entry": P, "stop": stop0, "tp1": tps[0], "tp2": tps[1], "tp3": tps[2]}


def capture_discord_signal(state, before_zone, mode, code, sym, score, price, related_events, output,
                           atr=None, snap=None):
    """只在进入多/空信号区时记录一条，避免每 5 分钟重复推送同一信号。"""
    after_zone = signal_zone(state, code, sym)
    changed = after_zone in ("LONG", "SHORT") and after_zone != before_zone
    fallback = next((e for e in related_events if e.startswith(DISCORD_SIGNAL_PREFIXES)), None)
    if not changed and fallback is None:
        return
    zone = after_zone if changed else None
    if zone:
        direction = "多" if zone == "LONG" else "空"
    else:
        direction = "多" if (f"{mode}多" in fallback or "开多" in fallback) else "空"
    d = 1 if direction == "多" else -1
    meaningful = [e for e in related_events if not e.startswith("🔮")]
    output.append({
        "kind": "signal", "symbol": sym, "mode": mode, "direction": direction,
        "score": round(float(score), 4), "price": float(price),
        "levels": discord_signal_levels(price, d, atr, snap),
        "outcome": meaningful[-1] if meaningful else "信号已出现，本轮未产生开仓事件",
        "text": fallback or "",
    })

def run(state_path=STATE_PATH, select_path=SELECT_PATH):
    print(f"=== live_engine {bj_str()} ===", flush=True)
    state = load_state(state_path)
    events = []
    discord_signals = []
    # 1) 因子池
    try:
        with open(select_path, encoding="utf-8") as f:
            dyn500 = json.load(f)
        print(f"因子池: {dyn500.get('generated_at','?')} 波段{len(dyn500['selected'].get('波段',[]))} "
              f"日内{len(dyn500['selected'].get('日内',[]))}", flush=True)
    except Exception as e:
        print(f"⚠️ 因子池读取失败({e})，本轮只用静态锚", flush=True)
        dyn500 = {"selected": {}}
    # 2) 行情
    bn, errs = {}, []
    for k in SYMS:
        try:
            bn[k] = fetch_one(k)
            print(f"{k}: ${bn[k]['now']:,.1f}（{'OKX兜底' if bn[k].get('srcOKX') else '币安'}）", flush=True)
            if bn[k].get("srcOKX"):
                # 2026-10-29 用户反馈"价格与实盘有出入"：兜底换所时必须明示，防止按别所价格开单
                events.append(f"⚠️ {k} 本轮币安镜像全部不可达，使用 OKX 永续价格兜底——"
                              f"开单参考价与币安盘口可能有出入，以你的实盘盘口为准")
        except Exception as e:
            errs.append(f"{k}: {e}")
    if not bn:
        print("❌ 双币数据全部拉取失败: " + "; ".join(errs), flush=True)
        state.setdefault("events", []).append(f"[{bj_str()}] ❌ 数据拉取失败，本轮跳过")
        save_state(state_path, state)
        return 1
    # 3) 动态因子层
    try:
        DYNC = dyn_compute_all(bn, dyn500)
        for k in bn:
            if k not in DYNC: continue
            bn[k]["dynSW"] = DYNC[k]["sw"]["score"] if DYNC[k].get("sw") else None
            bn[k]["dynID"] = DYNC[k]["id"]["score"] if DYNC[k].get("id") else None
            ns = DYNC[k].get("ns")
            if ns and ns["triggered"]:
                # 2026-09-19 加强：消息市有尾巴，60分钟常常不够（9-17 案例：防御触发后1小时内行情仍单边延续），
                # 冻结期下限提至 120 分钟；因子自定义更长冻结期时仍从其长
                fz = max(120, max(x["freeze"] for x in ns["triggered"]))
                state.setdefault("freeze", {})[k] = now_ms()+fz*60000
                events.append(f"⚠️ {k} 消息面动态防御触发（{len(ns['triggered'])}条警报）→ {fz}分钟内禁止开新仓")
    except Exception as e:
        print(f"⚠️ 动态因子层异常({e})，本轮只用静态锚", flush=True)
        DYNC = {}
    # 3b) 快速降权影子日志（2026-10-29 用户批"先挂影子上传到云端一起跑"）：
    #     只记录 生产分/对照分/当时价，不干预任何实盘信号；攒约8天后比较两条分的前向收益预测力
    if ID_FASTSHADOW_ON:
        fslog = state.setdefault("id_fastshadow", {"log": []})["log"]
        for k in bn:
            idd = (DYNC.get(k) or {}).get("id")
            if idd and idd.get("altScore") is not None:
                fslog.append({"t": now_ms(), "sym": k, "prod": round(idd["score"], 4),
                              "alt": round(idd["altScore"], 4), "px": bn[k]["now"],
                              "n": idd.get("derated", 0)})
        state["id_fastshadow"]["log"] = fslog[-1500:]
    # 4) 防御层与闸门
    DEFG = {}
    for k in bn:
        try: DEFG[k] = compute_defense(k, bn[k], state)
        except Exception as e: print(f"⚠️ {k} 防御层异常: {e}", flush=True)
    MACROG = macro_gate(); TIMEG = time_gate()
    # 5) 信号 + 引擎
    trade_events_before = len(events)
    for k in bn:
        gate = def_gate(k, DEFG, DYNC, MACROG, TIMEG, state)
        try:
            sig = compute_signal(bn[k])
            snap4 = struct_snap(bn[k].get("h4"), sig["price"])
            had_sw_pos = bool(state.get("positions", {}).get(k))
            sw_trade_n = len(state.get("trades", []))
            sw_before = signal_zone(state, "SW", k)
            sw_event_start = len(events)
            trade_engine(k, sig, state, gate, DYNC, events, snap=snap4, h4=bn[k].get("h4"),
                         fund=bn[k].get("fund"))
            capture_discord_signal(state, sw_before, "波段", "SW", k, sig["finalPos"], sig["price"],
                                   events[sw_event_start:], discord_signals, atr=sig["atr"], snap=snap4)
            sw_real_id = (state["trades"][-1].get("id")
                          if len(state.get("trades", [])) > sw_trade_n else None)
            sw_trend_shadow(k, bn[k].get("h4"), sig, state, events,
                            had_pos=had_sw_pos, real_id=sw_real_id)
            print(f"{k} 波段: S={sig['S']:+.2f} dyn={sig['dynSW'] if sig['dynSW'] is not None else '—'} "
                  f"finalPos={sig['finalPos']:+.2f} 持仓={'有' if state['positions'].get(k) else '无'}", flush=True)
        except Exception as e:
            print(f"⚠️ {k} 波段引擎异常: {e}", flush=True)
            import traceback; traceback.print_exc()
        try:
            igate = intra_regime_gate(k, bn[k], DYNC) if k in DYNC else {"blocked": False, "pnl": None}
            isig = compute_intraday(bn[k], k, state)
            snap1 = struct_snap(bn[k].get("k1h"), isig["price"])
            id_before = signal_zone(state, "ID", k)
            id_event_start = len(events)
            trade_engine_intra(k, isig, state, gate, igate, events, snap=snap1,
                               fund=bn[k].get("fund"))
            capture_discord_signal(state, id_before, "日内", "ID", k, isig["sig"], isig["price"],
                                   events[id_event_start:], discord_signals, atr=isig["atr4"], snap=snap1)
            idalt_update(k, bn[k].get("k1h"), state, events)   # 日内离场影子（止盈1.4R+巡航对照）
            idtshadow_update(k, bn[k].get("h4"), state, events)
            print(f"{k} 日内: sig={isig['sig']:+.2f} 持仓={'有' if state['positions_intra'].get(k) else '无'}"
                  f" 闸门={'关' if igate['blocked'] else '开'}", flush=True)
        except Exception as e:
            print(f"⚠️ {k} 日内引擎异常: {e}", flush=True)
            import traceback; traceback.print_exc()
        try:
            sc_gate = scalp_regime_gate(k, DYNC)
            dyn_sc = (DYNC.get(k, {}).get("sc") or {}).get("score") if DYNC else None
            ssig = compute_scalp(bn[k], dyn_sc)
            scalp_execution_log(state, k, ssig)
            sc_before = signal_zone(state, "SC", k)
            sc_event_start = len(events)
            trade_engine_scalp(k, ssig, state, gate, sc_gate, DEFG.get(k), events,
                               fund=bn[k].get("fund"))
            capture_discord_signal(state, sc_before, "超短线", "SC", k, ssig["ssig"], ssig["price"],
                                   events[sc_event_start:], discord_signals, atr=ssig["atr5"])
            addshadow_update(k, ssig, state, DEFG.get(k), events)   # 真实不补仓 vs ALWAYS vs CONDITIONAL
            mshadow_update(k, bn[k].get("k5", []), state, events)
            lockshadow_update(k, bn[k].get("k5", []), state, events)   # 双底线锁盈影子（2026-11-01）
            pbshadow_update(k, bn[k].get("k5", []), state, events)   # 回调影子持仓推进（2026-10-12）
            print(f"{k} 超短线: sig={ssig['ssig']:+.2f} 持仓={'有' if state['positions_scalp'].get(k) else '无'}"
                  f" 闸门={'关' if sc_gate['blocked'] else '开'}", flush=True)
        except Exception as e:
            print(f"⚠️ {k} 超短线引擎异常: {e}", flush=True)
            import traceback; traceback.print_exc()
    # 6) 信号快照（网页展示用）
    state["signals"] = {}
    for k in bn:
        try:
            sig = compute_signal(bn[k])
            isig_ok = state.get("sema", {}).get(k)
            state["signals"][k] = {
                "price": bn[k]["now"], "S": sig["S"], "dynSW": sig["dynSW"],
                "finalPos": sig["finalPos"], "atr": sig["atr"], "risk": sig["risk"],
                "intraSig": isig_ok,
                "swLive": DYNC.get(k, {}).get("sw", {}).get("live") if DYNC else None,
                "idLive": DYNC.get(k, {}).get("id", {}).get("live") if DYNC else None,
                "scalpSig": (DYNC.get(k, {}).get("sc") or {}).get("score") if DYNC else None,
                "scLive": DYNC.get(k, {}).get("sc", {}).get("live") if DYNC else None,
            }
        except Exception:
            pass
    # 7) 落盘（追单类事件去重：与最近20条完全相同的不再重复记录，防止每15分钟刷屏）
    for ev in events:
        print("  " + ev, flush=True)
    recent = set(state.get("events", [])[-20:])
    for e in events:
        line = f"[{bj_str()}] {e}"
        if not any(e in r for r in recent):
            state.setdefault("events", []).append(line)
    save_state(state_path, state)
    TRADE_ICONS = ("🆕", "⚡", "🔥", "🛑", "💰", "🔄", "🏁", "🛡", "⏰", "🩹")
    trade_evs = [e for e in events if e.startswith(TRADE_ICONS)]
    print(f"完成：{len(events)} 条事件（{len(trade_evs)} 条交易类），状态已写入 {state_path}", flush=True)
    # 交易类事件写入标记文件，供 workflow 决定是否发邮件（只含开平仓等交易事件，不含追单提示等噪音）
    if trade_evs:
        with open("data/live_events_pending.txt", "w", encoding="utf-8") as f:
            f.write("\n".join(trade_evs))
    # Discord 使用独立队列，不改变原有邮件范围；补齐补仓、反向/回调开仓与止损移动事件。
    DISCORD_TRADE_ICONS = TRADE_ICONS + ("➕", "🔁", "🌊", "🪜", "⏸")
    discord_trade_evs = [e for e in events if e.startswith(DISCORD_TRADE_ICONS)]
    if discord_signals or discord_trade_evs:
        payload = {"generated_at": bj_str(), "signals": discord_signals, "events": discord_trade_evs}
        with open("data/discord_events_pending.json", "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    return 0

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default=STATE_PATH)
    ap.add_argument("--select", default=SELECT_PATH)
    a = ap.parse_args()
    sys.exit(run(a.state, a.select))
