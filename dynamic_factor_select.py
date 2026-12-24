# -*- coding: utf-8 -*-
"""动态因子选型 v2：分类回测 + 币安/OKX 双源验证。
回测方法按类别区分：
  波段/日内/超短线 → 信号模拟交易：滚动z→方向仓位→扣除万4换手费 → 夏普率/胜率/IC
  超跌超涨防护     → 反转命中率：|z|>2 极值点后 2h 收益方向命中率
  消息面防护       → 事件研究法：警报触发后 1h 大波动概率 vs 无条件基线（提升倍数）
验证：币安全期+近期IC方向一致；OKX 近期IC同号交叉验证（不同号权重减半）。
输出：每类全部有效因子上岗（≥100个），含每因子的夏普/胜率/命中率/提升倍数。
"""
import requests, time, json, sys, os, warnings
import numpy as np
import pandas as pd
import sqlite3

warnings.filterwarnings("ignore")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dsl
from dsl import compile_formula
from robust_validation import (DIRECTION_CATS, select_family_representatives,
                               walk_forward_slices)

# 默认完全保留旧生产流程；ROBUST_VALIDATION=1 仅用于隔离研究运行。
ROBUST = os.environ.get("ROBUST_VALIDATION") == "1"
DATA_DIR = os.environ.get("FACTOR_DATA_DIR", "data/factor5000")
FACTOR_OUTPUT = os.environ.get("FACTOR_OUTPUT", os.path.join(DATA_DIR, "selected_top500.json"))
FACTOR_IC_OUTPUT = os.environ.get("FACTOR_IC_OUTPUT", os.path.join(DATA_DIR, "ic_all.csv"))
FACTOR_SUMMARY_OUTPUT = os.environ.get("FACTOR_SUMMARY_OUTPUT", os.path.join(DATA_DIR, "daily_summary.txt"))

BNA = "https://fapi.binance.com"
# 币安期货镜像域名列表（2026-09-01 新增）：主站路由不稳定时按顺序自动切换，与网页端5镜像竞速同策略
BN_HOSTS = ["https://fapi.binance.com", "https://fapi1.binance.com", "https://fapi2.binance.com",
            "https://fapi3.binance.com", "https://fapi4.binance.com"]
OKX = "https://www.okx.com"
S = requests.Session(); S.headers.update({"User-Agent": "Mozilla/5.0"})
CACHE = os.environ.get("FACTOR_CACHE_DIR", os.path.join(DATA_DIR, "cache"))
os.makedirs(CACHE, exist_ok=True)
for _output in (FACTOR_OUTPUT, FACTOR_IC_OUTPUT, FACTOR_SUMMARY_OUTPUT):
    _parent = os.path.dirname(_output)
    if _parent: os.makedirs(_parent, exist_ok=True)

def dedupe_same_category(rows):
    """同类别同ID仅保留最后一次专项评估；跨类别复用不属于重复。"""
    return list({(r["id"], r["cat"]): r for r in rows}.values())

def get(base, path, params, retries=3):
    for i in range(retries):
        try:
            r = S.get(base + path, params=params, timeout=30)
            if r.status_code == 200: return r.json()
            time.sleep(2 * (i + 1))
        except Exception:
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"GET {path} failed")

def bn_get(path, params):
    """币安期货多镜像容灾：主站→fapi1~fapi4 顺序尝试，任一可用即用"""
    last = None
    for h in BN_HOSTS:
        try:
            return get(h, path, params, retries=2)
        except Exception as e:
            last = e
            print(f"  ⚠️ 币安镜像 {h} 不可用，切换下一个", flush=True)
    raise RuntimeError(f"币安5镜像全部不可用: {path} ({last})")

def bn_klines(symbol, interval, days):
    end = int(time.time() * 1000); start = end - days * 86400000
    rows, cur = [], start
    while cur < end:
        data = bn_get("/fapi/v1/klines", {"symbol": symbol, "interval": interval,
                                          "startTime": cur, "limit": 1500})
        if not data: break
        rows.extend(data); cur = data[-1][0] + 1
        if len(data) < 1500: break
        time.sleep(0.12)
    df = pd.DataFrame(rows, columns=["t","o","h","l","c","v","ct","qv","n","tb","tq","ig"])
    df = df[["t","o","h","l","c","v","tb"]].astype(float)
    df["t"] = df["t"].astype(np.int64)
    return df.drop_duplicates("t").reset_index(drop=True)

def okx_klines(inst, bar, days):
    """OKX history-candles：每页100根，newest-first，after=比该ts早的分页"""
    rows, after = [], None
    need = {"1H": 24, "4H": 6, "15m": 96, "5m": 288, "1D": 1}[bar] * days
    while len(rows) < need:
        p = {"instId": inst, "bar": bar, "limit": "100"}
        if after: p["after"] = str(after)
        d = get(OKX, "/api/v5/market/history-candles", p)
        arr = d.get("data") or []
        if not arr: break
        rows.extend(arr); after = int(arr[-1][0]) - 1
        if len(arr) < 100: break
        time.sleep(0.1)
    if not rows: raise RuntimeError(f"OKX {inst} {bar} 无数据")
    df = pd.DataFrame(rows).iloc[:, :6]
    df.columns = ["t","o","h","l","c","v"]
    df = df.astype(float); df["t"] = df["t"].astype(np.int64)
    df = df.sort_values("t").reset_index(drop=True)
    df["tb"] = df["v"] * 0.5      # OKX 无 taker 字段，中性占位
    return df

BYBIT = "https://api.bybit.com"

def bybit_klines(symbol, interval_min, days):
    """Bybit v5 线性永续K线：第三备用源（云端币安/OKX 都被地域限制时启用）"""
    end = int(time.time() * 1000); start = end - days * 86400000
    rows, cur = [], start
    while cur < end:
        d = get(BYBIT, "/v5/market/kline", {"category": "linear", "symbol": symbol,
                                            "interval": str(interval_min), "start": cur, "limit": 1000})
        arr = (d.get("result") or {}).get("list") or []
        if not arr: break
        arr = sorted(arr, key=lambda x: int(x[0]))
        rows.extend(arr); cur = int(arr[-1][0]) + 1
        if len(arr) < 1000: break
        time.sleep(0.12)
    if not rows: raise RuntimeError(f"Bybit {symbol} {interval_min}m 无数据")
    df = pd.DataFrame([r[:6] for r in rows], columns=["t","o","h","l","c","v"])
    df = df.astype(float); df["t"] = df["t"].astype(np.int64)
    df = df.sort_values("t").drop_duplicates("t").reset_index(drop=True)
    df["tb"] = df["v"] * 0.5      # 中性占位
    return df

