"""离线自检：不装 AstrBot、不调接口，用假报文跑通解析与命令链路。

    python tests/test_offline.py

报文结构照抄 2026-12 的真实响应（快照列式、历史 values 按小时分组），
改完 market_data.py 的字段映射后先跑这个，再去群里试。
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ---------------- 打桩 ----------------

ah = types.ModuleType("aiohttp")


class _ClientTimeout:
    def __init__(self, **kwargs):
        pass


class _ClientSession:
    closed = False

    def __init__(self, **kwargs):
        pass

    async def close(self):
        self.closed = True


class _ClientError(Exception):
    pass


ah.ClientTimeout = _ClientTimeout
ah.ClientSession = _ClientSession
ah.ClientError = _ClientError
sys.modules.setdefault("aiohttp", ah)

astrbot = types.ModuleType("astrbot")
api = types.ModuleType("astrbot.api")
api.logger = logging.getLogger("astrbot")
api.AstrBotConfig = dict

event_mod = types.ModuleType("astrbot.api.event")


class AstrMessageEvent:
    pass


filter_mod = types.ModuleType("astrbot.api.event.filter")


def command(name, alias=None):
    def deco(fn):
        fn.__cmd__ = name
        return fn

    return deco


filter_mod.command = command
filter_mod.PermissionType = object
filter_mod.permission_type = lambda *a, **kw: (lambda fn: fn)
event_mod.AstrMessageEvent = AstrMessageEvent
event_mod.filter = filter_mod

star_mod = types.ModuleType("astrbot.api.star")


class Context:
    pass


class Star:
    def __init__(self, context):
        self.context = context


def register(*args, **kwargs):
    def deco(cls):
        return cls

    return deco


star_mod.Context = Context
star_mod.Star = Star
star_mod.register = register
astrbot.api = api
api.event = event_mod
api.star = star_mod
for name, module in {
    "astrbot": astrbot,
    "astrbot.api": api,
    "astrbot.api.event": event_mod,
    "astrbot.api.event.filter": filter_mod,
    "astrbot.api.star": star_mod,
}.items():
    sys.modules.setdefault(name, module)

import main  # noqa: E402

# ---------------- 假数据（照抄真实结构） ----------------

NOW = int(time.time())
HOUR = NOW // 3600 * 3600
MARKET_ID = "forever.pvp.alliance.cn"

MARKETS = {
    "markets": [
        {
            "market": MARKET_ID,
            "label": "国服 PvP · 联盟",
            "region": "cn",
            "ruleset": "pvp",
            "faction": "alliance",
            "snapshot_id": 27362,
            "url": f"/open/v1/markets/{MARKET_ID}/snapshots/27362",
            "status": "ready",
            "scanned_at": NOW - 600,
            "published_at": NOW - 300,
        }
    ]
}

# 真实列顺序：lowest_buyout_copper 在 lowest_stack_quantity 之前
SNAPSHOT = {
    "market": MARKET_ID,
    "snapshot_id": 27362,
    "scanned_at": NOW - 600,
    "published_at": NOW - 300,
    "columns": [
        "item_id",
        "lowest_buyout_copper",
        "lowest_stack_quantity",
        "quantity",
        "auctions",
        "market_value_copper",
    ],
    "items": [
        [12345, 2468000, 20, 1240, 37, 61200000],
        [25, 8300, 1, 6, 6, 205400],
    ],
}

_HISTORY_VALUES = {}
for _hours_ago, _unit in [(6, 132000.0), (5, 128000.0), (4, 121000.0), (3, 118000.0), (2, 126000.0), (1, 123400.0)]:
    _HISTORY_VALUES[str(HOUR - _hours_ago * 3600)] = [
        [12345, _unit, _unit, 1, 12, 12, _unit * 12, 0.0, 0.0, 5, NOW - _hours_ago * 3600]
    ]

# 真实结构：values 以「小时起始 Unix 秒」为键
HISTORY = {
    "market": MARKET_ID,
    "period": 3600,
    "window_start": HOUR - 23 * 3600,
    "columns": [
        "item_id",
        "minimum_unit_copper",
        "last_lowest_buyout_copper",
        "last_lowest_stack_quantity",
        "last_quantity",
        "last_auctions",
        "last_market_value_copper",
        "p25_sum",
        "median_sum",
        "samples",
        "last_observed_at",
    ],
    "values": _HISTORY_VALUES,
}


class FakeClient:
    api_key = "test-key"

    async def markets(self, max_age=300.0, force=False):
        return MARKETS

    async def snapshot(self, market_id, snapshot_id):
        return SNAPSHOT

    async def history_24h(self, market_id, max_age=1800.0, timeout=180.0):
        return HISTORY

    def traffic_today(self):
        return 3 * 1024 * 1024

    def cache_stats(self):
        return 1, 1

    def over_budget(self):
        return False

    async def close(self):
        pass


class FakeEvent:
    def __init__(self, text):
        self.message_str = text

    def get_sender_id(self):
        return "u1"

    def plain_result(self, text):
        return text


class NonAdminEvent(FakeEvent):
    def is_admin(self):
        return False


async def run() -> None:
    main.COOLDOWN_SECONDS = 0
    plugin = main.WowMarketPlugin(Context(), {"api_key": "test-key"})
    plugin.client = FakeClient()
    plugin.items.names = {12345: "源质锭", 25: "破烂的皮甲", 13510: "泰坦合剂"}
    plugin.items._by_name = {"源质锭": [12345], "破烂的皮甲": [25], "泰坦合剂": [13510]}

    # 走势还没载入时：照样能查价，只是没有折线
    first = [out async for out in plugin.cmd_market(FakeEvent("/wow市场 源质锭"))][0]
    assert "12金34银" in first, first
    assert "24h" in first and ("首次加载" in first or "低 " in first or "▁" in first), first
    assert "采样" in first and "分钟前" in first, first
    print("\n--- 首次查询（走势未载入） ---")
    print(first)

    # 后台载入走势后再查
    await plugin._load_series(MARKET_ID)
    price = [out async for out in plugin.cmd_market(FakeEvent("/wow市场 源质锭"))][0]
    assert "12金34银" in price, price
    assert any(ch in price for ch in "▁▂▃▄▅▆▇█") or "24h       低" in price, price
    assert "数据来源：咕咕交易所" in price, price
    print("\n--- 走势载入后 ---")
    print(price)

    cases = {
        "/wow市场 12345": "cmd_market",
        "/wow市场 25": "cmd_market",
        "/wow市场 状态": "cmd_market",
        "/wow市场 不存在的玩意": "cmd_market",
        "/wow市场": "cmd_market",
    }
    for text, handler in cases.items():
        outputs = [out async for out in getattr(plugin, handler)(FakeEvent(text))]
        assert outputs, f"{text} 没有任何输出"
        print(f"\n--- {text} ---")
        for out in outputs:
            print(out)

    # 状态指令谁都能用，但绝不能把密钥回显出去
    status = [out async for out in plugin.cmd_market(NonAdminEvent("/wow市场 状态"))][0]
    assert "运行状态" in status and "今日流量" in status, status
    for text in (price, status):
        assert "test-key" not in text, text

    # 快照更新失败时应当回退到上一份缓存，而不是抛错误码
    class BrokenClient(FakeClient):
        async def markets(self, max_age=300.0, force=False):
            market = dict(MARKETS["markets"][0])
            market["snapshot_id"] = 27363  # 编号变了，逼它去下载
            return {"markets": [market]}

        async def snapshot(self, market_id, snapshot_id):
            raise main.ApiError(503, "HTTP 503")

    plugin.client = BrokenClient()
    fallback = [out async for out in plugin.cmd_market(FakeEvent("/wow市场 源质锭"))][0]
    assert "12金34银" in fallback, fallback
    assert "本地缓存" in fallback, fallback
    print("\n--- 快照更新失败 ---")
    print(fallback)

    # 同名不同 ID：应当自动挑当前市场真在售的那个，而不是让用户选
    plugin.items.names[99999] = "源质锭"
    plugin.items._by_name["源质锭"] = [99999, 12345]
    picked = [out async for out in plugin.cmd_market(FakeEvent("/wow市场 源质锭"))][0]
    assert "12345" in picked and "12金34银" in picked, picked
    print("\n--- 同名多 ID 自动挑在售 ---")
    print(picked)

    # 带上图片时的文案：不再重复画文字折线，只留统计值
    from market_data import render_quote, parse_snapshot

    view = parse_snapshot(SNAPSHOT)
    text_with_image = render_quote(
        "源质锭", 12345, view["items"][12345], "国服 PvP · 联盟",
        {"avg": 124700.0, "min": 118000.0, "max": 132000.0, "change": -6.5,
         "points": 6, "last_at": 0},
        has_image=True, scanned_at=view["meta"].get("scanned_at"),
    )
    assert "24h       低" in text_with_image, text_with_image
    assert "▁" not in text_with_image and "█" not in text_with_image, text_with_image
    print("\n--- 带折线图时的文案 ---")
    print(text_with_image)

    # 模糊匹配：群里真实案例——只打「屠龙纲要」，要能命中完整名字
    from item_index import ItemIndex

    real = ItemIndex(ROOT / "items.csv", default_path=ROOT / "items_default.csv")
    loose = real.resolve("屠龙纲要")
    assert loose and loose[0][0] == 18401, loose
    assert any(i == 18401 for i, _, _ in real.resolve("屠龙")), "屠龙 候选里漏了 18401"
    assert real.resolve("泰坦合剂")[0][0] == 13510
    print("\n--- 模糊匹配 ---")
    for q in ("屠龙纲要", "屠龙", "火抗"):
        print(q, "->", [(i, n) for i, n, _ in real.resolve(q)][:3])

    print("\nOK：解析、折线、指令分发、失败降级都正常")


if __name__ == "__main__":
    asyncio.run(run())
