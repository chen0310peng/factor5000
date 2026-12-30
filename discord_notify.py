# -*- coding: utf-8 -*-
"""把云端策略信号与账本事件推送到 Discord；不执行交易、不修改交易策略。

输入：data/discord_events_pending.json + data/live_state.json
环境变量：DISCORD_WEBHOOK_BTC / ETH / ORDERS / RISK；测试可用 DISCORD_WEBHOOK_TEST。
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

from send_mail import POS_KEY, find_trade, parse_events

WEBHOOK_ENVS = {
    "BTC": "DISCORD_WEBHOOK_BTC",
    "ETH": "DISCORD_WEBHOOK_ETH",
    "ORDERS": "DISCORD_WEBHOOK_ORDERS",
    "RISK": "DISCORD_WEBHOOK_RISK",
    "TEST": "DISCORD_WEBHOOK_TEST",
}
USERNAMES = {
    "BTC": "AI探索因子 · BTC策略",
    "ETH": "AI探索因子 · ETH策略",
    "ORDERS": "AI探索因子 · 订单通知",
    "RISK": "AI探索因子 · 止盈止损",
    "TEST": "AI探索因子 · 推送测试",
}
BLUE, GREEN, RED, GOLD, GRAY = 0x5865F2, 0x2ECC71, 0xED4245, 0xF1C40F, 0x95A5A6
OPEN_PREFIXES = ("🆕", "⚡", "🔥", "🔁", "🌊")


def text(value, default="—"):
    return default if value is None or value == "" else str(value)


def price(value):
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return "—"


def score(value):
    try:
        return f"{float(value):+.3f}"
    except (TypeError, ValueError):
        return "—"


def embed(title, color, generated_at, description=None, fields=None):
    result = {
        "title": title[:256],
        "color": color,
        "footer": {"text": f"{generated_at} 北京时间｜云端策略账本事件，不等于交易所成交回报"},
    }
    if description:
        result["description"] = str(description)[:4000]
    if fields:
        result["fields"] = [
            {"name": str(name)[:256], "value": str(value)[:1024] or "—", "inline": inline}
            for name, value, inline in fields
        ]
    return result


def signal_embed(item, generated_at):
    sym = item["symbol"]
    direction = item.get("direction", "?")
    levels = item.get("levels") or {}
    color = GREEN if direction == "多" else RED
    return embed(
        f"📡 {sym} 新{direction}信号 · {item.get('mode', '策略')}",
        color,
        generated_at,
        fields=[
            ("方向", "做多" if direction == "多" else "做空", True),
            ("信号强度", score(item.get("score")), True),
            ("开仓位置（参考）", price(levels.get("entry", item.get("price"))), True),
            ("初始止损", price(levels.get("stop")), True),
            ("止盈 1", price(levels.get("tp1")), True),
            ("止盈 2", price(levels.get("tp2")), True),
            ("止盈 3", price(levels.get("tp3")), True),
            ("本轮处理", text(item.get("outcome"), "本轮未产生开仓事件"), False),
        ],
    )


def infer_symbol(raw, item):
    if item.get("sym"):
        return item["sym"]
    match = re.search(r"\b(BTC|ETH)\b", raw)
    return match.group(1) if match else "未知"


def infer_mode(raw, item, trade=None):
    if item.get("mode"):
        return item["mode"]
    if "超短线" in raw or raw.startswith(("🔥", "🔁", "🌊")):
        return "超短线"
    if "日内" in raw or raw.startswith("⚡"):
        return "日内"
    if trade and trade.get("mode"):
        return trade["mode"]
    return "波段"


def current_position(state, sym, mode):
    key = POS_KEY.get(mode)
    return ((state.get(key) or {}).get(sym) or {}) if key else {}


def order_context(raw, state):
    item = parse_events([raw])[0]
    sym = infer_symbol(raw, item)
    any_trade = find_trade(state.get("trades", []), sym) if sym != "未知" else None
    mode = infer_mode(raw, item, any_trade)
    is_open = item.get("kind") == "open" or raw.startswith(OPEN_PREFIXES)
    trade = find_trade(state.get("trades", []), sym, mode, closed_only=not is_open) if sym != "未知" else None
    pos = current_position(state, sym, mode)
    return item, sym, mode, trade, pos, is_open


def order_embed(raw, state, generated_at):
    item, sym, mode, trade, pos, is_open = order_context(raw, state)
    trade = trade or {}
    kind = item.get("kind")
    if is_open:
        direction = item.get("dir") or trade.get("dir") or ("多" if "开多" in raw else "空")
        open_price = item.get("price", trade.get("entry"))
        size = item.get("size", trade.get("sizePct"))
        stop = pos.get("stop", trade.get("stop"))
        add = pos.get("add", trade.get("add"))
        tps = [pos.get(f"tp{i}", trade.get(f"tp{i}")) for i in (1, 2, 3)]
        fields = [
            ("模式", mode, True),
            ("方向", f"{'做多' if direction == '多' else '做空'} {sym}", True),
            ("策略仓位", f"{size:.1f}%" if isinstance(size, (int, float)) else text(size), True),
            ("开仓参考价", price(open_price), True),
            ("止损", price(stop), True),
            ("补仓位", price(add), True),
            ("止盈 1 / 2 / 3", " / ".join(price(v) for v in tps), False),
        ]
        return embed(f"{'📈' if direction == '多' else '📉'} 策略开{direction} · {sym}",
                     GREEN if direction == "多" else RED, generated_at, raw, fields)
    if kind == "add" or raw.startswith("➕"):
        return embed(f"➕ 策略补仓 · {sym} · {mode}", GOLD, generated_at, raw, [
            ("补仓价", price(item.get("price")), True),
            ("新均价", price(item.get("avg")), True),
            ("本笔补仓", f"{item['size']:.1f}%" if item.get("size") is not None else "—", True),
            ("当前止损", price(pos.get("stop")), True),
        ])
    pnl = item.get("pnl") if item.get("pnl") is not None else trade.get("netPnl", trade.get("pnl"))
    color = GREEN if isinstance(pnl, (int, float)) and pnl >= 0 else RED if pnl is not None else GRAY
    gross = trade.get("grossPnl")
    net_r = trade.get("netRealized", trade.get("realized"))
    return embed(f"📋 策略订单更新 · {sym} · {mode}", color, generated_at, raw, [
        ("开仓价", price(trade.get("entry")), True),
        ("平仓/事件价", price(item.get("price", trade.get("exitPrice"))), True),
        ("净盈亏（平仓腿）", f"{pnl:+.2f}%" if isinstance(pnl, (int, float)) else "—", True),
        ("毛盈亏", f"{gross:+.2f}%" if isinstance(gross, (int, float)) else "—", True),
        ("费/滑点/资金费", (f"-{trade.get('feePct', 0):.2f}% / -{trade.get('slippagePct', 0):.2f}% / "
                              f"{trade.get('fundingPnlPct', 0):+.3f}%") if gross is not None else "—", True),
        ("全单净权益", f"{net_r:+.3f}%" if isinstance(net_r, (int, float)) else "—", True),
        ("原因", text(item.get("reason"), trade.get("reason", "见事件原文")), False),
    ])


def risk_embed(raw, state, generated_at):
    item, sym, mode, trade, pos, is_open = order_context(raw, state)
    trade = trade or {}
    if is_open:
        stop = pos.get("stop", trade.get("stop"))
        tps = [pos.get(f"tp{i}", trade.get(f"tp{i}")) for i in (1, 2, 3)]
        return embed(f"🎯 初始止盈止损 · {sym} · {mode}", GOLD, generated_at, raw, [
            ("开仓参考价", price(item.get("price", trade.get("entry"))), True),
            ("止损", price(stop), True),
            ("补仓位", price(pos.get("add", trade.get("add"))), True),
            ("止盈 1 / 2 / 3", " / ".join(price(v) for v in tps), False),
        ])
    fields = [("模式", mode, True)]
    if pos:
        fields.extend([
            ("当前止损", price(pos.get("stop")), True),
            ("剩余仓位", text(pos.get("sizePct")) + ("%" if pos.get("sizePct") is not None else ""), True),
            ("止盈 1 / 2 / 3", " / ".join(price(pos.get(f"tp{i}")) for i in (1, 2, 3)), False),
        ])
    elif item.get("price") is not None:
        fields.append(("事件价格", price(item.get("price")), True))
    return embed(f"🛡️ 止盈止损更新 · {sym} · {mode}", GOLD, generated_at, raw, fields)


def is_risk_event(raw, item):
    return (raw.startswith(("🆕", "⚡", "🔥", "🔁", "🌊", "🛑", "💰", "🪜", "⏰", "⏸"))
            or item.get("kind") in ("open", "tp", "movestop")
            or any(word in raw for word in ("止损", "止盈", "回撤保护")))


def build_deliveries(payload, state):
    generated_at = payload.get("generated_at", "未知时间")
    deliveries = []
    for item in payload.get("signals", []):
        route = item.get("symbol")
        if route not in ("BTC", "ETH"):
            raise ValueError(f"未知信号币种：{route}")
        deliveries.append((route, signal_embed(item, generated_at)))
    for raw in payload.get("events", []):
        item = parse_events([raw])[0]
        if not raw.startswith(("🪜", "⏸")):
            deliveries.append(("ORDERS", order_embed(raw, state, generated_at)))
        if is_risk_event(raw, item):
            deliveries.append(("RISK", risk_embed(raw, state, generated_at)))
    return deliveries


class DiscordSender:
    def __init__(self, session=None):
        self.session = session or requests.Session()
        proxy = os.environ.get("DISCORD_PROXY")
        self.proxies = {"http": proxy, "https": proxy} if proxy else None

    def send(self, route, card):
        env_name = WEBHOOK_ENVS[route]
        url = os.environ.get(env_name, "").strip()
        if not url:
            raise RuntimeError(f"缺少 {env_name}")
        body = {"username": USERNAMES[route], "embeds": [card]}
        last_error = None
        for attempt in range(4):
            try:
                response = self.session.post(url, json=body, timeout=25, proxies=self.proxies)
                if response.status_code == 429:
                    retry_after = 1.0
                    try:
                        retry_after = float(response.json().get("retry_after", 1.0))
                    except Exception:
                        pass
                    time.sleep(min(max(retry_after, 0.2), 15))
                    continue
                if response.status_code >= 500 and attempt < 3:
                    time.sleep(1 + attempt)
                    continue
                if not response.ok:
                    raise RuntimeError(f"Discord {route} HTTP {response.status_code}: {response.text[:200]}")
                print(f"Discord 推送成功：{route}，HTTP {response.status_code}")
                return
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 3:
                    time.sleep(1 + attempt)
                    continue
        raise RuntimeError(f"Discord {route} 推送失败：{last_error or '多次限流/服务异常'}")


def test_card():
    return embed("【推送测试】Discord 分类通知接入成功", BLUE, "测试消息",
                 "此处仅用于管理员测试，不代表任何交易信号或实盘订单。")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="data/discord_events_pending.json")
    parser.add_argument("--state", default="data/live_state.json")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()
    if args.test:
        deliveries = [("TEST", test_card())]
    else:
        path = Path(args.input)
        if not path.exists():
            print("无待发 Discord 事件，跳过")
            return 0
        payload = json.loads(path.read_text(encoding="utf-8"))
        state = json.loads(Path(args.state).read_text(encoding="utf-8"))
        deliveries = build_deliveries(payload, state)
    if args.dry_run:
        print(json.dumps([{"route": route, "embed": card} for route, card in deliveries],
                         ensure_ascii=False, indent=2))
        return 0
    sender = DiscordSender()
    for route, card in deliveries:
        sender.send(route, card)
    print(f"本轮 Discord 推送完成：{len(deliveries)} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
