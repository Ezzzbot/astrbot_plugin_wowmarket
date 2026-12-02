"""物品名 → item_id 的本地索引。

开放 API 只给 item_id，不给物品名，所以名字必须自己维护一份。
支持三种文件（放在插件目录下，文件名在配置 item_db_path 指定）：

  items.json   {"12345": "源质锭"}                     或
               [{"id": 12345, "name": "源质锭"}, ...]  或
               {"items": [...]}
  items.csv    12345,源质锭         （也接受 \t 分隔、带表头）
  aliases.json {"源质锭": ["源质", "源质矿"]}  —— 别名，可选

命名来源建议用客户端数据导出（Item 表的 ID 与中文名），
或逐个手工补录你群里最常问的那几十种材料。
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
    def __init__(self, path: Path, alias_path: Path | None = None):
        self.path = Path(path)
        self.alias_path = Path(alias_path) if alias_path else self.path.with_name("aliases.json")
        self.names: dict[int, str] = {}
        self._by_name: dict[str, int] = {}
        self._aliases: dict[str, str] = {}
        self._mtime: float = 0.0
        self.load()

    def _stat_mtime(self) -> float:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0

    def maybe_reload(self) -> bool:
        """文件被改过就自动重载，省掉一个「导入」指令。"""
        mtime = self._stat_mtime()
        if mtime and mtime != self._mtime:
            logger.info("检测到 %s 变更，重新载入物品索引", self.path.name)
            self.load()
            return True
        return False

    # ---------- 载入 ----------

    def load(self) -> int:
        self.names.clear()
        self._by_name.clear()
        self._mtime = self._stat_mtime()

        raw = self._read_items()
        for key, name in raw:
            try:
                item_id = int(key)
            except (TypeError, ValueError):
                continue
            name = str(name or "").strip()
            if not name:
                continue
            self.names[item_id] = name
            norm = normalize(name)
            if norm and norm not in self._by_name:
                self._by_name[norm] = item_id

        self._load_aliases()
        # 插件构造阶段不打 INFO：此时 AstrBot 的日志上下文可能还没就绪
        if self.names:
            logger.debug("物品索引载入 %d 条（%s）", len(self.names), self.path.name)
        else:
            logger.debug("没有可用物品索引：%s 不存在或为空，只能按 ID 查价", self.path)
        return len(self.names)

    def _read_items(self) -> list[tuple[Any, Any]]:
        if not self.path.exists():
            return []
        try:
            if self.path.suffix.lower() == ".csv":
                return self._read_csv()
            with self.path.open("r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("读取物品索引失败：%s", exc)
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

    def _read_csv(self) -> list[tuple[Any, Any]]:
        pairs: list[tuple[Any, Any]] = []
        with self.path.open("r", encoding="utf-8-sig", newline="") as fh:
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

    def resolve(self, query: str, limit: int = 5) -> list[tuple[int, str, str]]:
        """返回 [(item_id, 名称, 命中方式)]，命中方式用于在回复里提示歧义。"""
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
        if key in self._by_name:
            item_id = self._by_name[key]
            return [(item_id, self.names[item_id], "exact")]

        if not self._by_name:
            return []

        hits: list[tuple[int, str, str]] = []
        seen: set[int] = set()
        for norm, item_id in self._by_name.items():
            if key in norm and item_id not in seen:
                seen.add(item_id)
                hits.append((item_id, self.names[item_id], "fuzzy"))
                if len(hits) >= limit:
                    break
        return hits
