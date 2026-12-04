"""供浏览器驱动使用的 DOM 元素枚举。

每轮在当前网页执行一段 JavaScript，收集可见交互元素及其 CSS 坐标。
编号是本轮的顺序号。DOM 或视口变化后，下一轮会重新计算。
结果用于生成模型可读的清单、在截图画框，以及定位浏览器动作。
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any

from playwright.async_api import Page


# 【改造点·元素识别规则】这段脚本决定哪些可见元素可供模型操作。
# 如目标站的搜索框或筛选器识别不到，核对候选选择器、名称来源和可见性过滤。
# 这里枚举的是可交互元素。商品字段的实际提取另见 cascade.py 和 extractor.py。
_ENUMERATE_JS = r"""
() => {
  const SELS = [
    'a[href]', 'button', 'input:not([type=hidden])', 'textarea', 'select',
    '[role=button]', '[role=link]', '[role=tab]', '[role=menuitem]',
    '[role=textbox]', '[role=searchbox]', '[role=combobox]', '[role=switch]',
    '[role=checkbox]', '[role=radio]', '[contenteditable=true]',
    '[contenteditable=""]', '[onclick]', 'label[for]', 'summary',
  ].join(', ');
  // SVG 图形可能继承父节点的指针样式。给外层按钮或链接编号即可。
  const SVG_PRIMITIVE = new Set([
    'path', 'rect', 'circle', 'ellipse', 'line', 'polyline', 'polygon',
    'g', 'use', 'symbol', 'defs', 'mask', 'pattern', 'svg', 'tspan', 'text',
  ]);

  const candidates = Array.from(document.querySelectorAll(SELS));
  // 补充指针形光标的叶子节点，排除 SVG 元素和已有候选。
  const candSet = new Set(candidates);
  for (const el of document.querySelectorAll('*')) {
    if (candSet.has(el)) continue;
    if (SVG_PRIMITIVE.has(el.tagName.toLowerCase())) continue;
    if (el.children.length > 0) continue;
    const cs = getComputedStyle(el);
    if (cs.cursor === 'pointer') { candidates.push(el); candSet.add(el); }
  }

  // 外层优先去重。若祖先已经是候选，子节点不再单独编号。
  const set = new Set(candidates);
  const outermost = [];
  for (const el of candidates) {
    let p = el.parentElement;
    let inner = false;
    while (p) {
      if (set.has(p)) { inner = true; break; }
      p = p.parentElement;
    }
    if (!inner) outermost.push(el);
  }

  const out = [];
  let id = 0;
  for (const el of outermost) {
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    if (r.bottom < 0 || r.right < 0) continue;
    if (r.top > window.innerHeight || r.left > window.innerWidth) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;
    // 图标按钮可能没有正文。依次尝试可访问性标签、可见文本和其他描述属性。
    let name = (
      el.getAttribute('aria-label') ||
      el.getAttribute('aria-labelledby-text') ||  // 站点若提供此自定义属性，优先使用其值
      ''
    );
    if (!name) {
      const lblId = el.getAttribute('aria-labelledby');
      if (lblId) {
        const ref = document.getElementById(lblId);
        if (ref) name = ref.innerText || '';
      }
    }
    if (!name) {
      name = (el.innerText || el.value ||
              el.getAttribute('placeholder') ||
              el.getAttribute('title') ||
              el.getAttribute('alt') ||
              el.getAttribute('data-tooltip') ||
              el.getAttribute('data-testid') ||
              el.getAttribute('name') || '');
    }
    if (!name) {
      // 最后尝试子节点的可访问性标签或标题。
      const inner = el.querySelector('[aria-label], [title]');
      if (inner) name = inner.getAttribute('aria-label') || inner.getAttribute('title') || '';
    }
    name = name.trim().replace(/\s+/g, ' ').slice(0, 80);
    out.push({
      id: ++id,
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role') || '',
      name: name,
      x: Math.round(r.x),
      y: Math.round(r.y),
      w: Math.round(r.width),
      h: Math.round(r.height),
    });
  }
  return { elements: out, dpr: window.devicePixelRatio || 1,
           viewport: { w: window.innerWidth, h: window.innerHeight } };
}
"""


@dataclass
# 记录单个元素的标签、角色、名称和几何位置。
class Element:
    id: int
    tag: str
    role: str
    name: str
    x: int      # 元素外接矩形左上角的横坐标，单位为 CSS 像素
    y: int
    w: int
    h: int

    # 鼠标动作使用矩形中心作为点击坐标。
    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2

    def legend_line(self) -> str:
        """将元素格式化为编号、标签、角色和名称组成的一行清单。"""
        role = f' role="{self.role}"' if self.role else ""
        name = self.name or ""
        return f"[{self.id}]<{self.tag}{role}>{name}</{self.tag}>"


@dataclass
# 一次枚举的元素集合、视口尺寸和设备像素倍率。
class PageSnapshot:
    elements: list[Element]
    dpr: float
    viewport_w: int
    viewport_h: int

    # 从本轮快照查编号。页面改变后需要用新快照重新查找。
    def by_id(self, mark: int) -> Element | None:
        for e in self.elements:
            if e.id == mark:
                return e
        return None

    # 将全部元素拼成提示词清单，并按字符数截断。
    def legend(self, max_chars: int = 40_000) -> str:
        lines = [e.legend_line() for e in self.elements]
        text = "\n".join(lines)
        if len(text) > max_chars:
            text = text[:max_chars] + "\n[truncated]"
        return text


async def enumerate_interactives(page: Page) -> PageSnapshot:
    # 把脚本返回的 JSON 对象整理成 Python 数据类。
    raw = await page.evaluate(_ENUMERATE_JS)
    els = [Element(**e) for e in raw["elements"]]
    return PageSnapshot(
        elements=els,
        dpr=float(raw["dpr"]),
        viewport_w=int(raw["viewport"]["w"]),
        viewport_h=int(raw["viewport"]["h"]),
    )
