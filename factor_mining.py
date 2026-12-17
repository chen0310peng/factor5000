# -*- coding: utf-8 -*-
"""每日小规模表达式因子挖掘 + 生命周期管理 + 三十五天僵尸退出。

研究候选与生产上岗分离：挖到≠合格，合格≠自动替换生产池。退出采用软删除，
从 runnable 剔除并保留 factors/lifecycle 历史，防止同一废公式反复入库。
"""
import argparse
import csv
import datetime as dt
import hashlib
import itertools
import json
import os
import random
import re
import sqlite3
from collections import Counter
from pathlib import Path

from dsl import compile_formula
from insert_wq101 import js_check

# 每日覆盖全部20个未暂停机制；每机制最多1个，不靠同族参数堆积配额。
DAILY_QUOTA = {"超短线": 5, "日内": 5, "波段": 5, "超跌超涨防护": 2, "消息面防护": 3}
# 每35天检查一次，且候选须连续至少35个有效评估日不合格才软删除。
PRUNE_DAYS = 35
TFS = {
    "波段": [("4h", 6), ("1h", 24), ("1d", 1)],
    "日内": [("1h", 24), ("15m", 96)],
    "超短线": [("15m", 96), ("5m", 288)],
    "超跌超涨防护": [("1h", 24), ("4h", 6)],
    "消息面防护": [("15m", 96), ("5m", 288), ("1h", 24)],
}