def load_data():
    stamp = os.path.join(CACHE, "stamp_v2.txt")
    fresh = os.path.exists(stamp) and (time.time() - os.path.getmtime(stamp)) < 20 * 3600
    names = []
    for src in ["bn", "okx"]:
        for sym in (["BTCUSDT", "ETHUSDT"] if src == "bn" else ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]):
            for tf in (["4h","1h","15m","5m","1d"] if src == "bn" else ["4H","1H","15m","5m","1D"]):
                names.append(f"{src}_{sym}_{tf}")
    if fresh and "--refresh" not in sys.argv:
        try:
            D = {n: pd.read_csv(f"{CACHE}/{n}.csv") for n in names}
            fund = {s: pd.read_csv(f"{CACHE}/bn_{s}_fund.csv") for s in ["BTCUSDT","ETHUSDT"]}
            oi = {s: pd.read_csv(f"{CACHE}/bn_{s}_oi.csv") for s in ["BTCUSDT","ETHUSDT"]}
            print("使用缓存数据（币安+OKX）", flush=True)
            return D, fund, oi
        except Exception:
            pass
    print("拉取数据（币安→Bybit→OKX 三级容灾，约2-4分钟）...", flush=True)
    D = {}
    bn_ok = True
    try:
        for sym in ["BTCUSDT", "ETHUSDT"]:
            for tf, days in [("4h",250),("1h",250),("15m",120),("5m",60),("1d",500)]:
                D[f"bn_{sym}_{tf}"] = bn_klines(sym, tf, days)
                D[f"bn_{sym}_{tf}"].to_csv(f"{CACHE}/bn_{sym}_{tf}.csv", index=False)
            print(f"  币安 {sym} 完成", flush=True)
    except Exception as e:
        bn_ok = False
        print(f"  ⚠️ 币安不可达（{e}）", flush=True)
        D = {k: v for k, v in D.items() if not k.startswith("bn_")}
    if not bn_ok:
        # 第二备用：Bybit（云端美国服务器常被币安/OKX 同时地域限制时用它）
        try:
            imap = {"4h":240,"1h":60,"15m":15,"5m":5,"1d":"D"}
            for sym in ["BTCUSDT", "ETHUSDT"]:
                for tf, days in [("4h",250),("1h",250),("15m",120),("5m",60),("1d",500)]:
                    D[f"bn_{sym}_{tf}"] = bybit_klines(sym, imap[tf], days)
                    D[f"bn_{sym}_{tf}"].to_csv(f"{CACHE}/bn_{sym}_{tf}.csv", index=False)
                print(f"  Bybit {sym} 完成（顶替币安主源）", flush=True)
            bn_ok = True
        except Exception as e:
            print(f"  ⚠️ Bybit 也不可达（{e}）", flush=True)
            D = {k: v for k, v in D.items() if not k.startswith("bn_")}
    okx_ok = True
    try:
        for inst in ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]:
            # 研究模式必须覆盖早期滚动验证段；旧生产模式仍维持原请求量。
            okx_days = [("4H",250),("1H",250),
                        ("15m",120 if ROBUST else 30),("5m",60 if ROBUST else 14),("1D",500)]
            for bar, days in okx_days:
                D[f"okx_{inst}_{bar}"] = okx_klines(inst, bar, days)
                D[f"okx_{inst}_{bar}"].to_csv(f"{CACHE}/okx_{inst}_{bar}.csv", index=False)
            print(f"  OKX {inst} 完成", flush=True)
    except Exception as e:
        okx_ok = False
        print(f"  ⚠️ OKX 不可达（{e}），双源验证自动降级", flush=True)
        D = {k: v for k, v in D.items() if not k.startswith("okx_")}
    if not bn_ok and okx_ok:
        # 币安/Bybit 都挂了：用 OKX 数据冒充主源，双源验证自动降级为单源自验
        tfmap = {"4h":"4H","1h":"1H","15m":"15m","5m":"5m","1d":"1D"}
        smap = {"BTCUSDT":"BTC-USDT-SWAP","ETHUSDT":"ETH-USDT-SWAP"}
        for sym, inst in smap.items():
            for tf, bar in tfmap.items():
                D[f"bn_{sym}_{tf}"] = D[f"okx_{inst}_{bar}"].copy()
                D[f"bn_{sym}_{tf}"].to_csv(f"{CACHE}/bn_{sym}_{tf}.csv", index=False)
        bn_ok = True
        print("  已用 OKX 数据顶替币安主源", flush=True)
    if not bn_ok:
        raise RuntimeError("币安/Bybit/OKX 全部不可达，本次回测无法进行")
    fund, oi = {}, {}
    for sym in ["BTCUSDT", "ETHUSDT"]:
        try:
            f = bn_get("/fapi/v1/fundingRate", {"symbol": sym, "limit": 1000})
            fund[sym] = pd.DataFrame({"t": [x["fundingTime"] for x in f],
                                      "r": [float(x["fundingRate"]) for x in f]})
            o = bn_get("/futures/data/openInterestHist", {"symbol": sym, "period": "1h", "limit": 500})
            oi[sym] = pd.DataFrame({"t": [x["timestamp"] for x in o],
                                    "v": [float(x["sumOpenInterest"]) for x in o]})
        except Exception as e:
            print(f"  ⚠️ 币安资金费率/OI 拉取失败（{e}），用空表降级", flush=True)
            fund[sym] = pd.DataFrame({"t": [], "r": []})
            oi[sym] = pd.DataFrame({"t": [], "v": []})
        fund[sym].to_csv(f"{CACHE}/bn_{sym}_fund.csv", index=False)
        oi[sym].to_csv(f"{CACHE}/bn_{sym}_oi.csv", index=False)
    with open(stamp, "w") as fp: fp.write(str(time.time()))
    return D, fund, oi

def resample(df, rule):
    d = df.set_index(pd.to_datetime(df["t"], unit="ms"))
    g = d.resample(rule).agg({"t":"first","o":"first","h":"max","l":"min",
                              "c":"last","v":"sum","tb":"sum"}).dropna()
    return g.reset_index(drop=True)

def asof_series(base_t, aux_t, aux_v):
    if len(aux_t) == 0: return np.full(len(base_t), np.nan)
    s = pd.Series(np.asarray(aux_v, dtype=float), index=pd.to_datetime(aux_t, unit="ms"))
    return s.reindex(pd.to_datetime(base_t, unit="ms"), method="ffill").values

TF2PD = {"4h":6,"1h":24,"15m":96,"5m":288,"1d":1,"30m":48,"8h":3}
def base_pd(tf):
    for k in ["15m","5m","4h","1h","30m","8h","1d"]:
        if k in tf: return TF2PD[k]
    return 24

# 数据源键映射：因子 tf → (币安缓存键后缀, OKX缓存键后缀)
TFKEY = [("15m","15m","15m"), ("5m","5m","5m"), ("30m","15m","15m"),
         ("4h","4h","4H"), ("8h","4h","4H"), ("1h","1h","1H"), ("1d","1d","1D")]
def src_keys(tf):
    for pat, b, o in TFKEY:
        if pat in tf: return b, o
    return "1h", "1H"

