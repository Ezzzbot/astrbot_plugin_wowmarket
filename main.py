"""魔兽世界无限 · 拍卖行行情查询（数据来源：咕咕交易所）。

只有两个用法：
  /wow市场 源质锭    价格 + 24 小时折线
  /wow市场 状态      密钥、快照新鲜度、缓存与流量

架构上只有一件事要记住：**能不打接口就不打**。
实测（2026-12）：清单 0.9 KiB、快照 79 KiB（gzip）、24 小时历史 3.6 MiB 且要
40-50 秒生成。所以清单走 5 分钟 TTL + ETag，快照按 snapshot_id 落盘，
历史只在后台每 6 小时载入一次，绝不挂在查询链路上。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

try:  # AstrBot >= 4.x
    from astrbot.api import AstrBotConfig  # noqa: F401
except ImportError:  # 兼容旧版
    AstrBotConfig = dict  # type: ignore

try:
    from astrbot.api.message_components import Image, Plain
except ImportError:  # 离线自检 / 老版本没有这个模块
    Image = Plain = None  # type: ignore

try:
    from .chart import make_trend_chart
    from .guguah_api import ApiError, GuGuClient
    from .item_index import ItemIndex
    from .market_data import (
        FACTION_TEXT,
        STATUS_TEXT,
        fmt_stamp,
        market_list,
        parse_history,
        parse_snapshot,
        render_quote,
        sparkline,
        trend_of,
    )
except ImportError:  # 插件被当普通模块加载时
    from chart import make_trend_chart
    from guguah_api import ApiError, GuGuClient
    from item_index import ItemIndex
    from market_data import (
        FACTION_TEXT,
        STATUS_TEXT,
        fmt_stamp,
        market_list,
        parse_history,
        parse_snapshot,
        render_quote,
        sparkline,
        trend_of,
    )

PLUGIN_DIR = Path(__file__).resolve().parent

# ---------------- 内部参数 ----------------
# 不放进 _conf_schema.json，避免把一堆可调项暴露给使用者。
PER_MINUTE = 10                              # 官方上限 12 次/分钟，留余量
CONCURRENCY = 2                              # 官方上限 2 路
CACHE_DIR = "cache"
CHART_DIR = "charts"                         # 折线图落在 cache/charts，240 张自动清
ITEM_DB = "items.csv"                        # 用户自己补录 / 纠正，可不存在
ITEM_DB_DEFAULT = "items_default.csv"        # 随插件分发的全量名表，2.2 万条
COOLDOWN_SECONDS = 3                         # 同一用户查价冷却
WARMUP = True                                # 后台预热，群友查询时零请求
WARMUP_INTERVAL = 300                        # 官方建议 5 分钟查一次清单
MARKET_SELECTOR = ""                         # 留空自动选最新可用市场
DAILY_BUDGET_BYTES = 200 * 1024 * 1024       # 官方 256 MiB，自己先卡在 200 MiB
HISTORY_TTL = 6 * 3600                       # 历史 3.6 MiB/份，6 小时刷一次足够

HELP_TEXT = """魔兽行情查询（数据来源：咕咕交易所）