# 每条是一个可解释的经济假设，而非对旧因子简单改名。参数由确定性语法搜索采样。
HYPOTHESES = [
    dict(cat="波段", family="趋势效率", name="趋势效率_{n}_{s}",
         grid=dict(n=[12, 18, 24, 36, 48, 72, 96], s=[2, 3, 5, 8]),
         formula="E=(close-shift(close,{n}))/(SUM(ABS(close-shift(close,1)),{n})+0.000001*close); OUT=SMA(E,{s})"),
    dict(cat="波段", family="波动调整斜率", name="波动调整斜率_{n}_{a}",
         grid=dict(n=[12, 18, 24, 36, 48, 72], a=[10, 14, 20, 28]),
         formula="OUT=linreg_slope(close,{n})/(ATR(h,l,c,{a})+0.000001*close)"),
    dict(cat="波段", family="相对强弱效率", name="相对强弱效率_{n}_{m}",
         grid=dict(n=[6, 12, 18, 24, 36, 48], m=[12, 24, 48, 72]),
         formula="R=ROC(ratio,{n}); OUT=SMA(R,{m})/(STD(ratio,{m})+0.000001)"),
    dict(cat="波段", family="趋势量能确认", name="趋势量能确认_{n}_{v}",
         grid=dict(n=[12, 20, 30, 40, 60], v=[12, 20, 30, 48]),
         formula="T=(close-SMA(close,{n}))/(STD(close,{n})+0.000001*close); Q=volume/(SMA(volume,{v})+0.000001); OUT=T*tanh(Q-1)"),
    dict(cat="波段", family="高低点回复速度", name="高低点回复速度_{n}_{m}",
         grid=dict(n=[18, 24, 36, 48, 72, 96], m=[3, 6, 12, 18]),
         formula="P=(close-LLV(low,{n}))/(HHV(high,{n})-LLV(low,{n})+0.000001*close); OUT=P-shift(P,{m})"),

    dict(cat="日内", family="VWAP量价偏离", name="VWAP量价偏离_{n}_{v}",
         grid=dict(n=[8, 12, 20, 30, 48], v=[12, 20, 36, 48]),
         formula="VW=VWAPN(h,l,c,v,{n}); D=(close-VW)/(ATR(h,l,c,14)+0.000001*close); Q=volume/(SMA(volume,{v})+0.000001); OUT=D*tanh(Q-1)"),
    dict(cat="日内", family="主动量价格背离", name="主动量价格背离_{n}_{m}",
         grid=dict(n=[6, 12, 20, 30, 48], m=[3, 6, 12]),
         formula="B=2*tb/(volume+0.000001)-1; OUT=rolling_corr(B,ret,{n})-shift(rolling_corr(B,ret,{n}),{m})"),
    dict(cat="日内", family="收盘位置平滑", name="收盘位置平滑_{n}_{s}",
         grid=dict(n=[3, 5, 8, 12, 20], s=[3, 5, 8, 12]),
         formula="X=((close-low)-(high-close))/(high-low+0.000001*close); OUT=SMA(X,{n})-SMA(X,{s})"),
    dict(cat="日内", family="开盘区间量能突破", name="开盘区间量能突破_{n}_{v}",
         grid=dict(n=[4, 8, 12, 16], v=[12, 20, 36]),
         formula="O=ORBSIG(c,h,l,tod,ATR(h,l,c,14),{n}); Q=volume/(SMA(volume,{v})+0.000001); OUT=O*tanh(Q-1)"),
    dict(cat="日内", family="价量相关状态变化", name="价量相关状态变化_{n}_{m}",
         grid=dict(n=[8, 12, 20, 30], m=[3, 5, 8, 12]),
         formula="C=rolling_corr(close,volume,{n}); OUT=(C-shift(C,{m}))*PCTL(ABS(ret),{n})"),

    dict(cat="超短线", family="短动量主动量共振", name="短动量主动量共振_{n}_{b}",
         grid=dict(n=[2, 3, 5, 8, 12, 16], b=[3, 5, 8, 12]),
         formula="R=ROC(close,{n}); B=SMA(2*tb/(volume+0.000001)-1,{b}); OUT=R*B"),
    dict(cat="超短线", family="短窗突破主动量", name="短窗突破主动量_{n}_{b}",
         grid=dict(n=[6, 10, 16, 24, 36], b=[3, 5, 8]),
         formula="D=(close-HHV(shift(high,1),{n}))/(ATR(h,l,c,14)+0.000001*close)+(close-LLV(shift(low,1),{n}))/(ATR(h,l,c,14)+0.000001*close); B=SMA(2*tb/(volume+0.000001)-1,{b}); OUT=D*B"),
    dict(cat="超短线", family="实体与主动量压力", name="实体与主动量压力_{n}_{s}",
         grid=dict(n=[3, 5, 8, 12], s=[2, 3, 5, 8]),
         formula="X=(close-open)/(high-low+0.000001*close); B=2*tb/(volume+0.000001)-1; OUT=SMA(X*B,{n})-SMA(X*B,{s})"),
    dict(cat="超短线", family="短RSI变化率", name="短RSI变化率_{n}_{m}_{s}",
         grid=dict(n=[5, 7, 9, 14], m=[2, 3, 5], s=[2, 3, 5]),
         formula="R=RSI(close,{n}); OUT=SMA(R-shift(R,{m}),{s})"),
    dict(cat="超短线", family="短窗量价冲击", name="短窗量价冲击_{n}_{v}",
         grid=dict(n=[3, 5, 8, 12], v=[8, 12, 20, 30]),
         formula="R=ROC(close,{n}); Q=(volume-SMA(volume,{v}))/(STD(volume,{v})+0.000001); OUT=R*tanh(Q)"),

    dict(cat="超跌超涨防护", family="影线极端反转", name="影线极端反转_{n}_{z}",
         grid=dict(n=[8, 12, 20, 30], z=[10, 20, 30, 48]),
         formula="W=(high-MAX(open,close)-MIN(open,close)+low)/(high-low+0.000001*close); OUT=ZSCORE(close,{n})*W"),
    dict(cat="超跌超涨防护", family="极端偏离量衰竭", name="极端偏离量衰竭_{n}_{v}",
         grid=dict(n=[10, 15, 20, 30, 40], v=[8, 12, 20, 36]),
         formula="Z=ZSCORE(close,{n}); Q=volume/(SMA(volume,{v})+0.000001); OUT=Z/(1+ABS(tanh(Q-1)))"),

    dict(cat="消息面防护", family="收益波动异常", name="收益波动异常_{n}_{k}",
         grid=dict(n=[20, 30, 48, 72], k=[2.0, 2.5, 3.0, 4.0]),
         formula="OUT=ABS(ret)>{k}*STD(ret,{n})"),
    dict(cat="消息面防护", family="量幅同步异常", name="量幅同步异常_{n}_{k}",
         grid=dict(n=[20, 30, 48, 72], k=[1.5, 2.0, 2.5, 3.0]),
         formula="OUT=(volume>SMA(volume,{n})+{k}*STD(volume,{n}))*(ABS(ret)>STD(ret,{n}))"),
    dict(cat="消息面防护", family="跳空波动异常", name="跳空波动异常_{n}_{k}",
         grid=dict(n=[14, 20, 30], k=[0.5, 1.0, 1.5, 2.0]),
         formula="OUT=ABS(open-shift(close,1))>{k}*ATR(h,l,c,{n})"),
]

