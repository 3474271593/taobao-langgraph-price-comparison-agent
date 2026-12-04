"""用 Pillow 在 Playwright 截图上绘制编号标记，供视觉模型引用。

画框时将 CSS 像素乘以设备像素倍率，避免高分屏上框与元素错位。
虚线能区分部分重叠的轮廓。带描边和底色的编号在复杂背景上也可读。
绘制发生在截图副本上，不影响网页当前 DOM。
"""
from __future__ import annotations

import base64
from io import BytesIO
from typing import Iterable

from PIL import Image, ImageDraw, ImageFont

from .dom import Element


# 按 HTML 标签分配 RGB 配色。边框和编号底色帮助视觉模型区分链接、按钮和输入框。
_PALETTE: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    "a":        ((46, 134, 193), (33, 97,  140)),
    "button":   ((39, 174, 96),  (24, 106, 59)),
    "input":    ((230, 126, 34), (175, 96,  26)),
    "textarea": ((230, 126, 34), (175, 96,  26)),
    "select":   ((155, 89, 182), (113, 65,  133)),
    "label":    ((46, 134, 193), (33, 97,  140)),
}
_DEFAULT = ((192, 57, 43), (146, 43, 33))   # 未知标签使用红色


def _font(size: int) -> ImageFont.ImageFont:
    # 按顺序尝试平台字体。候选都不可用时使用 Pillow 默认字体。
    for path in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except (OSError, IOError):
            continue
    return ImageFont.load_default()


def _draw_dashed_rect(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    color: tuple[int, int, int],
    width: int = 2,
    dash: int = 8,
    gap: int = 5,
) -> None:
    x1, y1, x2, y2 = box
    # 沿每条边分段画线，虚线长度和间隔由参数控制。
    def seg(p0, p1):
        ax, ay = p0
        bx, by = p1
        dx, dy = bx - ax, by - ay
        length = (dx ** 2 + dy ** 2) ** 0.5
        if length == 0:
            return
        ux, uy = dx / length, dy / length
        n = 0
        cursor = 0.0
        while cursor < length:
            stop = min(cursor + dash, length)
            sx, sy = ax + ux * cursor, ay + uy * cursor
            ex, ey = ax + ux * stop,   ay + uy * stop
            draw.line([(sx, sy), (ex, ey)], fill=color, width=width)
            cursor = stop + gap
            n += 1
    seg((x1, y1), (x2, y1))
    seg((x2, y1), (x2, y2))
    seg((x2, y2), (x1, y2))
    seg((x1, y2), (x1, y1))


def annotate(
    screenshot_png: bytes,
    elements: Iterable[Element],
    dpr: float,
) -> bytes:
    """在交互元素对应位置画出虚线框和编号，返回新的 PNG 字节。"""
    img = Image.open(BytesIO(screenshot_png)).convert("RGB")
    draw = ImageDraw.Draw(img, "RGBA")
    font = _font(max(12, int(14 * dpr)))

    for el in elements:
        border, badge = _PALETTE.get(el.tag, _DEFAULT)
        # 把浏览器的 CSS 坐标换算成截图像素坐标。
        x1 = int(el.x * dpr)
        y1 = int(el.y * dpr)
        x2 = int((el.x + el.w) * dpr)
        y2 = int((el.y + el.h) * dpr)
        # 将矩形边界限制在截图范围内。
        W, H = img.size
        x1 = max(0, min(W - 1, x1))
        y1 = max(0, min(H - 1, y1))
        x2 = max(0, min(W - 1, x2))
        y2 = max(0, min(H - 1, y2))
        _draw_dashed_rect(draw, (x1, y1, x2, y2), border, width=2)

        # 编号贴在边框左上，尽量显示在框上方。
        label = str(el.id)
        try:
            tw, th = draw.textbbox((0, 0), label, font=font)[2:]
        except AttributeError:
            tw, th = font.getsize(label)  # 兼容旧版 Pillow
        pad = 3
        bw, bh = tw + 2 * pad, th + 2 * pad
        bx1, by1 = x1, max(0, y1 - bh)
        bx2, by2 = bx1 + bw, by1 + bh
        draw.rectangle((bx1, by1, bx2, by2), fill=badge + (235,))
        draw.rectangle((bx1, by1, bx2, by2), outline=(255, 255, 255, 255), width=1)
        draw.text((bx1 + pad, by1 + pad - 1), label, fill=(255, 255, 255), font=font)

    # 在内存中保存标注图，便于作为模型输入或调试产物。
    out = BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def to_data_url(png_bytes: bytes) -> str:
    # 把 PNG 封装成模型多模态消息可接受的数据 URL。
    return f"data:image/png;base64,{base64.b64encode(png_bytes).decode()}"
