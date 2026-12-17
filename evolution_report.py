# -*- coding: utf-8 -*-
"""将每日隔离因子进化结果渲染为适合手机阅读的 HTML 邮件。

只读取研究产物，不选择生产因子、不修改交易状态。默认写出 HTML，并把邮件主题
写入 GITHUB_OUTPUT；真正发信由现有 action-send-mail 和仓库 MAIL_* 密钥完成。
"""
import argparse
import csv
import datetime as dt
import html
import json
import os
import sqlite3
from collections import Counter
from pathlib import Path

from factor_mining import HYPOTHESES, PAUSED_FAMILIES

BG = "#07111f"
CARD = "#101d2e"
BORDER = "#22334a"
TEXT = "#e6f1ff"
MUTED = "#8ca3bb"
GREEN = "#2dd4a7"
RED = "#ff6b7a"
GOLD = "#f3c969"
BLUE = "#70a5ff"


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def esc(value):
    return html.escape(str(value if value is not None else "—"))


def metric(label, value, color=TEXT):
    return (f'<td width="25%" style="padding:10px 6px;text-align:center;background:{CARD};'
            f'border:1px solid {BORDER};border-radius:10px;">'
            f'<div style="font-size:20px;font-weight:800;color:{color};">{esc(value)}</div>'
            f'<div style="font-size:11px;color:{MUTED};margin-top:3px;">{esc(label)}</div></td>')


def scalp_shadow_section(shadow):
    """手机端顶部影子摘要；文件缺失时明确降级，不使用旧数据冒充本轮结果。"""
    if not shadow:
        return (f'<tr><td style="padding:3px 6px 6px;color:{TEXT};font-size:15px;font-weight:750;">⚡ 超短持仓影子（独立研究）</td></tr>'
                f'<tr><td style="padding:0 6px 10px;"><div style="background:{CARD};border:1px solid {GOLD};'
                f'border-radius:10px;padding:10px 12px;color:{GOLD};font-size:12px;">'
                '本轮未生成影子汇总；其余挖掘、验证和清退结果不受影响。</div></td></tr>')

    def totals(key):
        parts = [r.get(key) or {} for r in shadow.get("factors", []) if r.get("status") == "evaluated"]
        trades = sum(int(p.get("trades") or 0) for p in parts)
        gross = sum(float(p.get("gross_sum") or 0) for p in parts)
        fee = sum(float(p.get("fee_sum") or 0) for p in parts)
        net = sum(float(p.get("net_sum") or 0) for p in parts)
        if not trades:
            return "无交易样本"
        return (f'{trades:,}笔｜单笔毛{gross/trades:+.4f}%｜费{fee/trades:.4f}%｜'
                f'<span style="color:{GREEN if net > 0 else RED};font-weight:700;">净{net/trades:+.4f}%</span>')

    cards = "".join((
        metric("原生候选", shadow.get("candidate_count", "—"), BLUE),
        metric("六段验证全正", shadow.get("validation_all_six_positive_count", "—"), GREEN),
        metric("最终25%为正·只读", shadow.get("holdout_positive_count", "—"), GOLD),
        metric("方向不稳定", shadow.get("direction_unstable_count", "—"), RED),
    ))
    return f'''<tr><td style="padding:3px 6px 6px;color:{TEXT};font-size:15px;font-weight:750;">⚡ 超短持仓影子（独立研究）</td></tr>
<tr><td style="padding:0 6px 4px;"><table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:separate;border-spacing:4px;"><tr>{cards}</tr></table></td></tr>
<tr><td style="padding:0 6px 10px;"><div style="background:{CARD};border:1px solid {BORDER};border-radius:10px;padding:10px 12px;font-size:12px;line-height:1.75;color:{TEXT};">
<b>三段验证：</b>{totals("validation")}<br>
<b>最终25%只读：</b>{totals("test_report_only")}<br>
<span style="color:{MUTED};">计算错误 {esc(shadow.get("error_count", "—"))} 个。已匹配补仓、分批止盈、移动止损、60分钟限时、利润巡航和逐腿费用；六段全正也不等于自动转正。合计只用于候选体检，不是账户收益。</span>
</div></td></tr>'''


def load_new_factors(db_path, mine):
    ids = mine.get("inserted_ids") or []
    if not ids or not Path(db_path).exists():
        return [], {}
    marks = ",".join("?" for _ in ids)
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            f"SELECT id,cat,family,name,tf FROM factors WHERE id IN ({marks})", ids
        ).fetchall()
        lifecycle = conn.execute(
            f"SELECT id,evaluation_days,consecutive_failures,last_status,status "
            f"FROM factor_lifecycle WHERE id IN ({marks})", ids
        ).fetchall()
        counts = {
            "factors": conn.execute("SELECT COUNT(*) FROM factors").fetchone()[0],
            "runnable": conn.execute("SELECT COUNT(*) FROM runnable").fetchone()[0],
            "retired": conn.execute("SELECT COUNT(*) FROM factor_lifecycle WHERE status='retired'").fetchone()[0],
        }
    finally:
        conn.close()
    order = {fid: i for i, fid in enumerate(ids)}
    rows.sort(key=lambda row: order.get(row[0], 999999))
    return rows, {"lifecycle": lifecycle, "counts": counts}


def build_report(data_dir, date, job_status):
    data_dir = Path(data_dir)
    evolution = data_dir / "evolution"
    mine = read_json(evolution / f"mine_{date}.json")
    latest = read_json(evolution / f"validation_{date}.json") or read_json(evolution / "latest.json")
    db_path = data_dir / "factors.db"
    factors, extra = load_new_factors(db_path, mine)
    lifecycle = {row[0]: row for row in extra.get("lifecycle", [])}
    counts = extra.get("counts", {})

    passed = []
    try:
        with (evolution / "validation_all.csv").open(encoding="utf-8-sig", newline="") as fp:
            passed = [row for row in csv.DictReader(fp) if row.get("id")]
    except FileNotFoundError:
        pass
    new_ids = set(mine.get("inserted_ids") or [])
    passed_new = [row for row in passed if row["id"] in new_ids]

    success = str(job_status).lower() == "success"
    status_text = "成功" if success else "失败 / 未完成"
    status_color = GREEN if success else RED
    generated = mine.get("generated", "—")
    research_passed = latest.get("research_passed", len(passed) if passed else "—")
    retired = latest.get("retired_count", "—")
    shadow = read_json(evolution / "scalp_shadow_summary.json")
    shadow_subject = f' · 超短全正{shadow["validation_all_six_positive_count"]}' if shadow else " · 超短影子未出"
    subject = (f"🧬 因子进化日报 {date[5:]}｜新增{generated} · 研究通过{research_passed} · "
               f"清退{retired}{shadow_subject} · {status_text}")

    category_order = ["超短线", "日内", "波段", "超跌超涨防护", "消息面防护"]
    by_category = mine.get("by_category") or {}
    active_by_category = Counter(h["cat"] for h in HYPOTHESES
                                 if f'EV/{h["family"]}' not in PAUSED_FAMILIES)
    covered_by_category = Counter(row[1] for row in factors)
    active_total = sum(active_by_category.values())
    covered_total = sum(covered_by_category.values()) if mine else None
    coverage_pct = f'{covered_total / active_total * 100:.0f}%' if covered_total is not None and active_total else "—"
    category_cells = "".join(
        f'<tr><td style="padding:6px 9px;color:{TEXT};">{esc(cat)}</td>'
        f'<td style="padding:6px 9px;text-align:right;color:{BLUE};font-weight:700;">'
        f'{esc(by_category.get(cat, 0))} 个<br><span style="color:{MUTED};font-size:10px;font-weight:400;">'
        f'机制 {covered_by_category.get(cat, 0)}/{active_by_category.get(cat, 0)}</span></td></tr>'
        for cat in category_order
    ) if mine else f'<tr><td style="padding:8px;color:{MUTED};">未生成本日挖掘报告</td></tr>'

    factor_rows = []
    for fid, cat, family, name, tf in factors:
        life = lifecycle.get(fid)
        last_status = life[3] if life else "未评估"
        evaluation_days = life[1] if life else 0
        failures = life[2] if life else 0
        ok = last_status == "research_passed"
        result_color = GREEN if ok else (RED if last_status == "validation_failed" else MUTED)
        result_text = ("研究通过" if ok else "未通过" if last_status == "validation_failed" else "待评估")
        factor_rows.append(
            f'<tr style="border-top:1px solid {BORDER};">'
            f'<td style="padding:7px 6px;color:{MUTED};font-size:11px;white-space:nowrap;">{esc(fid)}</td>'
            f'<td style="padding:7px 6px;color:{TEXT};font-size:12px;white-space:nowrap;">{esc(cat)}<br>'
            f'<span style="color:{MUTED};font-size:11px;">{esc(tf)}</span></td>'
            f'<td style="padding:7px 6px;color:{TEXT};font-size:12px;">{esc(name)}<br>'
            f'<span style="color:{MUTED};font-size:10px;">{esc(family)}</span></td>'
            f'<td style="padding:7px 6px;text-align:right;color:{result_color};font-size:11px;white-space:nowrap;">'
            f'{result_text}<br><span style="color:{MUTED};">累计{evaluation_days}日 · 连败{failures}日</span></td></tr>'
        )
    if not factor_rows:
        factor_rows.append(f'<tr><td style="padding:10px;color:{MUTED};">没有可展示的新增因子明细</td></tr>')

    passed_rows = "".join(
        f'<tr style="border-top:1px solid {BORDER};"><td style="padding:6px;color:{MUTED};font-size:11px;">{esc(row["id"])}</td>'
        f'<td style="padding:6px;color:{TEXT};font-size:12px;">{esc(row.get("cat"))} · {esc(row.get("name"))}</td>'
        f'<td style="padding:6px;color:{BLUE};font-size:11px;text-align:right;">{esc(row.get("tf"))}</td></tr>'
        for row in passed[:30]
    ) or f'<tr><td style="padding:9px;color:{MUTED};">本轮没有因子通过冻结验证标准</td></tr>'

    retired_ids = latest.get("retired_ids") or []
    retired_text = "、".join(retired_ids) if retired_ids else "本日无清退"
    run_url = os.environ.get("FACTOR_RUN_URL") or (
        f'{os.environ.get("GITHUB_SERVER_URL", "https://github.com")}/'
        f'{os.environ.get("GITHUB_REPOSITORY", "chen0310peng/factor5000")}/actions/runs/'
        f'{os.environ.get("GITHUB_RUN_ID", "")}'
    )
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    next_prune = latest.get("next_prune_date", "待验证完成后确定")
    evaluated = latest.get("evaluated_this_day", "—")
    failed = latest.get("research_failed", "—")

    doc = f'''<!DOCTYPE html><html><body style="margin:0;padding:0;background:{BG};">
<table width="100%" cellpadding="0" cellspacing="0" style="background:{BG};padding:14px 6px;"><tr><td align="center">
<table width="680" cellpadding="0" cellspacing="0" style="max-width:680px;width:100%;font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;">
<tr><td style="padding:6px 6px 12px;">
  <div style="font-size:21px;font-weight:800;color:{TEXT};">🧬 因子进化日报</div>
  <div style="font-size:12px;color:{MUTED};margin-top:5px;">{esc(date)} · 云端自动挖掘 / 滚动验证 / 生命周期管理 · 生成于 {now}（北京时间）</div>
</td></tr>
<tr><td style="padding:0 6px 10px;"><div style="background:{CARD};border:1px solid {status_color};border-radius:10px;padding:10px 12px;">
  <span style="color:{status_color};font-weight:800;">● {status_text}</span>
  <span style="color:{MUTED};font-size:12px;">　本轮新增通过 {len(passed_new)} 个；研究通过不等于生产上岗</span>
</div></td></tr>
<tr><td style="padding:0 6px 10px;"><table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:separate;border-spacing:4px;">
<tr>{metric("本日新增", generated, BLUE)}{metric("研究通过", research_passed, GREEN)}{metric("本日清退", retired, GOLD)}{metric("可运行研究池", counts.get("runnable", "—"))}</tr>
</table></td></tr>
{scalp_shadow_section(shadow)}
<tr><td style="padding:3px 6px 6px;color:{TEXT};font-size:15px;font-weight:750;">① 今日挖掘配额</td></tr>
<tr><td style="padding:0 6px 10px;"><table width="100%" cellpadding="0" cellspacing="0" style="background:{CARD};border:1px solid {BORDER};border-radius:10px;">{category_cells}</table>
<div style="padding:7px 10px 0;color:{MUTED};font-size:11px;">机制覆盖：<span style="color:{BLUE};font-weight:700;">{esc(covered_total) if covered_total is not None else "—"}/{active_total} · {coverage_pct}</span>　每机制每天最多1个，不用同族参数凑数。</div></td></tr>
<tr><td style="padding:3px 6px 6px;color:{TEXT};font-size:15px;font-weight:750;">② 新因子逐条结果</td></tr>
<tr><td style="padding:0 6px 10px;"><table width="100%" cellpadding="0" cellspacing="0" style="background:{CARD};border:1px solid {BORDER};border-radius:10px;">
<tr><td style="padding:6px;color:{MUTED};font-size:10px;">ID</td><td style="padding:6px;color:{MUTED};font-size:10px;">类别/周期</td><td style="padding:6px;color:{MUTED};font-size:10px;">机制</td><td style="padding:6px;color:{MUTED};font-size:10px;text-align:right;">状态</td></tr>
{''.join(factor_rows)}</table></td></tr>
<tr><td style="padding:3px 6px 6px;color:{TEXT};font-size:15px;font-weight:750;">③ 本轮全部研究通过名单</td></tr>
<tr><td style="padding:0 6px 10px;"><table width="100%" cellpadding="0" cellspacing="0" style="background:{CARD};border:1px solid {BORDER};border-radius:10px;">{passed_rows}</table></td></tr>
<tr><td style="padding:0 6px 10px;"><table width="100%" cellpadding="0" cellspacing="0" style="background:{CARD};border:1px solid {BORDER};border-radius:10px;">
<tr><td style="padding:10px 12px;color:{TEXT};font-size:13px;line-height:1.75;">
<b>生命周期与清退</b><br>
本日有效评估：{esc(evaluated)}　未通过：{esc(failed)}<br>
清退名单：{esc(retired_text)}<br>
下次清理日：<span style="color:{GOLD};font-weight:700;">{esc(next_prune)}</span><br>
<span style="color:{MUTED};font-size:12px;">规则：每 35 天清理一次，连续至少 35 个有效评估日不合格才软删除；合格一次清零连续失败。历史公式保留，防止重复挖掘。</span>
</td></tr></table></td></tr>
<tr><td style="padding:0 6px 10px;color:{MUTED};font-size:11px;line-height:1.7;">
隔离约束：本任务不自动替换生产池，不修改开平仓或止盈止损。行情源可达性以当轮日志为准；OKX 一致性检查不等于独立双源验证。<br>
<a href="{esc(run_url)}" style="color:{BLUE};text-decoration:none;">查看本次 GitHub 云端运行与完整日志 →</a>
</td></tr>
</table></td></tr></table></body></html>'''
    return subject, doc


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat())
    parser.add_argument("--data-dir", default=os.environ.get("FACTOR_DATA_DIR", "data/factor5000"))
    parser.add_argument("--output")
    parser.add_argument("--status", default=os.environ.get("JOB_STATUS", "success"))
    args = parser.parse_args()
    output = Path(args.output) if args.output else Path(args.data_dir) / "evolution" / f"daily_report_{args.date}.html"
    subject, doc = build_report(args.data_dir, args.date, args.status)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(doc, encoding="utf-8")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fp:
            fp.write(f"subject={subject}\n")
            fp.write(f"html_path={output.as_posix()}\n")
    print(f"日报已生成：{output}（{subject}）")


if __name__ == "__main__":
    main()