def build_env(df, fund_s=None, oi_s=None, ratio_s=None):
    c = df["c"].values.astype(float); o = df["o"].values.astype(float)
    h = df["h"].values.astype(float); l = df["l"].values.astype(float)
    v = df["v"].values.astype(float); tb = df["tb"].values.astype(float)
    t = df["t"].values
    fund = asof_series(t, fund_s["t"], fund_s["r"]) if fund_s is not None and len(fund_s) else np.full(len(t), np.nan)
    oiv = asof_series(t, oi_s["t"], oi_s["v"]) if oi_s is not None and len(oi_s) else np.full(len(t), np.nan)
    ratio = asof_series(t, ratio_s["t"], ratio_s["r"]) if ratio_s is not None else np.full(len(t), np.nan)
    ret = np.concatenate([[np.nan], c[1:]/c[:-1]-1])
    tp = (h+l+c)/3; day = (t//86400000).astype(float)
    pv = pd.Series(tp*v).groupby(day).cumsum().values
    vv = pd.Series(v).groupby(day).cumsum().values
    with np.errstate(divide="ignore", invalid="ignore"): vwap = pv/vv
    tod = ((t//60000)%1440).astype(float)
    return dict(c=c,o=o,h=h,l=l,v=v,tb=tb,t=t,fund=fund,oi_=oiv,ratio=ratio,
                ret=ret,vwap=vwap,tod=tod,day=day,ABS=np.abs)

def spearman(a, b, min_n=100):
    a, b = pd.Series(a), pd.Series(b)
    m = a.notna() & b.notna() & np.isfinite(a) & np.isfinite(b)
    if m.sum() < min_n: return np.nan, int(m.sum())
    ra, rb = a[m].rank(), b[m].rank()
    if ra.std() == 0 or rb.std() == 0: return np.nan, int(m.sum())
    return float(ra.corr(rb)), int(m.sum())

def eval_factor(src, env):
    g = {k: getattr(dsl, k) for k in dir(dsl) if not k.startswith("_")}
    g.update(env); g["np"] = np
    exec(compile(src, "<f>", "exec"), g)
    out = g.get("OUT")
    if out is None: return None
    arr = np.asarray(out, dtype=float) if np.ndim(out) else np.full(len(env["c"]), float(out))
    return arr if len(arr) == len(env["c"]) else None

def roll_z(fac, w):
    s = pd.Series(fac)
    m = s.rolling(w, min_periods=max(20, w//3)).mean()
    sd = s.rolling(w, min_periods=max(20, w//3)).std()
    with np.errstate(divide="ignore", invalid="ignore"):
        return ((s-m)/sd).values

def trade_sim(fac, c, pd_, dir_):
    """连续调仓回测（与合成器实际用法一致）：仓位 = dir×clip(z,-1,1)，万4换手费
    → (年化夏普, 活跃bar胜率, 累计利润率, 活跃占比)"""
    z = roll_z(fac, 3*pd_ + 20)
    pos = np.where(np.isfinite(z), dir_ * np.clip(z, -1, 1), 0.0)
    rets = np.concatenate([[0.0], c[1:]/c[:-1]-1])
    dpos = np.abs(np.diff(pos, prepend=0))
    strat = pos*rets - 0.0004*dpos
    sd = np.nanstd(strat)
    if sd <= 0 or np.isnan(sd): return np.nan, np.nan, np.nan, 0.0
    sharpe = float(np.nanmean(strat)/sd*np.sqrt(pd_*365))
    act = strat[np.abs(pos) > 0.25]
    win = float(np.mean(act > 0)) if len(act) >= 50 else np.nan
    pnl = float(np.nansum(strat))
    return sharpe, win, pnl, float(np.mean(np.abs(pos) > 0.25))


def trade_sim_robust(fac, c, pd_, dir_):
    """研究专用：t收盘生成的仓位从t+1收益开始生效，并计万4换手费。"""
    z = roll_z(fac, 3*pd_ + 20)
    signal_pos = np.where(np.isfinite(z), dir_ * np.clip(z, -1, 1), 0.0)
    pos = np.concatenate([[0.0], signal_pos[:-1]])
    rets = np.concatenate([[0.0], c[1:]/c[:-1]-1])
    dpos = np.abs(np.diff(pos, prepend=0))
    strat = pos*rets - 0.0004*dpos
    sd = np.nanstd(strat)
    if sd <= 0 or np.isnan(sd): return np.nan, np.nan, np.nan, 0.0
    sharpe = float(np.nanmean(strat)/sd*np.sqrt(pd_*365))
    act = strat[np.abs(pos) > 0.25]
    win = float(np.mean(act > 0)) if len(act) >= 50 else np.nan
    pnl = float(np.nansum(strat))
    return sharpe, win, pnl, float(np.mean(np.abs(pos) > 0.25))


def os_hit_rate(fac, c, pd_, dir_):
    """超跌超涨：|z|>2 极值点后 2h 收益方向命中率"""
    z = roll_z(fac, 3*pd_ + 20)
    hz = max(1, pd_//12)
    fwd = np.concatenate([c[hz:]/c[:-hz]-1, [np.nan]*hz])
    mask = (np.abs(z) > 2) & np.isfinite(fwd)
    if mask.sum() < 30: return np.nan, int(mask.sum())
    hit = np.mean(np.sign(fwd[mask]*dir_*np.sign(z[mask])) > 0)
    return float(hit), int(mask.sum())

def ns_lift(alert, c, pd_):
    """消息面事件研究：警报后 1h |收益|>1.2% 的概率 vs 基线"""
    hz = max(1, pd_//24)
    fwd = np.abs(np.concatenate([c[hz:]/c[:-hz]-1, [np.nan]*hz]))
    big = (fwd > 0.012) & np.isfinite(fwd)
    base = big[np.isfinite(fwd)].mean()
    m = (alert > 0.5) & np.isfinite(fwd)
    if m.sum() < 20 or base <= 0: return np.nan, int(m.sum()), float(base)
    return float(big[m].mean()/base), int(m.sum()), float(base)

def main():
    # 隔离研究的拒绝诊断；不改变任何筛选条件。仅设置输出路径时记录。
    diagnostics = []
    diagnostics_output = os.environ.get("FACTOR_DIAGNOSTICS_OUTPUT", "")
    db = sqlite3.connect(os.path.join(DATA_DIR, "factors.db"))
    rows = db.execute("""SELECT f.id, f.cat, f.name, f.formula, f.tf, r.per_day
                         FROM factors f JOIN runnable r ON f.id = r.id""").fetchall()
    if ROBUST and os.environ.get("FACTOR_LIMIT"):
        rows = rows[:max(1, int(os.environ["FACTOR_LIMIT"]))]
    print(f"待回测因子 {len(rows)} 个（{'无泄漏滚动研究' if ROBUST else '旧生产流程'}）", flush=True)
    D, fund, oi = load_data()
    # 币安/OKX 各自的 ETH/BTC 汇率序列
    ratios = {}
    for src, b, e in [("bn","BTCUSDT","ETHUSDT"), ("okx","BTC-USDT-SWAP","ETH-USDT-SWAP")]:
        for tf in ["4h","1h","15m","5m","1d"] if src=="bn" else ["4H","1H","15m","5m","1D"]:
            kb, ke = f"{src}_{b}_{tf}", f"{src}_{e}_{tf}"
            if kb not in D or ke not in D: continue          # 该数据源整体缺失时跳过
            db_ = D[kb][["t","c"]].rename(columns={"c":"b"})
            de = D[ke][["t","c"]].rename(columns={"c":"e"})
            rr = pd.merge_asof(db_.sort_values("t"), de.sort_values("t"), on="t")
            ratios[(src, tf)] = pd.DataFrame({"t": rr["t"], "r": rr["e"]/rr["b"]})

    HZN = {"波段": lambda p: max(1,p), "日内": lambda p: max(1,p//6),
           "超跌超涨防护": lambda p: max(1,p//12), "消息面防护": lambda p: max(1,p//24)}

    env_cache = {}
    def get_env(src, sym, tf):
        key = (src, sym, tf)
        if key not in env_cache:
            bsfx, osfx = src_keys(tf)
            if src == "bn":
                df = D[f"bn_{sym}_{bsfx}"]
                if "30m" in tf: df = resample(df, "30min")
                if "8h" in tf: df = resample(df, "8h")
                env_cache[key] = build_env(df, fund.get(sym), oi.get(sym), ratios.get(("bn", bsfx)))
            else:
                o_sym = "BTC-USDT-SWAP" if sym == "BTCUSDT" else "ETH-USDT-SWAP"
                df = D.get(f"okx_{o_sym}_{osfx}")
                if df is None or len(df) < 200: env_cache[key] = None; return None
                if "30m" in tf: df = resample(df, "30min")
                if "8h" in tf: df = resample(df, "8h")
                env_cache[key] = build_env(df, None, None, ratios.get(("okx", osfx)))
        return env_cache[key]

    def eval_one(src_code, tf, pd_):
        """返回 {src: {sym: (fac, env)}}"""
        out = {}
        for src in ["bn", "okx"]:
            for sym in ["BTCUSDT", "ETHUSDT"]:
                env = get_env(src, sym, tf)
                if env is None: continue
                try:
                    fac = eval_factor(src_code, env)
                except Exception:
                    continue
                if fac is None or np.isnan(fac).all(): continue
                out.setdefault(src, {})[sym] = (fac, env)
        return out

    def analyze(fid, cat, name, formula, tf, pd_, hz):
        try:
            src_code = compile_formula(formula, pd_)
        except Exception:
            return None
        if "TODZ(" in src_code: return None
        got = eval_one(src_code, tf, pd_)
        if "bn" not in got or len(got["bn"]) < 2: return None
        # —— 样本内外切分：前60%定方向，后40%出绩效（防止方向过拟合） ——
        per_sym = {}
        for sym in ["BTCUSDT", "ETHUSDT"]:
            fac, env = got["bn"][sym]
            n = len(fac); c = env["c"]
            fwd = np.concatenate([c[hz:]/c[:-hz]-1, [np.nan]*hz])
            cut = int(n*0.6)
            icE, _ = spearman(fac[:cut], fwd[:cut])                 # 前60%：定方向
            icF, _ = spearman(fac, fwd)                             # 全期（参考）
            rw = min(n//5, max(14*pd_, 200))
            icR, _ = spearman(fac[n-rw:], fwd[n-rw:])               # 近期（参考）
            per_sym[sym] = (fac, env, cut, icE, icF, icR)
        ics = [x[3] for x in per_sym.values()]
        if any(np.isnan(x) for x in ics): return None
        icF = float(np.mean([x[4] for x in per_sym.values()]))
        icR = float(np.mean([x[5] for x in per_sym.values()]))
        # —— 方向确定：方向类因子用"前60%样本模拟盈亏方向"（P&L口径，与实盘一致）——
        if cat in ("波段", "日内", "超短线"):
            dirs = []
            for sym, (fac, env, cut, *_x) in per_sym.items():
                sp = trade_sim(fac[:cut], env["c"][:cut], pd_, +1)[0]
                sm = trade_sim(fac[:cut], env["c"][:cut], pd_, -1)[0]
                if np.isnan(sp) and np.isnan(sm): return None
                sp = sp if not np.isnan(sp) else -9e9
                sm = sm if not np.isnan(sm) else -9e9
                dirs.append(1 if sp >= sm else -1)
            dir_ = int(np.sign(sum(dirs))) or 1
            agree = 1.0 if dirs[0] == dirs[1] else 0.5
        else:
            dir_ = int(np.sign(ics[0]+ics[1])) or 1     # 防御类：IC 方向
            agree = 1.0 if np.sign(ics[0]) == np.sign(ics[1]) else 0.5
        # —— OKX 交叉验证（近期IC同号） ——
        okx_note, okx_ok = "—", None
        if "okx" in got and len(got["okx"]) == 2:
            oics = []
            for sym in ["BTCUSDT", "ETHUSDT"]:
                fac, env = got["okx"][sym]
                n = len(fac); c = env["c"]
                fwd = np.concatenate([c[hz:]/c[:-hz]-1, [np.nan]*hz])
                rw = min(n//2, max(7*pd_, 150))
                ic, _ = spearman(fac[n-rw:], fwd[n-rw:])
                oics.append(ic)
            if not any(np.isnan(x) for x in oics):
                okx_ok = all(np.sign(x) == dir_ for x in oics)
                okx_note = f"{'✓' if okx_ok else '✗'}{oics[0]:+.3f}/{oics[1]:+.3f}"
        # —— 分类回测指标（后40%样本外，币安双币均值） ——
        sharpe = win = hit = lift = pnl = np.nan
        if cat in ("波段", "日内", "超短线"):
            ss = []
            for sym, (fac, env, cut, *_x) in per_sym.items():
                s1 = trade_sim(fac[cut:], env["c"][cut:], pd_, dir_)
                if not np.isnan(s1[0]): ss.append(s1)
            if ss:
                sharpe = float(np.mean([x[0] for x in ss]))
                win = float(np.mean([x[1] for x in ss if not np.isnan(x[1])] or [np.nan]))
                pnl = float(np.mean([x[2] for x in ss if not np.isnan(x[2])] or [np.nan]))
        elif cat == "超跌超涨防护":
            hh = []
            for sym, (fac, env, cut, *_x) in per_sym.items():
                h1_, n1 = os_hit_rate(fac[cut:], env["c"][cut:], pd_, dir_)
                if not np.isnan(h1_): hh.append(h1_)
            if hh: hit = float(np.mean(hh))
        elif cat == "消息面防护":
            ll = []
            for sym, (fac, env, cut, *_x) in per_sym.items():
                l1, n1, b1 = ns_lift(fac[cut:], env["c"][cut:], pd_)
                if not np.isnan(l1): ll.append(l1)
            if ll: lift = float(np.mean(ll))
        return {"id": fid, "cat": cat, "name": name, "formula": formula, "tf": tf,
                "per_day": pd_, "dir": dir_, "icF": round(icF,4), "icR": round(icR,4),
                "agree": agree, "okx": okx_note, "okx_ok": okx_ok,
                "sharpe": None if np.isnan(sharpe) else round(sharpe,2),
                "win": None if (win is None or np.isnan(win)) else round(win,3),
                "pnl": None if np.isnan(pnl) else round(pnl,4),
                "hit": None if np.isnan(hit) else round(hit,3),
                "lift": None if np.isnan(lift) else round(lift,2),
                "src": src_code}

    def analyze_robust(fid, cat, name, formula, tf, pd_, hz, scope="native"):
        """三段扩张窗口验证；最终25%只在全部入选决定后生成只读报告。"""
        def reject(reason, **details):
            # 仅记录首个拒绝原因；返回None与旧流程完全一致。
            if diagnostics_output:
                diagnostics.append({
                    "id": fid, "cat": cat, "name": name, "tf": tf, "scope": scope,
                    "reason": reason, "details": json.dumps(details, ensure_ascii=False,
                        default=lambda x: x.item() if isinstance(x, np.generic) else str(x)),
                })
            return None

        try:
            src_code = compile_formula(formula, pd_)
        except Exception as exc:
            return reject("compile_error", error=type(exc).__name__)
        if "TODZ(" in src_code: return reject("unsupported_todz")
        got = eval_one(src_code, tf, pd_)
        if "bn" not in got or len(got["bn"]) < 2:
            return reject("data_or_formula_unavailable", sources=list(got))
        syms = ["BTCUSDT", "ETHUSDT"]
        layouts = {}
        for sym in syms:
            fac, env = got["bn"][sym]
            layout = walk_forward_slices(len(fac), hz)
            if layout is None:
                return reject("insufficient_walk_forward_samples", sym=sym, samples=len(fac), horizon=hz)
            layouts[sym] = layout

        records, okx_ics = [], []
        dir_ = None
        # 此区块严禁读取 layout["test_start"] 之后的数据。
        for fold_i in range(3):
            fold_votes = []
            for sym in syms:
                fac, env = got["bn"][sym]
                fold = layouts[sym]["folds"][fold_i]
                tr0, tr1 = fold["train_start"], fold["train_end"]
                va0, va1 = fold["val_start"], fold["val_end"]
                c = env["c"]
                fwd = np.concatenate([c[hz:]/c[:-hz]-1, [np.nan]*hz])
                if cat in DIRECTION_CATS:
                    sp = trade_sim_robust(fac[tr0:tr1], c[tr0:tr1], pd_, +1)[0]
                    sm = trade_sim_robust(fac[tr0:tr1], c[tr0:tr1], pd_, -1)[0]
                    if not np.isfinite(sp) or not np.isfinite(sm):
                        return reject("train_simulation_invalid", fold=fold_i, sym=sym,
                                      long_sharpe=sp, short_sharpe=sm)
                    d = 1 if sp >= sm else -1
                    sim = trade_sim_robust(fac[va0:va1], c[va0:va1], pd_, d)
                    ic, _ = spearman(fac[va0:va1], fwd[va0:va1], min_n=30)
                    if (not np.isfinite(ic) or ic*d <= 0 or not np.isfinite(sim[0])
                            or not np.isfinite(sim[2]) or sim[0] <= 0 or sim[2] <= 0):
                        return reject("validation_ic_or_net_return_failed", fold=fold_i, sym=sym,
                                      direction=d, ic=ic, sharpe=sim[0], pnl=sim[2],
                                      completed_records=records)
                    rec = {"fold": fold_i, "sym": sym, "ic": ic, "sharpe": sim[0],
                           "win": sim[1], "pnl": sim[2]}
                else:
                    train_ic, _ = spearman(fac[tr0:tr1], fwd[tr0:tr1], min_n=30)
                    if not np.isfinite(train_ic) or train_ic == 0:
                        return reject("train_ic_invalid", fold=fold_i, sym=sym, train_ic=train_ic)
                    d = 1 if train_ic > 0 else -1
                    ic, _ = spearman(fac[va0:va1], fwd[va0:va1], min_n=30)
                    if not np.isfinite(ic) or ic*d <= 0:
                        return reject("validation_ic_wrong_direction", fold=fold_i, sym=sym,
                                      direction=d, ic=ic, completed_records=records)
                    rec = {"fold": fold_i, "sym": sym, "ic": ic}
                    if cat == "超跌超涨防护":
                        hit, hit_n = os_hit_rate(fac[va0:va1], c[va0:va1], pd_, d)
                        if not np.isfinite(hit) or hit < 0.50:
                            return reject("oversold_hit_below_050_or_insufficient", fold=fold_i,
                                          sym=sym, hit=hit, samples=hit_n, completed_records=records)
                        rec["hit"] = hit
                    elif cat == "消息面防护":
                        lift, lift_n, base = ns_lift(fac[va0:va1], c[va0:va1], pd_)
                        if not np.isfinite(lift) or lift < 1.0:
                            return reject("news_lift_below_1_or_insufficient", fold=fold_i,
                                          sym=sym, lift=lift, samples=lift_n, baseline=base,
                                          completed_records=records)
                        rec["lift"] = lift
                fold_votes.append(d)
                records.append(rec)

            # 同一fold双币、三个fold之间的方向都必须一致，不用少数服从多数。
            if len(set(fold_votes)) != 1:
                return reject("same_fold_symbol_direction_conflict", fold=fold_i,
                              votes=fold_votes, completed_records=records)
            fold_dir = fold_votes[0]
            if dir_ is None: dir_ = fold_dir
            if fold_dir != dir_:
                return reject("cross_fold_direction_conflict", fold=fold_i,
                              expected=dir_, actual=fold_dir, completed_records=records)

            # OKX只能审核相同日历验证段，不能拿最近数据或最终测试期替代。
            if "okx" in got and len(got["okx"]) == 2:
                for sym in syms:
                    if sym not in got["okx"]: continue
                    bfac, benv = got["bn"][sym]
                    fold = layouts[sym]["folds"][fold_i]
                    start_t = benv["t"][fold["val_start"]]
                    end_i = fold["val_end"]
                    end_t = benv["t"][end_i] if end_i < len(benv["t"]) else np.inf
                    ofac, oenv = got["okx"][sym]
                    mask = (oenv["t"] >= start_t) & (oenv["t"] < end_t)
                    idx = np.flatnonzero(mask)
                    if len(idx) < 30: continue
                    oc = oenv["c"][idx]
                    ofwd = np.concatenate([oc[hz:]/oc[:-hz]-1, [np.nan]*hz])
                    oic, _ = spearman(ofac[idx], ofwd, min_n=30)
                    if np.isfinite(oic): okx_ics.append((oic, fold_dir))

        if dir_ not in (-1, 1) or len(records) != 6:
            return reject("incomplete_six_validation_records", direction=dir_, records=records)
        okx_ok = None if not okx_ics else all(np.sign(ic) == dir_ for ic, _ in okx_ics)
        if okx_ok is False:
            return reject("okx_direction_conflict", direction=dir_, okx_ics=okx_ics,
                          completed_records=records)  # 明确跨平台反向，不降权保留
        okx_note = "—" if not okx_ics else f"✓{len(okx_ics)}段/{np.mean([x[0] for x in okx_ics]):+.3f}"

        def avg(key):
            vals = [r[key] for r in records if key in r and np.isfinite(r[key])]
            return float(np.mean(vals)) if vals else np.nan

        icV = avg("ic")
        if not np.isfinite(icV) or icV*dir_ <= 0:
            return reject("mean_validation_ic_wrong_direction", direction=dir_, ic=icV,
                          completed_records=records)
        sharpeV, winV, pnlV = avg("sharpe"), avg("win"), avg("pnl")
        hitV, liftV = avg("hit"), avg("lift")

        # 以下仅生成报告。test* 字段不得进入tier、权重、排序或族代表选择。
        test = {"testIC": [], "testSharpe": [], "testPnl": [], "testWin": [],
                "testHit": [], "testLift": []}
        for sym in syms:
            fac, env = got["bn"][sym]
            start = layouts[sym]["test_start"]
            c = env["c"][start:]
            ff = fac[start:]
            fwd = np.concatenate([c[hz:]/c[:-hz]-1, [np.nan]*hz])
            ic, _ = spearman(ff, fwd, min_n=30)
            if np.isfinite(ic): test["testIC"].append(ic)
            if cat in DIRECTION_CATS:
                sim = trade_sim_robust(ff, c, pd_, dir_)
                for key, value in (("testSharpe", sim[0]), ("testWin", sim[1]), ("testPnl", sim[2])):
                    if np.isfinite(value): test[key].append(value)
            elif cat == "超跌超涨防护":
                value, _ = os_hit_rate(ff, c, pd_, dir_)
                if np.isfinite(value): test["testHit"].append(value)
            elif cat == "消息面防护":
                value, _, _ = ns_lift(ff, c, pd_)
                if np.isfinite(value): test["testLift"].append(value)

        def test_avg(key):
            return float(np.mean(test[key])) if test[key] else np.nan

        def clean(value, digits=4):
            return None if not np.isfinite(value) else round(float(value), digits)

        return {"id": fid, "cat": cat, "name": name, "formula": formula, "tf": tf,
                "per_day": pd_, "dir": dir_, "icF": None, "icR": clean(icV),
                "icV": clean(icV), "agree": 1.0, "okx": okx_note, "okx_ok": okx_ok,
                "sharpe": clean(sharpeV, 2), "win": clean(winV, 3), "pnl": clean(pnlV),
                "hit": clean(hitV, 3), "lift": clean(liftV, 2),
                "sharpeV": clean(sharpeV, 4), "winV": clean(winV, 4), "pnlV": clean(pnlV, 6),
                "hitV": clean(hitV, 4), "liftV": clean(liftV, 4),
                "testIC": clean(test_avg("testIC")), "testSharpe": clean(test_avg("testSharpe"), 4),
                "testPnl": clean(test_avg("testPnl"), 6), "testWin": clean(test_avg("testWin"), 4),
                "testHit": clean(test_avg("testHit"), 4), "testLift": clean(test_avg("testLift"), 4),
                "validation_folds": 3, "embargo_bars": hz, "test_report_only": True,
                "src": src_code}

    def robust_tier(r):
        cons = (r["icV"] or 0) * r["dir"]
        if cons < 0.002: return None
        if r["cat"] in DIRECTION_CATS:
            if not r["sharpeV"] or r["sharpeV"] <= 0 or not r["pnlV"] or r["pnlV"] <= 0:
                return None
            return "high" if r["sharpeV"] > 0.3 and (r["winV"] is None or r["winV"] >= 0.5) else "mid"
        if r["cat"] == "超跌超涨防护":
            if r["hitV"] is None or r["hitV"] < 0.52: return None
            return "high" if r["hitV"] >= 0.55 else "mid"
        if r["cat"] == "消息面防护":
            if r["liftV"] is None or r["liftV"] < 1.0: return None
            return "high" if r["liftV"] >= 1.15 else "mid"
        return None

    def tier_of(r):
        """分类有效性判定：方向类以样本外模拟夏普为主，防御类以命中率/提升倍数为主"""
        if r["cat"] in ("波段","日内","超短线"):
            s = r["sharpe"]
            # 2026-08-29 近期方向一致性闸：近窗IC与认定方向明显背离(≤-0.002)直接淘汰；
            # 无同向证据(<0.002)最高只给低信度（教训：8-28 日内池91%、超短线池84%因子上岗后近期反向生效，实盘连续止损）
            consV = (r["icR"] or 0) * r["dir"]
            if consV <= -0.002: return None
            cap = "low" if consV < 0.002 else None
            if s is None: return "low" if abs(r["icR"]) >= 0.004 else None
            if s > 0.3 and (r["win"] is None or r["win"] >= 0.5) and r["agree"] >= 1.0:
                return cap or "high"
            if s > 0: return cap or "mid"
            if s > -2: return "low"
            return None
        cons = r["icR"] * r["dir"] > 0          # 近期仍同向
        if r["cat"] == "超跌超涨防护":
            if cons and r["hit"] is not None and r["hit"] >= 0.52 and abs(r["icR"]) >= 0.004:
                return "high"
            if cons and abs(r["icR"]) >= 0.002: return "mid"
            if abs(r["icR"]) >= 0.002: return "low"
        else:  # 消息面：事件型因子以提升倍数为主，方向IC仅参考
            if r["lift"] is not None and r["lift"] >= 1.15: return "high"
            if r["lift"] is not None and r["lift"] >= 1.0: return "mid"
            if abs(r["icR"]) >= 0.002 or (r["lift"] is not None and r["lift"] >= 0.9): return "low"
        return None

    def evaluate_candidate(fid, cat, name, formula, tf, pd_, hz, scope="native"):
        r = (analyze_robust(fid, cat, name, formula, tf, pd_, hz, scope) if ROBUST
             else analyze(fid, cat, name, formula, tf, pd_, hz))
        if not r: return None

        def post_reject(reason):
            if ROBUST and diagnostics_output:
                details = {k: r.get(k) for k in ("dir", "icV", "sharpeV", "pnlV", "hitV", "liftV", "okx")}
                diagnostics.append({"id": fid, "cat": cat, "name": name, "tf": tf,
                                    "scope": scope, "reason": reason,
                                    "details": json.dumps(details, ensure_ascii=False)})
            return None

        conf = robust_tier(r) if ROBUST else tier_of(r)
        if not conf:
            cons = (r.get("icV") or 0) * (r.get("dir") or 0)
            return post_reject("validation_ic_below_0002" if ROBUST and cons < 0.002
                               else "tier_threshold_failed")
        r["conf"] = conf
        if ROBUST:
            # 权重只来自验证IC与方向一致性；OKX不一致已在analyze中拒绝。
            w = max(r["icV"] * r["dir"], 0) * r["agree"]
        else:
            w = abs(r["icR"]) * r["agree"]
            if r["okx_ok"] is False: w *= 0.5
            elif r["okx_ok"] is None: w *= 0.75
            if cat in DIRECTION_CATS and r["sharpe"] is not None and r["sharpe"] <= 0:
                w *= 0.2                  # 旧生产逻辑原样保留
        r["w"] = round(w, 5)
        if not np.isfinite(r["w"]) or r["w"] <= 0: return post_reject("invalid_or_nonpositive_weight")
        return r

    results = []
    t0 = time.time()
    for i, (fid, cat, name, formula, tf, pd_) in enumerate(rows):
        if i % 200 == 0:
            print(f"  {i}/{len(rows)} 用时{time.time()-t0:.0f}s", flush=True)
        hz = HZN.get(cat, lambda p: max(1, p//6))(pd_)
        r = evaluate_candidate(fid, cat, name, formula, tf, pd_, hz)
        if r: results.append(r)
    print(f"\n通过有效性门槛: {len(results)} "
          f"(high={sum(1 for r in results if r['conf']=='high')}, "
          f"mid={sum(1 for r in results if r['conf']=='mid')}, "
          f"low={sum(1 for r in results if r['conf']=='low')})", flush=True)

    # ===== 超短线动态池：15m/5m 短周期因子 + 长周期可算因子的 15m 变体（2026-09-21 扩容） =====
    # 背景：原生超短线因子 1000 个全部因缺 tick/订单簿/逐笔数据源不可算（factors.db computable=0），
    # 候选只能靠日内/超跌里 per_day>=96 的 536 个，30分钟持仓+万4费用+一致性闸下只剩 ~20-50 个上岗，
    # 池子常年不满。现将 K 线可算的长周期因子（per_day<=48，即 30m/1h/4h/8h/1d）生成 15m 变体
    # 纳入同一套选拔闸（夏普/胜率/近期方向一致性/OKX双源验证全都不变），基数扩至 ~2000+。
    # 依赖资金费率/持仓量/时段的因子不做变体（语义与周期绑定，硬搬会失真）。
    SC_EXCL = ("fund", "funding", "oi_", "open_interest", "TODZ", "时段")
    sc_cands, seen_sc = [], set()
    for fid, cat, name, formula, tf, pd_ in rows:
        if pd_ >= 96 and (fid, tf) not in seen_sc:
            seen_sc.add((fid, tf))
            sc_cands.append((fid, name, formula, tf, pd_))
    n_native = len(sc_cands)
    for fid, cat, name, formula, tf, pd_ in rows:
        if pd_ > 48: continue                                # 只给 ≤30m 以上周期的因子做 15m 变体
        if any(k in formula for k in SC_EXCL): continue      # 周期绑定型数据跳过
        vid = f"{fid}_SC15"
        if vid in seen_sc: continue
        seen_sc.add(vid)
        sc_cands.append((vid, f"{name}·15m变体", formula, "15m", 96))
    print(f"超短线候选: 原生短周期 {n_native} + 15m变体 {len(sc_cands)-n_native} = {len(sc_cands)}", flush=True)
    sc_results = []
    for fid, name, formula, tf, pd_ in sc_cands:
        hz = max(1, pd_//48)
        r = evaluate_candidate(fid, "超短线", name, formula, tf, pd_, hz, scope="sc15")
        if r: sc_results.append(r)
    print(f"超短线动态池: {len(sc_results)}", flush=True)
    results.extend(sc_results)

    # 原生超短因子会在通用循环和超短专项循环各评估一次。
    # 同一类别同一ID只保留后者（匹配超短持仓周期的专项结果），避免重复加权；
    # 不同类别复用同一ID不受影响。
    before_dedup = len(results)
    results = dedupe_same_category(results)
    if before_dedup != len(results):
        print(f"同类别因子ID去重: {before_dedup} → {len(results)}", flush=True)

    pd.DataFrame([{k: v for k, v in r.items() if k != "src"} for r in results]).to_csv(
        FACTOR_IC_OUTPUT, index=False, encoding="utf-8-sig")
    if diagnostics_output:
        os.makedirs(os.path.dirname(diagnostics_output), exist_ok=True)
        pd.DataFrame(diagnostics, columns=["id", "cat", "name", "tf", "scope", "reason", "details"]).to_csv(
            diagnostics_output, index=False, encoding="utf-8-sig")
        print(f"拒绝诊断已保存: {diagnostics_output}（{len(diagnostics)}条）", flush=True)

    # ===== 去同质化选拔（2026-08-31 新增） =====
    # 背景：波段池曾 90/100 全是"ROC动量_Xbar_平滑Y"参数变体——本质是同一信号复制90份，
    # 暴跌后集体指向空导致 8-29 两单追在全天最低点。规则：同一因子族（名称去掉数字参数后缀）
    # 每类最多上岗 30 个（30%），强制不同信号逻辑混编；先按权重贪心选，不足100再用被跳过的补足。
    import re as _re
    def fam_of(name):
        toks = str(name).split("_")
        keep = []
        for t in toks:
            if _re.search(r"\d", t):
                break
            keep.append(t)
        return "_".join(keep) or str(name)

    FAM_CAP = 30
    selected = {}
    for cat in ["波段", "日内", "超跌超涨防护", "消息面防护", "超短线"]:
        pool = [r for r in results if r["cat"] == cat]
        if ROBUST:
            picked = select_family_representatives(results, cat, max_count=100)
        else:
            pool.sort(key=lambda r: -r["w"])
            picked, skipped = [], []
            famcnt = {}
            for r in pool:
                f = fam_of(r["name"])
                if famcnt.get(f, 0) < FAM_CAP:
                    picked.append(r); famcnt[f] = famcnt.get(f, 0) + 1
                else:
                    skipped.append(r)
                if len(picked) >= 100:
                    break
            if len(picked) < 100:                   # 旧生产逻辑原样保留，研究模式绝不执行此回补
                need = 100 - len(picked)
                picked.extend(skipped[:need])
        famcnt = {}
        for r in picked:
            f = fam_of(r["name"]); famcnt[f] = famcnt.get(f, 0) + 1
        if len(picked) < 100:
            print(f"  ⚠️ {cat}: 有效因子仅 {len(picked)} 个，不足100，{'保持空缺不回补' if ROBUST else '旧流程处理'}", flush=True)
        selected[cat] = picked
        if pool:
            s_ = [r["sharpe"] for r in picked if r["sharpe"] is not None]
            extra = f"样本外夏普均值 {np.mean(s_):.2f}" if s_ else ""
            top_fam = sorted(famcnt.items(), key=lambda x: -x[1])[:3]
            fam_txt = "｜族分布 " + "/".join(f"{f}×{c}" for f, c in top_fam)
            print(f"  {cat}: 池{len(pool)} → 今日上岗{len(picked)}（{len(famcnt)}个因子族{fam_txt}）{extra}（榜首 {picked[0]['id']} {picked[0]['name']} sharpe={picked[0]['sharpe']}）", flush=True)
    library = [{"id": r[0], "cat": r[1], "name": r[2], "formula": r[3], "tf": r[4],
                "runnable": 1 if r[5] else 0}
               for r in db.execute("""SELECT f.id, f.cat, f.name, f.formula, f.tf,
                                      CASE WHEN r.id IS NULL THEN 0 ELSE 1 END
                                      FROM factors f LEFT JOIN runnable r ON f.id=r.id""")]
    method = ("三段扩张训练/验证+双币方向一致+逐fold扣费正收益/正夏普/同向IC+OKX同日历段审核+每族1代表；"
              "最终25%仅只读报告，禁止调参") if ROBUST else "波段/日内/超短线=模拟交易夏普+IC+近期方向一致性闸；超跌超涨=极值反转命中率；消息面=事件研究提升倍数；币安+OKX双源验证"
    out = {"generated_at": time.strftime("%Y-%m-%d %H:%M"), "selected": selected,
           "counts": {k: len(v) for k, v in selected.items()}, "method": method,
           "library_total": len(library), "library": library}
    if ROBUST:
        out["research_only"] = True
        out["production_replacement_allowed"] = False
        out["validation_protocol"] = {
            "fold_boundaries": [[0.35, 0.50], [0.50, 0.65], [0.65, 0.75]],
            "holdout_start": 0.75, "embargo": "每段训练/验证终点前均留hz根",
            "ic_min_samples": 30, "family_cap": 1, "refill_to_100": False,
            "holdout_usage": "test report only, do not tune",
        }
        holdout = {}
        for cat, items in selected.items():
            pnls = [r["testPnl"] for r in items if r.get("testPnl") is not None]
            sharpes = [r["testSharpe"] for r in items if r.get("testSharpe") is not None]
            holdout[cat] = {"factors": len(items), "test_pnl_mean": float(np.mean(pnls)) if pnls else None,
                            "test_positive_ratio": float(np.mean(np.asarray(pnls) > 0)) if pnls else None,
                            "test_sharpe_mean": float(np.mean(sharpes)) if sharpes else None,
                            "report_only": True}
        out["holdout_report"] = holdout
    with open(FACTOR_OUTPUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print(f"已输出 {FACTOR_OUTPUT}", flush=True)

    # ===== 三模式闸门状态摘要（与网页版同规则的近似实现，写入 daily_summary.txt 供邮件展示） =====
    def rolling_z_arr(a, w=200):
        s = pd.Series(np.asarray(a, dtype="float64"))
        return ((s - s.rolling(w).mean()) / (s.rolling(w).std() + 1e-12)).values

    def composite(cat, grid_tf):
        """今日上岗池的合成信号序列（币安双币，滚动z(200)+dir×w 加权，对齐到 grid_tf 网格）"""
        res = {}
        for sym in ["BTCUSDT", "ETHUSDT"]:
            genv = get_env("bn", sym, grid_tf)
            if genv is None: continue
            acc = np.zeros(len(genv["t"])); wacc = np.zeros(len(genv["t"]))
            for f in selected.get(cat, []):
                env = get_env("bn", sym, f["tf"])
                if env is None or len(env["c"]) < 60: continue
                try:
                    fac = eval_factor(compile_formula(f["formula"], f["per_day"]), env)
                except Exception:
                    continue
                if fac is None or len(fac) != len(env["t"]): continue
                al = asof_series(genv["t"], pd.Series(env["t"]), pd.Series(rolling_z_arr(fac, 200)))
                ok = np.isfinite(al)
                acc[ok] += f["dir"] * al[ok] * f["w"]; wacc[ok] += f["w"]
            res[sym] = (genv["t"], genv["c"], np.clip(np.where(wacc > 0, acc / wacc, np.nan), -3, 3))
        return res

    def gate_sim(comp, th, hold_ms):
        """7日简化模拟：|S|≥th 开仓，反向≥th 或超时平仓，万4费 → (blocked, pnl, trades)"""
        out = {}
        for sym, (t, c, S) in comp.items():
            n = len(t)
            if n < 100: out[sym] = None; continue
            spacing = (t[1] - t[0]) or 900000
            b7 = min(n - 2, int(round(7 * 86400000 / spacing)))
            bh = max(1, int(round(hold_ms / spacing)))
            pos = 0; entry = 0.0; held = 0; pnl = 0.0; trades = 0
            for i in range(n - b7, n - 1):
                Si = S[i]
                if not np.isfinite(Si): continue
                if pos == 0:
                    if abs(Si) >= th: pos = np.sign(Si); entry = c[i]; held = 0; pnl -= 0.0004; trades += 1
                else:
                    held += 1
                    if (np.sign(Si) == -pos and abs(Si) >= th) or held >= bh:
                        pnl += pos * (c[i] / entry - 1) - 0.0004; pos = 0
            if pos != 0: pnl += pos * (c[-1] / entry - 1) - 0.0004
            out[sym] = (bool(pnl < 0 and trades >= 5), float(pnl), trades)
        return out

    def kelly_sw(comp):
        """波段：近30日合成序列日频模拟 → 半凯利上限 + 当前方向"""
        out = {}
        for sym, (t, c, S) in comp.items():
            n = len(c)
            if n < 40: out[sym] = None; continue
            rs = []; prev = 0.0
            for i in range(max(2, n - 32), n):
                Si = S[i - 1]
                if not np.isfinite(Si): prev = 0.0; continue
                b = float(np.clip(Si, -1, 1))
                rs.append(b * (c[i] / c[i - 1] - 1) - 0.0004 * abs(b - prev)); prev = b
            if len(rs) < 15: out[sym] = None; continue
            wins = [x for x in rs if x > 0]; losses = [x for x in rs if x < 0]
            p = len(wins) / len(rs)
            br = (np.mean(wins) / abs(np.mean(losses))) if wins and losses else 1.0
            half = min(max(p - (1 - p) / (br or 1e-9), 0), 1) / 2
            cur = S[-1]
            out[sym] = (float(min(half, 0.5) * 100), "多" if cur > 0.25 else ("空" if cur < -0.25 else "中性"))
        return out

    try:
        g_id = gate_sim(composite("日内", "15m"), 0.9, 24 * 3600000)
        g_sc = gate_sim(composite("超短线", "5m"), 1.2, 3600000)
        k_sw = kelly_sw(composite("波段", "1d"))
        def gs(g):
            if g is None: return "数据不足"
            return ("⛔拦截" if g[0] else "✅放行") + f"（7日{g[1]*100:+.2f}%/{g[2]}单）"
        lines = ["", "【三模式闸门状态（动态池近7日模拟，近似值）】"]
        for sym, cn in [("BTCUSDT", "BTC"), ("ETHUSDT", "ETH")]:
            sw = k_sw.get(sym)
            lines.append(f"{cn}：⚡日内 {gs(g_id.get(sym))} ｜ 🔥超短线 {gs(g_sc.get(sym))} ｜ 🌊波段 凯利上限{sw[0]:.1f}%·信号{sw[1]}" if sw else f"{cn}：⚡日内 {gs(g_id.get(sym))} ｜ 🔥超短线 {gs(g_sc.get(sym))} ｜ 🌊波段 数据不足")
        lines.append("⛔=该池近7日模拟亏损，网页端已自动暂停该模式开新仓；回暖自动放行。")
        lines.append("【今日上岗】" + " ".join(f"{k}{len(v)}" for k, v in selected.items()))
        summary = "\n".join(lines)
        if ROBUST:
            lines.append("研究隔离结果：最终25%只读报告不参与筛选，未替换生产因子池。")
            summary = "\n".join(lines)
        with open(FACTOR_SUMMARY_OUTPUT, "w", encoding="utf-8") as f:
            f.write(summary)
        print(summary, flush=True)
    except Exception as e:
        print("闸门状态摘要生成失败（不影响选拔结果）:", e, flush=True)

if __name__ == "__main__":
    main()