# 2026-12-17 失败审计：以下机制已有多个参数版本，但本轮没有任何滚动进展。
# 只暂停继续生成；已入库候选仍按原冻结协议评估和退出，不做永久拉黑。
PAUSED_FAMILIES = {
    "EV/短动量主动量共振", "EV/短窗突破主动量", "EV/实体与主动量压力",
    "EV/短RSI变化率", "EV/短窗量价冲击", "EV/VWAP量价偏离",
    "EV/主动量价格背离", "EV/收盘位置平滑", "EV/开盘区间量能突破",
    "EV/价量相关状态变化", "EV/趋势效率", "EV/波动调整斜率",
    "EV/趋势量能确认", "EV/收益波动异常", "EV/跳空波动异常",
}

# 替换假设强调不同的价格结构，不沿用被暂停机制仅改参数的做法。
HYPOTHESES.extend([
    dict(cat="超短线", family="结构突破实体确认", name="结构突破实体确认_{n}_{s}",
         grid=dict(n=[6, 10, 16, 24], s=[2, 3, 5]),
         formula="U=(close-HHV(shift(high,1),{n}))/(ATR(h,l,c,14)+0.000001*close); D=(LLV(shift(low,1),{n})-close)/(ATR(h,l,c,14)+0.000001*close); B=(close-open)/(high-low+0.000001*close); OUT=SMA((U-D)*B,{s})"),
    dict(cat="超短线", family="影线吸收反转", name="影线吸收反转_{n}_{v}",
         grid=dict(n=[3, 5, 8, 12], v=[12, 20, 30]),
         formula="W=(MIN(open,close)-low-(high-MAX(open,close)))/(high-low+0.000001*close); OUT=SMA(W,{n})*PCTL(ABS(ret),{v})"),
    dict(cat="超短线", family="微趋势连续性", name="微趋势连续性_{n}_{s}",
         grid=dict(n=[5, 8, 12, 20], s=[2, 3, 5]),
         formula="U=SUM(close>shift(close,1),{n}); D=SUM(close<shift(close,1),{n}); OUT=SMA((U-D)/{n},{s})"),
    dict(cat="超短线", family="主动量变化共振", name="主动量变化共振_{n}_{m}",
         grid=dict(n=[5, 8, 12, 20], m=[3, 5, 8]),
         formula="B=2*tb/(volume+0.000001)-1; M=(close-SMA(close,{n}))/(STD(close,{n})+0.000001*close); OUT=M*(B-SMA(B,{m}))"),
    dict(cat="超短线", family="短窗极端回归", name="短窗极端回归_{n}_{v}",
         grid=dict(n=[8, 12, 20, 30], v=[12, 20, 30]),
         formula="Z=ZSCORE(close,{n}); Q=PCTL(ABS(ret),{v}); OUT=-Z*Q"),

    dict(cat="日内", family="VWAP偏离变化", name="VWAP偏离变化_{n}_{m}",
         grid=dict(n=[8, 12, 20, 30], m=[3, 5, 8]),
         formula="D=close/(VWAPN(h,l,c,v,{n})+0.000001*close)-1; OUT=-(D-SMA(D,{m}))"),
    dict(cat="日内", family="区间突破收盘质量", name="区间突破收盘质量_{n}_{s}",
         grid=dict(n=[8, 12, 20, 30], s=[2, 3, 5]),
         formula="U=HHV(shift(high,1),{n}); D=LLV(shift(low,1),{n}); Q=(close-D)/(U-D+0.000001*close); B=ABS(close-open)/(high-low+0.000001*close); OUT=SMA((Q-0.5)*B,{s})"),
    dict(cat="日内", family="长短动量一致", name="长短动量一致_{n}_{m}",
         grid=dict(n=[6, 12, 24], m=[24, 48, 96]),
         formula="F=ROC(close,{n}); S=ROC(close,{m}); OUT=(F+S)/(STD(ret,{m})+0.000001)"),
    dict(cat="日内", family="实体效率", name="实体效率_{n}_{s}",
         grid=dict(n=[6, 12, 20, 30], s=[2, 3, 5]),
         formula="E=SUM(close-open,{n})/(SUM(ABS(close-open),{n})+0.000001*close); OUT=SMA(E,{s})"),
    dict(cat="日内", family="价量趋势背离", name="价量趋势背离_{n}_{m}",
         grid=dict(n=[8, 12, 20, 30], m=[6, 12, 24]),
         formula="C=rolling_corr(close,volume,{n}); OUT=ROC(close,{m})*(1-C)"),

    dict(cat="波段", family="均线结构趋势", name="均线结构趋势_{n}_{m}_{a}",
         grid=dict(n=[6, 12, 20], m=[24, 48, 72], a=[3, 5, 8]),
         formula="M=SMA(close,{n})-SMA(close,{m}); OUT=SMA(M,{a})/(ATR(h,l,c,14)+0.000001*close)"),
    dict(cat="波段", family="通道位置趋势", name="通道位置趋势_{n}_{s}",
         grid=dict(n=[18, 24, 36, 48, 72], s=[3, 5, 8]),
         formula="P=(close-LLV(low,{n}))/(HHV(high,{n})-LLV(low,{n})+0.000001*close); OUT=SMA(P,{s})-0.5"),
    dict(cat="波段", family="趋势回撤延续", name="趋势回撤延续_{n}_{m}_{s}",
         grid=dict(n=[6, 12, 20], m=[36, 48, 72], s=[3, 5, 8]),
         formula="T=SMA(close,{n})/(SMA(close,{m})+0.000001*close)-1; R=ROC(close,{s}); OUT=(T-R)/(STD(ret,{m})+0.000001)"),

    dict(cat="消息面防护", family="量价同步冲击", name="量价同步冲击_{n}_{k}_{v}",
         grid=dict(n=[20, 30, 48], k=[1.5, 2.0, 2.5], v=[1.5, 2.0]),
         formula="OUT=(ABS(ret)>{k}*STD(ret,{n}))*(volume>{v}*SMA(volume,{n}))"),
    dict(cat="消息面防护", family="波动压缩扩张", name="波动压缩扩张_{s}_{n}_{k}",
         grid=dict(s=[6, 12, 20], n=[30, 48, 72], k=[1.0, 1.5, 2.0]),
         formula="OUT=(ATR(h,l,c,{s})>{k}*ATR(h,l,c,{n}))*(ABS(ret)>STD(ret,{n}))"),
])