/wow市场 源质锭    最低价、库存、24 小时折线
/wow市场 12345     只记得物品 ID 也可以
/wow市场 状态      密钥、快照新鲜度、缓存与今日流量"""


def _api_key(config) -> str:
    """插件配置里只暴露一个 api_key，其余参数都在本文件顶部。"""
    if not config:
        return ""
    try:
        return str(config.get("api_key") or "").strip()
    except Exception:
        return ""


def market_title(market: dict) -> str:
    """官方 label 已经是「国服 PvP · 部落」这种可读形式，直接用。"""
    label = market.get("label")
    if label:
        return str(label)
    faction = FACTION_TEXT.get(str(market.get("faction")), str(market.get("faction") or ""))
    parts = [str(x) for x in (market.get("region"), market.get("ruleset"), faction) if x]
    return " ".join(parts) or str(market.get("market") or "未知市场")


def _arg_after(text: str, words: tuple[str, ...]) -> str:
    """取出指令后面的参数。

    AstrBot 有的版本会把「/wow市场」留在 message_str 里，有的已经剥掉了，
    所以两种都要能吃下去。
    """
    text = (text or "").strip()
    while text and text[0] in "/!#！。":
        text = text[1:].lstrip()
    for word in words:
        if text.lower().startswith(word.lower()):
            return text[len(word):].strip()
    return text.strip()


@register("wowmarket", "Ezzzbot", "魔兽世界无限拍卖行行情查询（数据来源：咕咕交易所）", "v0.1.4")
class WowMarketPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config
        self.client = GuGuClient(
            _api_key(config),
            PLUGIN_DIR / CACHE_DIR,
            per_minute=PER_MINUTE,
            concurrency=CONCURRENCY,
            daily_budget_bytes=DAILY_BUDGET_BYTES,
        )
        self.items = ItemIndex(
            PLUGIN_DIR / ITEM_DB,
            default_path=PLUGIN_DIR / ITEM_DB_DEFAULT,
        )
        self._last_call: dict[str, float] = {}
        self._views: dict[tuple, dict] = {}
        self._last_view: dict[str, dict] = {}
        self._series: dict[str, dict[int, list[tuple[int, float]]]] = {}
        self._series_at: dict[str, float] = {}
        self._series_loading: set[str] = set()
        self._warm_task: asyncio.Task | None = None

    async def initialize(self):
        if not self.client.api_key:
            logger.warning("wowmarket 未配置 api_key，查价会提示补充密钥")
        else:
            logger.info("wowmarket 已就绪，物品索引 %d 条", len(self.items.names))
        if self.client.api_key and WARMUP:
            self._warm_task = asyncio.create_task(self._warm_loop())

    async def terminate(self):
        if self._warm_task:
            self._warm_task.cancel()
            self._warm_task = None
        await self.client.close()

    async def _warm_loop(self):
        while True:
            try:
                _title, _view, _stale, market, _offline = await self._market_view()
                market_id = market.get("market")
                if market_id and time.time() - self._series_at.get(market_id, 0) > HISTORY_TTL:
                    await self._load_series(market_id)  # 3.6 MiB / 40 秒，只在后台跑
            except asyncio.CancelledError:
                raise
            except ApiError as exc:
                logger.warning("后台预热失败：%s", exc.message)
            except Exception:
                logger.exception("后台预热异常")
            await asyncio.sleep(max(60, WARMUP_INTERVAL))

    # ---------------- 内部逻辑 ----------------

    def _cooldown(self, event: AstrMessageEvent) -> int:
        if COOLDOWN_SECONDS <= 0:
            return 0
        try:
            user = str(event.get_sender_id())
        except Exception:
            return 0
        now = time.monotonic()
        last = self._last_call.get(user, 0.0)
        if now - last < COOLDOWN_SECONDS:
            return int(COOLDOWN_SECONDS - (now - last)) + 1
        self._last_call[user] = now
        return 0

    async def _ensure_market(self) -> dict:
        markets = market_list(await self.client.markets())
        if not markets:
            raise ApiError(None, "市场清单为空")

        selector = MARKET_SELECTOR.strip()
        if selector:
            for market in markets:
                if selector in (str(market.get("market")), str(market.get("label"))):
                    return market
            for market in markets:
                haystack = "".join(
                    str(market.get(k) or "") for k in ("label", "market", "region", "ruleset", "faction")
                )
                if selector in haystack:
                    return market
            raise ApiError(None, f"配置的市场「{selector}」不在清单里")

        for market in markets:
            if market.get("snapshot_id") and market.get("status") in (None, "", "ready"):
                return market
        return markets[0]

    async def _market_view(self) -> tuple[str, dict, bool, dict, bool]:
        """返回 (市场名, 解析结果, 官方标记stale, 市场, 是否用了本地兜底缓存)。"""
        market = await self._ensure_market()
        market_id = market.get("market")
        snapshot_id = market.get("snapshot_id")
        status = market.get("status")

        if not snapshot_id:
            hint = STATUS_TEXT.get(str(status), status or "未知状态")
            raise ApiError(None, f"该市场当前没有可用快照（{hint}），稍后再试")

        key = (market_id, snapshot_id)
        view = self._views.get(key)
        if view is not None:
            return market_title(market), view, status == "stale", market, False

        try:
            payload = await self.client.snapshot(market_id, snapshot_id)
        except ApiError as exc:
            # 拿不到新快照时，宁可发旧数据并标注时间，也不回一句错误码
            fallback = self._last_view.get(market_id)
            if fallback is None:
                raise
            logger.warning("快照更新失败（%s），回退到本地缓存 %s", exc.message, fallback["sid"])
            return market_title(market), fallback["view"], status == "stale", market, True

        # 几千行报文，放线程里解析，别卡住事件循环
        view = await asyncio.to_thread(parse_snapshot, payload)
        self._views = {key: view}
        self._last_view[market_id] = {"key": key, "sid": snapshot_id, "view": view}
        logger.debug("快照 %s 载入 %d 个物品，列：%s", snapshot_id, len(view["items"]), payload.get("columns"))
        return market_title(market), view, status == "stale", market, False

    async def _load_series(self, market_id: str) -> None:
        """把 24 小时历史载入内存。慢且大，只在后台调。"""
        if market_id in self._series_loading:
            return
        self._series_loading.add(market_id)
        started = time.monotonic()
        try:
            payload = await self.client.history_24h(market_id, max_age=HISTORY_TTL)
            series = await asyncio.to_thread(parse_history, payload)
            if series:
                self._series[market_id] = series
                self._series_at[market_id] = time.time()
                logger.info(
                    "24h 走势载入：%d 个物品，耗时 %.1fs", len(series), time.monotonic() - started
                )
        except asyncio.CancelledError:
            raise
        except ApiError as exc:
            logger.warning("走势载入失败：%s", exc.message)
        except Exception:
            logger.exception("走势载入异常")
        finally:
            self._series_loading.discard(market_id)

    def _kick_series(self, market_id: str) -> None:
        """查询时发现没有走势数据，起个后台任务补，别让用户等 40 秒。"""
        if market_id in self._series or market_id in self._series_loading:
            return
        asyncio.create_task(self._load_series(market_id))

    async def _resolve_or_text(self, query: str) -> tuple[list[tuple[int, str, str]], str | None]:
        if not query:
            return [], "用法：/wow市场 源质锭，或者 /wow市场 12345"
        self.items.maybe_reload()
        hits = self.items.resolve(query)
        if hits:
            return hits, None
        text = (
            f"没找到「{query}」。\n"
            "· 名字要对得上游戏里的全名，例如 /wow市场 泰坦合剂\n"
            "· 只记得一部分也行，例如 /wow市场 泰坦\n"
            "· 或者直接给物品 ID，例如 /wow市场 13510"
        )
        return [], text

    def _ambiguous_text(
        self,
        query: str,
        hits: list[tuple[int, str, str]],
        total: int = 0,
        live: bool = False,
        show: int = 8,
    ) -> str:
        total = total or len(hits)
        head = (
            f"「{query}」在售的有 {total} 个，补全名字或直接用 ID："
            if live
            else f"「{query}」匹配到 {total} 个物品，补全名字或直接用 ID："
        )
        lines = [head]
        seen: set[str] = set()
        shown = 0
        for item_id, name, _ in hits:
            if name in seen:  # 同名的多个版本只列一次
                continue
            if shown >= show:
                break
            seen.add(name)
            lines.append(f"· {name}（{item_id}）")
            shown += 1
        if total > shown:
            lines.append(f"…… 共 {total} 个，多打两个字会准很多")
        return "\n".join(lines)

    @staticmethod
    def _reply(event: AstrMessageEvent, text: str, image_path: Path | None):
        """文字加折线图；图片发不出去就退回纯文字，别让一条查询报错。"""
        if not image_path or Image is None or Plain is None:
            return event.plain_result(text)
        try:
            return event.chain_result([Plain(text), Image.fromFileSystem(str(image_path))])
        except Exception:
            logger.debug("折线图发送失败，退回纯文字", exc_info=True)
            return event.plain_result(text)

    async def _status_text(self) -> str:
        lines = ["运行状态 · 魔兽行情"]
        lines.append(f"密钥      {'已配置' if self.client.api_key else '未配置'}")
        if not self.client.api_key:
            lines.append("在插件配置里填上 api_key 后重启即可。")
            return "\n".join(lines)

        market_id = ""
        try:
            market = await self._ensure_market()
            market_id = str(market.get("market") or "")
            title, view, _, _, offline = await self._market_view()
            meta = view["meta"]
            status = STATUS_TEXT.get(str(market.get("status")), market.get("status") or "未知")
            snapshot_id = meta.get("snapshot_id") or market.get("snapshot_id")
            lines.append(f"市场      {title} ｜ {status}")
            lines.append(f"快照      {snapshot_id} ｜ 采样 {fmt_stamp(meta.get('scanned_at'))}")
            if offline:
                lines.append("          （当前用的是本地缓存）")
        except ApiError as exc:
            lines.append(f"市场      取不到：{exc.friendly()}")

        loaded_at = self._series_at.get(market_id, 0)
        if loaded_at:
            lines.append(f"24h 走势  {fmt_stamp(int(loaded_at))} 载入")
        elif market_id in self._series_loading:
            lines.append("24h 走势  载入中（约需 40 秒）")
        else:
            lines.append("24h 走势  未载入")

        snapshots, history = self.client.cache_stats()
        lines.append(f"物品索引  {len(self.items.names):,} 条")
        lines.append(f"缓存      快照 {snapshots} 份 · 历史 {history} 份")
        lines.append(
            f"今日流量  {self.client.traffic_today() / 1048576:.1f} MiB"
            f" / {DAILY_BUDGET_BYTES / 1048576:.0f} MiB（官方上限 256 MiB）"
        )
        lines.append("数据来源：咕咕交易所")
        return "\n".join(lines)

    # ---------------- 唯一入口 ----------------

    @filter.command("wow市场", alias={"wow", "行情"})
    async def cmd_market(self, event: AstrMessageEvent):
        arg = _arg_after(event.message_str, ("wow市场", "wow", "行情"))

        if arg in ("", "帮助", "help", "?"):
            yield event.plain_result(HELP_TEXT)
            return

        if arg in ("状态", "status"):
            yield event.plain_result(await self._status_text())
            return

        if not self.client.api_key:
            yield event.plain_result("还没配置密钥：在插件配置里填 api_key（guguah.com 登录后免费申请个人版）。")
            return

        wait = self._cooldown(event)
        if wait:
            yield event.plain_result(f"慢一点，{wait} 秒后再查。")
            return

        hits, problem = await self._resolve_or_text(arg)
        if problem:
            yield event.plain_result(problem)
            return

        item_id, name, _ = hits[0]
        try:
            title, view, stale, market, offline = await self._market_view()
            # 同名不同 ID 很常见：优先选当前市场真的在售的那一个，选不出再问用户
            if len(hits) > 1:
                live = [h for h in hits if h[0] in view["items"]]
                if len(live) == 1:
                    item_id, name = live[0][0], live[0][1]
                else:
                    pool = live or hits
                    yield event.plain_result(
                        self._ambiguous_text(arg, pool, total=len(pool), live=bool(live))
                    )
                    return

            quote = view["items"].get(item_id)
            if not quote:
                yield event.plain_result(f"【{name}】在 {title} 当前没有挂单。")
                return

            market_id = str(market.get("market") or "")
            series_map = self._series.get(market_id)
            no_history = series_map is None
            if no_history:
                self._kick_series(market_id)  # 后台补，不阻塞这条回复
            series = series_map.get(item_id) if series_map else None
            trend = trend_of(series, quote["unit_price"]) if series else None
            ascii_chart = sparkline(series) if trend else None

            # 先试着画图，画不出来（没 Pillow / 没中文字体）就用文字折线兜底
            image_path = None
            if trend:
                try:
                    image_path = await asyncio.to_thread(
                        make_trend_chart,
                        series,
                        name=name,
                        item_id=item_id,
                        market_label=title,
                        out_dir=PLUGIN_DIR / CACHE_DIR / CHART_DIR,
                    )
                except Exception:
                    logger.debug("折线图渲染失败，回退文字折线", exc_info=True)
                    image_path = None

            text = render_quote(
                name,
                item_id,
                quote,
                title,
                trend,
                chart=None if image_path else ascii_chart,
                has_image=bool(image_path),
                scanned_at=view["meta"].get("scanned_at"),
                stale=stale,
                offline=offline,
                no_history=no_history,
            )
            yield self._reply(event, text, image_path)
        except ApiError as exc:
            yield event.plain_result(exc.friendly())
        except Exception as exc:  # 兜底，别让一条查询把插件打挂
            logger.exception("查价异常")
            yield event.plain_result(f"查价出错了：{exc}")
