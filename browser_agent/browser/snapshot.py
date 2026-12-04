# 旧链路的可访问性树与截图工具。主驱动通过 dom.py 枚举元素。
import base64
from typing import Any
from playwright.async_api import Page

# 计入交互元素总数的可访问性角色，用于判断页面快照是否稀疏。
INTERACTIVE_ROLES = {
    "button", "link", "checkbox", "textbox", "combobox",
    "menuitem", "tab", "radio", "searchbox", "option",
}


async def get_page_snapshot(page: Page) -> str:
    """读取 Playwright 的可访问性树，整理为带缩进的文本。"""
    try:
        tree = await page.accessibility.snapshot()
        if tree:
            return _flatten_tree(tree).strip()
        return ""
    # 调用不兼容或读取失败时按空快照处理。
    except Exception:
        return ""


def _flatten_tree(node: dict[str, Any], depth: int = 0) -> str:
    lines: list[str] = []
    indent = "  " * depth
    role = node.get("role", "")
    name = node.get("name", "")
    value = node.get("value", "")
    checked = node.get("checked")

    # 只展示有角色且能列出名称或值的节点，并标注选中状态。
    if role and (name or value):
        line = f"{indent}[{role}] {name}"
        if value:
            line += f" = {value!r}"
        if checked is not None:
            line += f" ({'✓' if checked else '○'})"
        lines.append(line)

    # 递归保留子节点层级，父节点即使没有显示文字也继续处理。
    for child in node.get("children", []):
        child_text = _flatten_tree(child, depth + 1)
        if child_text.strip():
            lines.append(child_text)

    return "\n".join(lines)


def _count_interactive(node: dict[str, Any]) -> int:
    # 递归统计定义为可交互角色的节点。
    count = 1 if node.get("role", "") in INTERACTIVE_ROLES else 0
    for child in node.get("children", []):
        count += _count_interactive(child)
    return count


async def is_snapshot_sparse(page: Page, threshold: int = 12) -> bool:
    """可操作元素数量低于阈值时返回真。读取异常也视为稀疏。"""
    try:
        tree = await page.accessibility.snapshot()
        if not tree:
            return True
        return _count_interactive(tree) < threshold
    except Exception:
        return True


async def take_screenshot_b64(page: Page) -> str:
    """截取当前可见视口并返回 Base64 编码的 PNG。"""
    data = await page.screenshot(type="png", full_page=False)
    return base64.b64encode(data).decode()
