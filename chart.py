"""24 小时最低单价折线图。

用 Pillow 画一张卡片式 PNG，比一行方块字符清楚得多。Pillow 是 AstrBot 的
自带依赖；万一环境里没有，或者找不到中文字体，就返回 None，由调用方退回
原来的文字折线，不影响查价。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Sequence

try:  # AstrBot 必定带 Pillow，独立部署时可能没有
    from PIL import Image, ImageDraw, ImageFont

    _HAS_PIL = True
except Exception:  # pragma: no cover - 只在不装 Pillow 的环境触发
    _HAS_PIL = False

# 随插件带的思源黑体子集（GB2312 覆盖，1.4 MB），保证任何机器上中文都能显示，
# 不用指望服务器装了 fonts-noto-cjk。许可见 assets/OFL.txt。
_BUNDLED_FONT = Path(__file__).resolve().parent / "assets" / "NotoSansSC-subset.otf"

try:
    from .market_data import fmt_money  # type: ignore
except ImportError:
    try:
        from market_data import fmt_money
    except ImportError:  # 极端情况：单独跑这个文件
        def fmt_money(copper: float) -> str:
            gold, rest = divmod(int(round(copper or 0)), 10000)
            silver, copper = divmod(rest, 100)
            parts = []
            if gold:
                parts.append(f"{gold}金")
            if silver or gold:
                parts.append(f"{silver}银")
            if copper or not parts:
                parts.append(f"{copper}铜")
            return "".join(parts)

# 常见中文字体，按优先级找；内置那份排第一，其余是系统字体兜底
_CJK_FONTS = (
    str(_BUNDLED_FONT),
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
)

_FONT_GLOBS = (
    "/usr/share/fonts/**/*CJK*",
    "/usr/share/fonts/**/*wqy*",
    "/usr/share/fonts/**/DroidSansFallback*",
    "/usr/share/fonts/**/NotoSansSC*",
)

# 卡片尺寸与配色（1x 坐标，绘制时按 _S 放大再缩回来，边缘更干净）
_S = 2
_W, _H = 880, 400
_BG = (23, 27, 34)
_BORDER = (44, 50, 62)
_GRID = (37, 43, 53)
_TEXT = (233, 237, 245)
_MUTED = (139, 149, 164)
_GOLD = (242, 193, 78)
_FILL = (242, 193, 78, 34)

_font_path_cache: dict[str, str | None] = {}


def _find_cjk_font() -> str | None:
    """找一个能显示中文的字体文件，找不到就返回 None（改走纯英文标签）。"""
    if "path" in _font_path_cache:
        return _font_path_cache["path"]
    found: str | None = None
    for candidate in _CJK_FONTS:
        if Path(candidate).exists():
            found = candidate
            break
    if not found:
        for pattern in _FONT_GLOBS:
            for hit in sorted(Path("/").glob(pattern.lstrip("/"))):
                if hit.suffix.lower() in (".ttf", ".ttc", ".otf"):
                    found = str(hit)
                    break
            if found:
                break
    _font_path_cache["path"] = found
    return found


def _font(size: int, bold: bool = False) -> "ImageFont.ImageFont":
    path = _find_cjk_font()
    px = max(8, int(size * _S))
    if path:
        try:
            index = 1 if bold and path.lower().endswith(".ttc") and "msyh" in path.lower() else 0
            return ImageFont.truetype(path, px, index=index)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=px)
    except TypeError:  # 老版本 Pillow 不认 size
        return ImageFont.load_default()


def _axis_money(copper: float, cjk: bool) -> str:
    copper = float(copper or 0)
    if cjk:
        if copper >= 10000:
            return f"{copper / 10000:.2f}金"
        return f"{copper / 100:.0f}银"
    if copper >= 10000:
        return f"{copper / 10000:.2f}g"
    return f"{copper / 100:.0f}s"


def _slots(series: Sequence[tuple[int, float]], hours: int, now: float) -> tuple[list[float | None], int]:
    """把 (小时, 单价) 铺成对齐到整点的长度 hours 的数组，缺失为 None。"""
    current_hour = int(now // 3600 * 3600)
    start = current_hour - 3600 * (hours - 1)
    lookup = {int(ts // 3600 * 3600): price for ts, price in series if price > 0}
    values: list[float | None] = [lookup.get(start + 3600 * i) for i in range(hours)]
    while len(values) > 1 and values[-1] is None:  # 当前小时还没采到，别留空白
        values.pop()
    return values, int(start)


def make_trend_chart(
    series: Sequence[tuple[int, float]] | None,
    *,
    name: str,
    item_id: int,
    market_label: str,
    out_dir: Path,
    units: int = 24,
    now: float | None = None,
) -> Path | None:
    """渲染 24 小时折线图，成功返回图片路径，失败返回 None。"""
    if not _HAS_PIL or not series:
        return None

    now = float(now or time.time())
    values, start = _slots(series, units, now)
    known = [v for v in values if v]
    if len(known) < 3:  # 点太少，画出来反而误导
        return None

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d%H", time.localtime(now))
    # 带个版本前缀：画法或字体改了，旧缓存自然失效，不会继续发老图
    target = out_dir / f"c2-{item_id}-{len(known)}-{stamp}.png"
    if target.exists() and target.stat().st_size > 0:
        return target

    cjk = _find_cjk_font() is not None
    img = Image.new("RGB", (_W * _S, _H * _S), _BG)
    draw = ImageDraw.Draw(img, "RGBA")

    # 卡片底色与描边
    draw.rounded_rectangle(
        (0, 0, _W * _S - 1, _H * _S - 1), radius=14 * _S, fill=_BG, outline=_BORDER, width=1 * _S
    )

    f_title = _font(22)
    f_sub = _font(13)
    f_axis = _font(12)
    f_value = _font(14)

    # 标题区
    title = name if cjk else f"Item #{item_id}"
    draw.text((24 * _S, 20 * _S), title, font=f_title, fill=_TEXT)
    subtitle = f"{market_label} · 24 小时最低单价" if cjk else "24h lowest unit price"
    draw.text((24 * _S, 54 * _S), subtitle, font=f_sub, fill=_MUTED)

    left, right, top, bottom = 92, _W - 28, 88, _H - 46
    plot_w, plot_h = right - left, bottom - top

    low, high = min(known), max(known)
    if high <= low:
        high = low * 1.05 + 1
        low = max(0.0, low * 0.95)
    pad = (high - low) * 0.12
    y_low, y_high = low - pad, high + pad

    def px(i: int) -> float:
        n = max(1, len(values) - 1)
        return left + plot_w * (i / n)

    def py(v: float) -> float:
        span = (y_high - y_low) or 1
        return bottom - plot_h * ((v - y_low) / span)

    # 横向网格 + 价格刻度
    for step in range(4):
        ratio = step / 3
        y = bottom - plot_h * ratio
        value = y_low + (y_high - y_low) * ratio
        x = left
        while x < right:  # 手画虚线，PIL 没有 dash
            draw.line([(x * _S, y * _S), ((x + 5) * _S, y * _S)], fill=_GRID, width=1 * _S)
            x += 10
        label = _axis_money(value, cjk)
        tw = draw.textlength(label, font=f_axis)
        draw.text(((left - 12) * _S - tw, y * _S - 7 * _S), label, font=f_axis, fill=_MUTED)

    # 时间刻度：只在整 6 小时的格上标，避免挤成一团
    total = len(values)
    marks = [
        i
        for i in range(total)
        if int((now - (start + 3600 * i)) // 3600) % 6 == 0
    ]
    if not marks:
        marks = [0, total - 1]
    if total - 1 not in marks and (total - 1 - marks[-1]) > 1:
        marks.append(total - 1)
    for i in marks:
        x = px(i)
        hours_ago = int((now - (start + 3600 * i)) // 3600)
        if i == total - 1:
            label = "现在" if cjk else "now"
        else:
            label = f"{max(0, hours_ago)}h前" if cjk else f"-{max(0, hours_ago)}h"
        tw = draw.textlength(label, font=f_axis)
        draw.text((x * _S - tw / 2, (bottom + 12) * _S), label, font=f_axis, fill=_MUTED)

    # 折线 + 面积：中间断档就分段，别连成假的直线
    segments: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    for i, value in enumerate(values):
        if value is None:
            if current:
                segments.append(current)
                current = []
            continue
        current.append((px(i), py(value)))
    if current:
        segments.append(current)

    for seg in segments:
        if len(seg) >= 2:
            area = seg + [(seg[-1][0], bottom), (seg[0][0], bottom)]
            draw.polygon([(x * _S, y * _S) for x, y in area], fill=_FILL)

    for seg in segments:
        points = [(x * _S, y * _S) for x, y in seg]
        if len(points) >= 2:
            draw.line(points, fill=_GOLD, width=3 * _S, joint="curve")
        for point in points:
            draw.ellipse(
                (point[0] - 2 * _S, point[1] - 2 * _S, point[0] + 2 * _S, point[1] + 2 * _S),
                fill=_GOLD,
            )

    # 最后一个点标出来就行，价格放到右上角的胶囊里，免得压在线上
    last_idx = max(i for i, v in enumerate(values) if v)
    last_x, last_y = px(last_idx), py(values[last_idx] or 0)
    draw.ellipse(
        ((last_x - 6) * _S, (last_y - 6) * _S, (last_x + 6) * _S, (last_y + 6) * _S),
        fill=(255, 255, 255),
        outline=_GOLD,
        width=2 * _S,
    )

    last_value = values[last_idx] or 0
    badge_main = (
        f"最新 {fmt_money(last_value)}" if cjk else f"now {_axis_money(last_value, False)}"
    )
    first_value = next(v for v in values if v)
    delta = (last_value - first_value) / first_value * 100 if first_value else 0.0
    badge_sub = f"较 24h 前 {delta:+.1f}%" if cjk else f"{delta:+.1f}% vs 24h"

    w1 = draw.textlength(badge_main, font=f_value)
    w2 = draw.textlength(badge_sub, font=f_sub)
    pad = 12
    box_w = max(w1, w2) / _S + pad * 2
    box_h = 52
    bx1, by1 = right - box_w, top + 6
    draw.rounded_rectangle(
        (bx1 * _S, by1 * _S, (bx1 + box_w) * _S, (by1 + box_h) * _S),
        radius=9 * _S,
        fill=(30, 35, 44, 235),
        outline=(58, 65, 78),
        width=1 * _S,
    )
    draw.text(((bx1 + pad) * _S, (by1 + 7) * _S), badge_main, font=f_value, fill=_GOLD)
    draw.text(((bx1 + pad) * _S, (by1 + 29) * _S), badge_sub, font=f_sub, fill=_MUTED)

    img = img.resize((_W, _H), Image.LANCZOS)
    tmp = target.with_suffix(".tmp")
    img.save(tmp, format="PNG", optimize=True)
    tmp.replace(target)

    _prune(out_dir)
    return target


def _prune(out_dir: Path, keep: int = 240) -> None:
    """图会越攒越多，按修改时间只留最近的若干张。"""
    try:
        files = sorted(out_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for stale in files[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass
