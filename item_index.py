"""物品名 → item_id 的本地索引。

开放 API 只给 item_id，不给物品名，所以名字要自己带一份。

内置表 items_default.csv 随插件分发（《无限》客户端数据导出的 ID 与中文名），
用户在插件目录放的 items.json / items.csv 会覆盖同名 ID，方便自己补录或纠正。

  items.json   {"12345": "源质锭"}                     或
               [{"id": 12345, "name": "源质锭"}, ...]  或
               {"items": [...]}
  items.csv    12345,源质锭         （也接受 \t 分隔、带表头）
  aliases.json {"源质锭": ["源质", "源质矿"]}  —— 别名，可选

同名不同 ID 的情况很常见（不同版本的同名装备、任务奖励戒指等），
所以名字索引保留全部候选，由调用方结合当前快照挑在售的那一个。
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

try:
    # 用 AstrBot 的 logger，避免记录缺少 plugin_tag 导致格式化异常
    from astrbot.api import logger
except ImportError:  # 离线自检时没有 astrbot
    import logging

    logger = logging.getLogger("wowmarket")

_PUNCT = re.compile(r"[\s\-_·,，.。:：;；()（）\[\]【】'\"“”‘’/\\|]+")


def normalize(name: str) -> str:
    """归一化：去空格标点、全角转半角、转小写。"""
    text = str(name or "").strip()
    out = []
    for ch in text:
        code = ord(ch)
        if code == 0x3000:
            ch = " "
        elif 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        out.append(ch)
    return _PUNCT.sub("", "".join(out)).lower()


class ItemIndex:
    def __init__(
        self,
        path: Path,
        alias_path: Path | None = None,
        default_path: Path | None = None,
    ):
        self.path = Path(path)
        self.alias_path = Path(alias_path) if alias_path else self.path.with_name("aliases.json")
        self.default_path = Path(default_path) if default_path else self.path.with_name("items_default.csv")
        self.names: dict[int, str] = {}
        self._by_name: dict[str, list[int]] = {}
        self._aliases: dict[str, str] = {}
        self._mtime: tuple[float, float] = (0.0, 0.0)
        self.load()

    # ---------- 文件状态 ----------

    @staticmethod
    def _mtime_of(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def _stat_mtime(self) -> tuple[float, float]:
        return (self._mtime_of(self.default_path), self._mtime_of(self.path))

    def maybe_reload(self) -> bool:
        """任一文件被改过就自动重载，省掉一个「导入」指令。"""
        mtime = self._stat_mtime()
        if mtime != self._mtime and any(mtime):
            logger.debug("检测到物品索引文件变更，重新载入")
            self.load()
            return True
        return False

    # ---------- 载入 ----------

    def load(self) -> int:
        self.names.clear()
        self._mtime = self._stat_mtime()

        # 先内置表，再用户表：同 ID 以用户为准
        for source in (self.default_path, self.path):
            if source == self.path and source == self.default_path:
                continue  # 用户直接改内置表的情况，别读两遍
            for key, name in self._read_items(source):
                try:
                    item_id = int(key)
                except (TypeError, ValueError):
                    continue
                name = str(name or "").strip()
                if name:
                    self.names[item_id] = name

        self._by_name = {}
        for item_id, name in self.names.items():
            norm = normalize(name)
            if norm:
                self._by_name.setdefault(norm, []).append(item_id)

        self._load_aliases()
        # 插件构造阶段不打 INFO：此时 AstrBot 的日志上下文可能还没就绪
        if self.names:
            logger.debug("物品索引载入 %d 条（%s）", len(self.names), self.default_path.name)
        else:
            logger.debug("没有可用物品索引，只能按 ID 查价")
        return len(self.names)

    def _read_items(self, source: Path) -> list[tuple[Any, Any]]:
        if not source.exists():
            return []
        try:
            if source.suffix.lower() == ".csv":
                return self._read_csv(source)
            with source.open("r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取物品索引失败 %s：%s", source.name, exc)
            return []

        if isinstance(data, dict):
            if isinstance(data.get("items"), list):
                data = data["items"]
            else:
                return list(data.items())
        if isinstance(data, list):
            pairs = []
            for row in data:
                if isinstance(row, dict):
                    pairs.append((row.get("id") or row.get("item_id"), row.get("name") or row.get("名称")))
                elif isinstance(row, (list, tuple)) and len(row) >= 2:
                    pairs.append((row[0], row[1]))
            return pairs
        return []

    @staticmethod
    def _read_csv(source: Path) -> list[tuple[Any, Any]]:
        pairs: list[tuple[Any, Any]] = []
        with source.open("r", encoding="utf-8-sig", newline="") as fh:
            sample = fh.read(2048)
            fh.seek(0)
            dialect = csv.excel_tab if sample.count("\t") > sample.count(",") else csv.excel
            for row in csv.reader(fh, dialect):
                if len(row) < 2:
                    continue
                if not row[0].strip().isdigit():
                    continue  # 跳过表头 / 脏行
                pairs.append((row[0].strip(), row[1].strip()))
        return pairs

    def _load_aliases(self) -> None:
        self._aliases.clear()
        if not self.alias_path.exists():
            return
        try:
            with self.alias_path.open("r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取别名失败：%s", exc)
            return
        if not isinstance(data, dict):
            return
        for target, alias_list in data.items():
            if isinstance(alias_list, str):
                alias_list = [alias_list]
            if not isinstance(alias_list, list):
                continue
            for alias in alias_list:
                self._aliases[normalize(alias)] = normalize(target)

    # ---------- 查询 ----------

    def name_of(self, item_id: int) -> str:
        return self.names.get(item_id, f"物品 {item_id}")

    @staticmethod
    def _score(key: str, name: str) -> tuple[int, int, int] | None:
        """给候选名字打分，越小越靠前。

        0 名字以关键词开头  → 屠龙 / 屠龙者之盾
        1 关键词整段出现     → 屠龙 / 诺斯特罗的屠龙技术纲要
        2 关键词按顺序散落   → 屠龙纲要 / 诺斯特罗的屠龙技术纲要

        第三档专治「少打中间几个字」：群友记不住「诺斯特罗的屠龙技术纲要」，
        只会打「屠龙纲要」，光靠包含匹配永远命中不了。
        """
        if name.startswith(key):
            return (0, 0, len(name))
        at = name.find(key)
        if at >= 0:
            return (1, at, len(name))
        if len(key) < 2:
            return None
        # 子序列匹配：关键词的字按顺序出现即可，记录跨度有多散
        pos = -1
        first = -1
        for ch in key:
            pos = name.find(ch, pos + 1)
            if pos < 0:
                return None
            if first < 0:
                first = pos
        span = pos - first + 1
        return (2, span - len(key), len(name))

    def resolve(self, query: str, limit: int = 40) -> list[tuple[int, str, str]]:
        """返回 [(item_id, 名称, 命中方式)]；同一名字可能对应多个 ID。"""
        query = (query or "").strip()
        if not query:
            return []

        if query.isdigit():
            item_id = int(query)
            return [(item_id, self.name_of(item_id), "id")]

        key = normalize(query)
        if not key:
            return []

        key = self._aliases.get(key, key)
        ids = self._by_name.get(key)
        if ids:
            return [(i, self.names[i], "exact") for i in ids[:limit]]

        if not self._by_name:
            return []

        raw: list[tuple[tuple[int, int, int], int]] = []
        for norm, id_list in self._by_name.items():
            score = self._score(key, norm)
            if score is None:
                continue
            for item_id in id_list:
                raw.append((score, item_id))
        raw.sort()

        out: list[tuple[int, str, str]] = []
        seen: set[int] = set()
        for score, item_id in raw:
            if item_id in seen:
                continue
            seen.add(item_id)
            how = ("prefix", "contains", "loose")[score[0]]
            out.append((item_id, self.names[item_id], how))
            if len(out) >= limit:
                break
        return out
