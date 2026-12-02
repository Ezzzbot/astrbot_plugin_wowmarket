"""快照 / 历史报文的解析与文本渲染。

两处结构以 2026-12 实测报文为准：

快照 `items` 是列式，字段顺序由 `columns` 指定，按列名映射、不写死下标。

历史（/history/full-24h）实测是「按小时分组的字典」：
    {"market": ..., "period": 3600, "window_start": 1796122800,
     "columns": ["item_id", "minimum_unit_copper", "last_lowest_buyout_copper",
                 "last_lowest_stack_quantity", "last_quantity", "last_auctions",
                 "last_market_value_copper", "p25_sum", "median_sum",
                 "samples", "last_observed_at"],
     "values": {"1796122800": [[25, 8700.0, 8700, 1, 6, 6, 52500, ...], ...], ...}}
小时不在列里，而是 `values` 的键。
"""

from __future__ import annotations

import time
from typing import Any

GOLD = 10000
SILVER = 100

STATUS_TEXT = {
    "ready": "正常",
    "no_snapshot": "暂无公开扫描",
    "pending": "等待生成",
    "stale": "沿用上次快照",
}

FACTION_TEXT = {"alliance": "联盟", "horde": "部落", "neutral": "中立"}

# 超过这个时长就提示价格可能已变
STALE_HINT_SECONDS = 6 * 3600


# ---------- 通用小工具 ----------

def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _ts(value: Any) -> int:
    try:
        ts = int(float(value))
    except (TypeError, ValueError):
        return 0
    if ts > 10_000_000_000:  # 毫秒
        ts //= 1000
    return ts if ts > 0 else 0


def fmt_money(copper: float, *, max_units: int = 2) -> str:
    """铜币 → 「1,234金56银」这样的口语金额。"""
    total = int(round(copper))
    gold, rest = divmod(abs(total), GOLD)
    silver, copper_part = divmod(rest, SILVER)
    parts: list[str] = []
    if gold:
        parts.append(f"{gold:,}金")
    if silver:
        parts.append(f"{silver}银")
    if copper_part or not parts:
        parts.append(f"{copper_part}铜")
    text = "".join(parts[:max_units])
    return f"-{text}" if total < 0 else text


def fmt_ago(ts: Any) -> str:
    ts = _ts(ts)
    if not ts:
        return "未知"
    delta = max(0, int(time.time()) - ts)
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    return f"{delta // 86400} 天前"


def fmt_stamp(ts: Any) -> str:
    """数据时间：相对 + 绝对，例如「10 分钟前（12-02 15:03）」。"""
    ts = _ts(ts)
    if not ts:
        return "未知"
    return f"{fmt_ago(ts)}（{time.strftime('%m-%d %H:%M', time.localtime(ts))}）"


def age_of(ts: Any) -> int:
    ts = _ts(ts)
    return 0 if not ts else max(0, int(time.time()) - ts)


def rows_of(payload: dict) -> list[dict]:
    """把列式 / 字典式 / 行式三种形态统一成 list[dict]。"""
    if not isinstance(payload, dict):
        return []

    rows = payload.get("items")
    if rows is None:
        rows = payload.get("rows") or payload.get("data") or []

    if isinstance(rows, dict):  # {item_id: {...}}
        out = []
        for key, val in rows.items():
            if isinstance(val, dict):
                row = dict(val)
                row.setdefault("item_id", key)
                out.append(row)
        return out

    if not isinstance(rows, list):
        return []

    cols = payload.get("columns")
    if cols and rows and isinstance(rows[0], (list, tuple)):
        return [dict(zip(cols, r)) for r in rows]

    return [r for r in rows if isinstance(r, dict)]


def market_list(payload: dict) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    items = payload.get("markets") or payload.get("data") or []
    return [m for m in items if isinstance(m, dict)] if isinstance(items, list) else []


# ---------- 快照 ----------

def parse_snapshot(payload: dict) -> dict:
    """返回 {"meta": {...}, "items": {item_id: 记录}}。"""
    items: dict[int, dict] = {}
    rows = rows_of(payload)
    for row in rows:
        try:
            item_id = int(row.get("item_id"))
        except (TypeError, ValueError):
            continue
        stack_qty = int(_num(row.get("lowest_stack_quantity")))
        stack_buyout = _num(row.get("lowest_buyout_copper"))
        items[item_id] = {
            "unit_price": stack_buyout / stack_qty if stack_qty else 0.0,
            "stack_buyout": stack_buyout,
            "stack_qty": stack_qty,
            "quantity": int(_num(row.get("quantity"))),
            "auctions": int(_num(row.get("auctions"))),
            "market_value": _num(row.get("market_value_copper")),
        }

    scanned_at = _ts(payload.get("scanned_at")) or next(
        (r.get("scanned_at") for r in rows if r.get("scanned_at")), 0
    )
    meta = {
        "market": payload.get("market"),
        "label": payload.get("label"),
        "snapshot_id": payload.get("snapshot_id"),
        "status": payload.get("status"),
        "scanned_at": scanned_at,
        "published_at": _ts(payload.get("published_at")),
    }
    return {"meta": meta, "items": items}


# ---------- 历史 ----------

_PRICE_KEYS = ("minimum_unit_copper", "lowest_unit_copper", "lowest_price_copper", "min_unit_copper")


