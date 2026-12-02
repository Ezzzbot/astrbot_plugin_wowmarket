"""咕咕交易所（guguah.com）开放行情 API 客户端。

个人免费版配额（官方文档 2026-12）：
  - 每分钟 12 次请求、每日 256 MiB、2 路并发、1 项目 1 密钥
  - 只能访问最近一次有效扫描所在「地区 + 规则集」下的 部落 / 联盟 / 中立 三个市场
  - 24 小时内必须有一次有效扫描被收录，否则密钥失效
  - 使用数据须标注「数据来源：咕咕交易所」

对应设计：
  1. 限流    滑动窗口 + 并发信号量，守住 12/min、2 路，避免 429。
  2. 缓存    市场清单带 ETag（304 不占正文流量）；快照按 snapshot_id 落盘，
             “同一市场同一编号内容固定” —— 编号没变就一个字节都不用下。
  3. 降级    刷新失败时沿用本地缓存，服务器 503 也不至于让机器人哑掉。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

try:
    # 必须用 AstrBot 自己的 logger：它的 plugin_tag 过滤器只挂在自家 logger 上，
    # 自建 logging.getLogger(...) 会让记录缺少 plugin_tag，格式化直接抛异常。
    from astrbot.api import logger
except ImportError:  # 离线自检时没有 astrbot
    import logging

    logger = logging.getLogger("wowmarket")

BASE_URL = "https://www.guguah.com/open/v1"


class ApiError(Exception):
    """统一异常封装。status 为 None 表示网络层错误（超时、连接失败）。"""

    def __init__(self, status: int | None, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after

    def friendly(self) -> str:
        """给群友看的提示语，不暴露内部细节。"""
        if self.status is None:
            return "连不上咕咕服务器，稍后再试。"
        if self.status == 401:
            return "密钥无效或已过期，请重新申请后更新插件配置里的 api_key。"
        if self.status == 404:
            return "市场或快照不存在，发 /市场 重新获取清单试试。"
        if self.status == 429:
            return f"触发频率限制，约 {int(self.retry_after or 60)} 秒后再试。"
        if self.status in (500, 502, 503, 504):
            return "咕咕服务器暂时不可用，稍后再试。"
        return f"接口返回异常（HTTP {self.status}）。"


@dataclass
class _Resp:
    status: int
    data: Any
    etag: str | None
    size: int


class _RateLimiter:
    """滑动窗口限流：任意 60 秒内最多 max_calls 次。"""

    def __init__(self, max_calls: int, period: float = 60.0):
        self.max_calls = max(1, max_calls)
        self.period = period
        self._calls: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                while self._calls and now - self._calls[0] >= self.period:
                    self._calls.popleft()
                if len(self._calls) < self.max_calls:
                    self._calls.append(now)
                    return
                wait = self.period - (now - self._calls[0]) + 0.05
            logger.debug("已达每分钟请求上限，等待 %.1fs", wait)
            await asyncio.sleep(wait)


def _safe(name: Any) -> str:
    return re.sub(r"[^0-9A-Za-z_.-]+", "_", str(name))[:64]


class GuGuClient:
    def __init__(
        self,
        api_key: str,
        cache_dir: Path,
        *,
        per_minute: int = 10,
        concurrency: int = 2,
        timeout: float = 20.0,
        daily_budget_bytes: int = 200 * 1024 * 1024,
    ):
        self.api_key = (api_key or "").strip()
        self.cache_dir = Path(cache_dir)
        (self.cache_dir / "snapshots").mkdir(parents=True, exist_ok=True)
        (self.cache_dir / "history").mkdir(parents=True, exist_ok=True)

        self._limiter = _RateLimiter(per_minute)
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None
        self._locks: dict[str, asyncio.Lock] = {}

        self._markets: dict | None = None
        self._markets_etag: str | None = None
        self._markets_expire: float = 0.0
        self._history_etag: dict[str, str] = {}

        self._traffic = 0
        self._traffic_day = ""
        self._budget = max(1, int(daily_budget_bytes))

        self._load_local_markets()

    # ---------- 基础设施 ----------

    def __repr__(self) -> str:
        """密钥不参与任何字符串化，防止对象被整体打进日志。"""
        return f"<GuGuClient key={'已配置' if self.api_key else '未配置'}>"

    def _lock(self, key: str) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    def _count_traffic(self, size: int) -> None:
        day = time.strftime("%Y-%m-%d", time.localtime())
        if day != self._traffic_day:
            self._traffic_day = day
            self._traffic = 0
        self._traffic += size
        if self._traffic > self._budget * 0.8:
            logger.warning(
                "今日流量已用 %.1f MiB（自设上限 %.0f MiB，官方 256 MiB）",
                self._traffic / 1048576,
                self._budget / 1048576,
            )

    def traffic_today(self) -> int:
        day = time.strftime("%Y-%m-%d", time.localtime())
        return self._traffic if day == self._traffic_day else 0

    def over_budget(self) -> bool:
        """流量逼近上限时停掉大文件下载，让上层回退到缓存。"""
        return self.traffic_today() >= self._budget

    def cache_stats(self) -> tuple[int, int]:
        snapshots = len(list((self.cache_dir / "snapshots").glob("*.json")))
        history = len(list((self.cache_dir / "history").glob("*.json")))
        return snapshots, history

    def _read_json(self, path: Path) -> Any:
        try:
            with path.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None

    def _write_json(self, rel: str, data: Any) -> None:
        path = self.cache_dir / rel
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            tmp.replace(path)
        except OSError as exc:
            logger.warning("写缓存失败 %s：%s", rel, exc)

    def _load_local_markets(self) -> None:
        cached = self._read_json(self.cache_dir / "markets.json") or {}
        if isinstance(cached.get("payload"), dict):
            self._markets = cached["payload"]
            self._markets_etag = cached.get("etag")
            logger.debug("已载入本地市场清单缓存")

    # ---------- HTTP ----------

    def _status_error(self, status: int, retry_after: str | None) -> ApiError:
        ra: float | None = None
        if retry_after:
            try:
                ra = float(retry_after)
            except ValueError:
                ra = None
        return ApiError(status, f"HTTP {status}", ra)

    async def _request(self, path: str, etag: str | None = None, timeout: float | None = None) -> _Resp:
        if not self.api_key:
            raise ApiError(401, "未配置 api_key")

        headers = {"Authorization": f"Bearer {self.api_key}"}
        if etag:
            headers["If-None-Match"] = etag

        await self._limiter.acquire()
        session = await self._sess()
        kwargs = {"headers": headers}
        if timeout:
            kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout)
        try:
            async with self._sem:
                async with session.get(f"{BASE_URL}{path}", **kwargs) as resp:
                    if resp.status == 304:
                        return _Resp(304, None, etag, 0)
                    raw = await resp.read()
                    # 官方按 gzip 压缩后的正文计流量，这里优先取 Content-Length
                    try:
                        size = int(resp.headers.get("Content-Length") or len(raw))
                    except (TypeError, ValueError):
                        size = len(raw)
                    self._count_traffic(size)
                    if resp.status == 200:
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError as exc:
                            raise ApiError(200, f"返回内容不是 JSON：{exc}") from exc
                        return _Resp(200, data, resp.headers.get("ETag"), size)
                    raise self._status_error(resp.status, resp.headers.get("Retry-After"))
        except ApiError:
            raise
        except asyncio.TimeoutError as exc:
            raise ApiError(None, "请求超时") from exc
        except aiohttp.ClientError as exc:
            raise ApiError(None, f"网络错误：{exc}") from exc

    async def _get_json(
        self,
        path: str,
        etag: str | None = None,
        attempts: int = 3,
        timeout: float | None = None,
    ) -> _Resp:
        """只对网络错误和 5xx 做退避重试；429 直接抛给上层回话。"""
        delay = 1.0
        last: ApiError | None = None
        for i in range(attempts):
            try:
                return await self._request(path, etag=etag, timeout=timeout)
            except ApiError as exc:
                retryable = exc.status is None or (exc.status or 0) >= 500
                if retryable and i + 1 < attempts:
                    last = exc
                    await asyncio.sleep(delay)
                    delay *= 2
                    continue
                raise
        raise last or ApiError(None, "请求失败")

    # ---------- 业务接口 ----------

    async def markets(self, max_age: float = 300.0, force: bool = False) -> dict:
        """市场清单。300 秒 TTL + ETag，官方也建议 5 分钟查一次。"""
        if not force and self._markets and time.monotonic() < self._markets_expire:
            return self._markets

        async with self._lock("markets"):
            if not force and self._markets and time.monotonic() < self._markets_expire:
                return self._markets
            try:
                resp = await self._get_json("/markets", etag=None if force else self._markets_etag)
            except ApiError as exc:
                if self._markets:
                    logger.warning("刷新市场清单失败（%s），沿用本地缓存", exc.message)
                    self._markets_expire = time.monotonic() + 60
                    return self._markets
                raise

            if resp.status == 304 and self._markets:
                payload = self._markets
            else:
                payload = resp.data if isinstance(resp.data, dict) else {}
                self._markets_etag = resp.etag
                self._write_json("markets.json", {"payload": payload, "etag": resp.etag, "fetched_at": time.time()})

            self._markets = payload
            self._markets_expire = time.monotonic() + max_age
            return payload

    async def snapshot(self, market_id: str, snapshot_id: Any) -> dict:
        """下载并缓存某个市场的完整快照。同一 snapshot_id 内容固定，可永久复用。"""
        fname = f"snapshots/{_safe(market_id)}-{_safe(snapshot_id)}.json"
        async with self._lock(f"snap:{market_id}"):
            path = self.cache_dir / fname
            if path.exists():
                cached = self._read_json(path)
                if isinstance(cached, dict) and cached:
                    return cached

            if self.over_budget():
                raise ApiError(None, "今日流量已达自设上限，暂停下载快照")

            resp = await self._get_json(f"/markets/{quote(str(market_id), safe='')}/snapshots/{snapshot_id}")
            data = resp.data if isinstance(resp.data, dict) else {}
            self._write_json(fname, data)
            self._prune_snapshots(_safe(market_id), keep=f"{_safe(market_id)}-{_safe(snapshot_id)}.json")
            return data

    def _prune_snapshots(self, market_key: str, keep: str) -> None:
        folder = self.cache_dir / "snapshots"
        try:
            for path in folder.glob(f"{market_key}-*.json"):
                if path.name != keep:
                    path.unlink(missing_ok=True)
        except OSError:
            pass

    async def history_24h(
        self,
        market_id: str,
        max_age: float = 1800.0,
        timeout: float = 180.0,
    ) -> dict:
        """最近 24 小时的小时桶（个人版最高只能拿到这个粒度）。

        实测这个文件 3.6 MiB / 生成约 40-50 秒，所以超时给到 180 秒，
        并且只重试一次——重试成本太高，宁可这轮空着。
        """
        fname = f"history/{_safe(market_id)}-24h.json"
        path = self.cache_dir / fname

        async with self._lock(f"hist:{market_id}"):
            if path.exists():
                cached = self._read_json(path) or {}
                if time.time() - float(cached.get("fetched_at") or 0) < max_age:
                    return cached.get("payload") or {}

            if self.over_budget():
                raise ApiError(None, "今日流量已达自设上限，暂停下载历史")

            etag = self._history_etag.get(market_id)
            resp = await self._get_json(
                f"/markets/{quote(str(market_id), safe='')}/history/full-24h",
                etag=etag,
                attempts=2,
                timeout=timeout,
            )
            if resp.status == 304:
                cached = self._read_json(path) or {}
                cached["fetched_at"] = time.time()
                self._write_json(fname, cached)
                return cached.get("payload") or {}

            payload = resp.data if isinstance(resp.data, dict) else {}
            self._history_etag[market_id] = resp.etag
            self._write_json(fname, {"payload": payload, "fetched_at": time.time()})
            return payload

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None