def canonical(cat, tf, formula):
    text = re.sub(r"\s+", "", formula).lower()
    return hashlib.sha256(f"{cat}|{tf}|{text}".encode("utf-8")).hexdigest()


def candidate_pool():
    pool = []
    for h in HYPOTHESES:
        keys = list(h["grid"])
        for values in itertools.product(*(h["grid"][k] for k in keys)):
            params = dict(zip(keys, values))
            for tf, per_day in TFS[h["cat"]]:
                formula = h["formula"].format(**params)
                name = f"进化_{h['name'].format(**params)}_{tf}"
                pool.append({"cat": h["cat"], "family": f"EV/{h['family']}", "name": name,
                             "formula": formula, "params": json.dumps(params, ensure_ascii=False),
                             "tf": tf, "per_day": per_day})
    return pool


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS factor_lifecycle(
        id TEXT PRIMARY KEY, birth_date TEXT, first_evaluated_at TEXT, last_evaluated_at TEXT,
        evaluation_days INTEGER DEFAULT 0, consecutive_failures INTEGER DEFAULT 0,
        last_status TEXT, status TEXT, retired_at TEXT, retire_reason TEXT)""")
    db.execute("CREATE TABLE IF NOT EXISTS factor_evolution_meta(key TEXT PRIMARY KEY, value TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_factor_lifecycle_status ON factor_lifecycle(status)")


def seed_existing(db, today):
    db.execute("""INSERT OR IGNORE INTO factor_lifecycle(id,birth_date,status)
                  SELECT id,?, 'legacy_observation' FROM factors""", (today,))
    db.execute("INSERT OR IGNORE INTO factor_evolution_meta(key,value) VALUES('last_prune_date',?)", (today,))


def write_report(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def mine(db_path, data_dir, today):
    report_path = Path(data_dir) / "evolution" / f"mine_{today}.json"
    if report_path.exists():
        # 同日重试不得继续消耗新候选或增加多重试验次数。
        original = json.loads(report_path.read_text(encoding="utf-8"))
        replay = dict(original)
        replay.update({"generated": 0, "inserted_ids": [], "idempotent_replay": True,
                       "original_generated": original.get("generated", 0)})
        return replay
    db = sqlite3.connect(db_path)
    ensure_schema(db)
    seed_existing(db, today)
    existing = {canonical(cat, tf, formula) for cat, tf, formula in db.execute("SELECT cat,tf,formula FROM factors")}
    pool = candidate_pool()
    random.Random(f"factor-evolution-{today}").shuffle(pool)
    used_families, selected, seen_today = set(), [], set()
    for cat, quota in DAILY_QUOTA.items():
        count = 0
        for c in pool:
            key = canonical(c["cat"], c["tf"], c["formula"])
            if (c["cat"] != cat or c["family"] in PAUSED_FAMILIES or key in existing
                    or key in seen_today or c["family"] in used_families):
                continue
            try:
                compiled = compile_formula(c["formula"], c["per_day"])
            except Exception:
                continue
            if js_check(compiled):
                continue
            selected.append(c); used_families.add(c["family"]); seen_today.add(key); count += 1
            if count >= quota:
                break
    prefix = f"EV-{today.replace('-', '')}-"
    max_num = 0
    for (fid,) in db.execute("SELECT id FROM factors WHERE id LIKE ?", (prefix + "%",)):
        try: max_num = max(max_num, int(fid.rsplit("-", 1)[1]))
        except ValueError: pass
    inserted = []
    for i, c in enumerate(selected, max_num + 1):
        fid = f"{prefix}{i:03d}"
        db.execute("""INSERT INTO factors(id,cat,family,name,formula,params,tf,datareq,datasource,usage,computable,reason)
                      VALUES(?,?,?,?,?,?,?,?,?,?,1,'')""",
                   (fid, c["cat"], c["family"], c["name"], c["formula"], c["params"], c["tf"],
                    "K线OHLCV", "kline", "语法搜索研究候选；仅进入隔离滚动验证，不直接上岗",))
        db.execute("INSERT INTO runnable(id,per_day) VALUES(?,?)", (fid, c["per_day"]))
        db.execute("""INSERT INTO factor_lifecycle(id,birth_date,status) VALUES(?,?,'probation')""", (fid, today))
        inserted.append(fid)
    db.commit()
    report = {"date": today, "action": "mine", "requested": sum(DAILY_QUOTA.values()),
              "generated": len(inserted), "inserted_ids": inserted,
              "by_category": dict(Counter(c["cat"] for c in selected)),
              "family_cap_per_day": 1, "research_only": True, "production_promotion": False}
    write_report(Path(data_dir) / "evolution" / f"mine_{today}.json", report)
    db.close()
    return report


def update_lifecycle(db_path, data_dir, validation_csv, today):
    report_path = Path(data_dir) / "evolution" / f"validation_{today}.json"
    if report_path.exists():
        original = json.loads(report_path.read_text(encoding="utf-8"))
        replay = dict(original)
        replay.update({"evaluated_this_day": 0, "research_failed": 0,
                       "original_evaluated": original.get("evaluated_this_day", 0),
                       "idempotent_replay": True})
        return replay
    db = sqlite3.connect(db_path)
    ensure_schema(db)
    seed_existing(db, today)
    passed = set()
    with open(validation_csv, encoding="utf-8-sig", newline="") as fp:
        for row in csv.DictReader(fp):
            if row.get("id"): passed.add(row["id"])
    rows = db.execute("""SELECT l.id,l.evaluation_days,l.consecutive_failures,l.last_evaluated_at
                         FROM factor_lifecycle l JOIN runnable r ON l.id=r.id
                         WHERE l.status!='retired'""").fetchall()
    changed = 0
    for fid, days, fails, last_date in rows:
        if last_date == today:
            continue
        ok = fid in passed
        db.execute("""UPDATE factor_lifecycle SET first_evaluated_at=COALESCE(first_evaluated_at,?),
                      last_evaluated_at=?,evaluation_days=?,consecutive_failures=?,last_status=? WHERE id=?""",
                   (today, today, days + 1, 0 if ok else fails + 1,
                    "research_passed" if ok else "validation_failed", fid))
        changed += 1
    last_prune = db.execute("SELECT value FROM factor_evolution_meta WHERE key='last_prune_date'").fetchone()[0]
    due = (dt.date.fromisoformat(today) - dt.date.fromisoformat(last_prune)).days >= PRUNE_DAYS
    retired = []
    if due:
        retired = [r[0] for r in db.execute("""SELECT id FROM factor_lifecycle
                   WHERE status!='retired' AND evaluation_days>=? AND consecutive_failures>=?""",
                   (PRUNE_DAYS, PRUNE_DAYS))]
        reason = f"连续至少{PRUNE_DAYS}个有效评估日未通过隔离滚动验证"
        db.executemany("""UPDATE factor_lifecycle SET status='retired',retired_at=?,retire_reason=? WHERE id=?""",
                       [(today, reason, fid) for fid in retired])
        db.executemany("DELETE FROM runnable WHERE id=?", [(fid,) for fid in retired])
        db.executemany("UPDATE factors SET computable=0,reason=? WHERE id=?", [(reason, fid) for fid in retired])
        db.execute("UPDATE factor_evolution_meta SET value=? WHERE key='last_prune_date'", (today,))
    db.commit()
    statuses = dict(db.execute("SELECT status,COUNT(*) FROM factor_lifecycle GROUP BY status"))
    next_prune = (dt.date.fromisoformat(today) if due else dt.date.fromisoformat(last_prune)) + dt.timedelta(days=PRUNE_DAYS)
    report = {"date": today, "action": "validate_and_prune", "evaluated_this_day": changed,
              "research_passed": len(passed), "research_failed": max(0, changed - len(passed)),
              "prune_due": due, "prune_days": PRUNE_DAYS,
              "min_evaluation_days": PRUNE_DAYS, "min_consecutive_failures": PRUNE_DAYS,
              "retired_count": len(retired), "retired_ids": retired,
              "next_prune_date": next_prune.isoformat(), "lifecycle_counts": statuses,
              "deletion_mode": "soft_delete_keep_history", "production_promotion": False}
    write_report(Path(data_dir) / "evolution" / f"validation_{today}.json", report)
    write_report(Path(data_dir) / "evolution" / "latest.json", report)
    db.close()
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["mine", "update"])
    parser.add_argument("--date", required=True)
    parser.add_argument("--data-dir", default=os.environ.get("FACTOR_DATA_DIR", "data/factor5000"))
    parser.add_argument("--validation-csv", default=os.environ.get("FACTOR_IC_OUTPUT", ""))
    args = parser.parse_args()
    dt.date.fromisoformat(args.date)
    db_path = os.path.join(args.data_dir, "factors.db")
    report = mine(db_path, args.data_dir, args.date) if args.action == "mine" else update_lifecycle(
        db_path, args.data_dir, args.validation_csv, args.date)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