def parse_history(payload: dict) -> dict[int, list[tuple[int, float]]]:
    """归一化成 {item_id: [(小时起始 ts, 该小时最低单价), ...]}。

    实测结构是 `values` 字典：键为小时起始 Unix 秒，值为该小时所有物品的行。
    只留「小时 + 最低单价」两列；24 个桶 × 7000 物品约 17 万条。
    """
    series: dict[int, list[tuple[int, float]]] = {}
    if not isinstance(payload, dict):
        return series

    values = payload.get("values")
    if isinstance(values, dict):
        cols = payload.get("columns") or []
        index = {name: i for i, name in enumerate(cols)}
        i_item = index.get("item_id", 0)
        i_price = next((index[k] for k in _PRICE_KEYS if k in index), 1)
        for hour_key, rows in values.items():
            hour = _ts(hour_key)
            if not hour or not isinstance(rows, list):
                continue
            for row in rows:
                try:
                    item_id = int(row[i_item])
                    price = float(row[i_price])
                except (IndexError, TypeError, ValueError):
                    continue
                if price <= 0:
                    continue
                series.setdefault(item_id, []).append((hour, price))
    else:
        # 兼容其它形态（万一官方改成平铺行）
        for row in rows_of(payload):
            try:
                item_id = int(row.get("item_id"))
            except (TypeError, ValueError):
                continue
            hour = _ts(row.get("hour") or row.get("hour_start") or row.get("bucket"))
            raw_price = next((row[k] for k in _PRICE_KEYS if k in row), None)
            price = _num(raw_price)
            if hour and price > 0:
                series.setdefault(item_id, []).append((hour, price))

    for rows in series.values():
        rows.sort(key=lambda r: r[0])
    return series


def trend_of(series: list[tuple[int, float]] | None, current: float) -> dict | None:
    """24h 走势摘要。current 为当前快照的最低单价。"""
    if not series:
        return None
    prices = [p for _, p in series if p > 0]
    if not prices:
        return None
    base = prices[0] or current
    return {
        "avg": sum(prices) / len(prices),
        "min": min(prices),
        "max": max(prices),
        "change": (current - base) / base * 100 if base else 0.0,
        "points": len(prices),
        "last_at": series[-1][0],
    }


_BLOCKS = "▁▂▃▄▅▆▇█"


def sparkline(
    series: list[tuple[int, float]] | None,
    hours: int = 24,
    now: float | None = None,
) -> str | None:
    """把小时桶画成一行柱状图，缺失的小时用 · 占位。"""
    if not series:
        return None
    current_hour = int((now or time.time()) // 3600 * 3600)
    lookup = {int(ts // 3600 * 3600): price for ts, price in series if price > 0}
    if not lookup:
        return None
    # 只画有采样的那段，别让半屏都是占位点
    start = max(min(lookup), current_hour - 3600 * (hours - 1))
    slots = [start + 3600 * i for i in range(int((current_hour - start) // 3600) + 1)]
    values = [lookup.get(slot) for slot in slots]
    while len(values) > 1 and values[-1] is None:  # 当前小时还没采到，别留空柱子
        values.pop()

    known = [v for v in values if v]
    if len(known) < 3:  # 采样太少，画出来反而误导
        return None
    low, high = min(known), max(known)
    span = (high - low) or 1.0
    chars = []
    for value in values:
        if not value:
            chars.append("·")
            continue
        idx = int(round((value - low) / span * (len(_BLOCKS) - 1)))
        chars.append(_BLOCKS[max(0, min(idx, len(_BLOCKS) - 1))])
    return "".join(chars)


def render_quote(
    name: str,
    item_id: int,
    quote: dict,
    market_label: str,
    trend: dict | None,
    *,
    chart: str | None = None,
    has_image: bool = False,
    scanned_at: Any = None,
    stale: bool = False,
    offline: bool = False,
    no_history: bool = False,
) -> str:
    lines = [f"【{name}】#{item_id}  ·  {market_label}"]

    if quote["stack_qty"]:
        lines.append(
            f"最低单价  {fmt_money(quote['unit_price'])}/件"
            f"（整组 {fmt_money(quote['stack_buyout'])} × {quote['stack_qty']}）"
        )
    else:
        lines.append("最低单价  —")

    lines.append(f"在售      {quote['quantity']:,} 件 · {quote['auctions']:,} 单")
    lines.append(f"挂单总额  {fmt_money(quote['market_value'])}")

    if has_image and trend:
        # 折线已经画在图里，文字只留统计值，别重复占屏
        lines.append(
            f"24h       低 {fmt_money(trend['min'])} ｜ 高 {fmt_money(trend['max'])}"
            f" ｜ 均 {fmt_money(trend['avg'])} ｜ {trend['change']:+.1f}%"
        )
    elif chart and trend:
        lines.append(f"24h       {chart}")
        lines.append(
            f"          低 {fmt_money(trend['min'])} ｜ 高 {fmt_money(trend['max'])}"
            f" ｜ 均 {fmt_money(trend['avg'])} ｜ {trend['change']:+.1f}%"
        )
    elif trend:
        lines.append(
            f"24h       均 {fmt_money(trend['avg'])} ｜ 低 {fmt_money(trend['min'])}"
            f" ｜ 高 {fmt_money(trend['max'])} ｜ 较 24h 前 {trend['change']:+.1f}%"
        )
    elif no_history:
        lines.append("24h       （走势数据首次加载中，稍后再查就能显示）")

    stamp = scanned_at or quote.get("scanned_at")
    lines.append(f"采样      {fmt_stamp(stamp)}")

    age = age_of(stamp)
    if not age:
        lines.append("注意：拿不到采样时间，无法判断数据新旧。")
    elif age >= STALE_HINT_SECONDS:
        lines.append(f"注意：采样已超过 {age // 3600} 小时，价格可能已经变化。")
    if stale:
        lines.append("注意：官方当前提供的是上次成功快照。")
    if offline:
        lines.append("注意：这次没取到最新快照，显示的是本地缓存。")

    lines.append("数据来源：咕咕交易所")
    return "\n".join(lines)
