# 旧浏览器动作节点。目前没有注册到 graph.py，主流程使用 browser/driver.py。
from playwright.async_api import TimeoutError as PWTimeout
from browser_agent.state import BrowserState
from browser_agent.browser.controller import BrowserController
from browser_agent.browser.snapshot import get_page_snapshot, is_snapshot_sparse

_NAV_TIMEOUT = 15_000   # 页面导航超时，单位毫秒
_ACT_TIMEOUT = 4_000    # 单个元素操作超时，单位毫秒
_SETTLE_TIMEOUT = 5_000 # 动作后等待网络空闲的超时，单位毫秒


async def executor_node(state: BrowserState) -> dict:
    # 依赖旧状态格式提供待执行动作。当前主流程的 BrowserState 不包含该字段。
    action = state["pending_action"]
    page = await BrowserController.get_page()
    result = "success"

    # 将旧动作字典拆成动作类型、目标和可选输入。
    act = action.get("action", "")
    target = action.get("target") or ""
    value = action.get("value") or ""

    try:
        if act == "navigate":
            await page.goto(target, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)

        elif act == "click":
            ok = await _smart_click(page, target)
            if not ok:
                result = f"failed: element not found '{target}'"

        elif act == "type":
            ok = await _smart_type(page, target, value)
            if not ok:
                result = f"failed: field not found '{target}'"
            else:
                # 填写后按回车，可能触发表单提交或搜索。
                await page.keyboard.press("Enter")
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=8_000)
                except PWTimeout:
                    pass

        elif act == "key":
            await page.keyboard.press(target or value)

        elif act == "scroll":
            delta = -700 if (value or "down").lower() == "up" else 700
            await page.mouse.wheel(0, delta)
            await page.wait_for_timeout(600)

        elif act == "set_price":
            # 目标字段表示最高价，值字段可传最低价，默认是 1。
            ok = await _set_price_range(page, min_price=value or "1", max_price=target)
            if not ok:
                result = f"failed: could not set price filter (max={target})"

        # 给页面一些更新时间。网络未及时空闲也继续获取快照。
        try:
            await page.wait_for_load_state("networkidle", timeout=_SETTLE_TIMEOUT)
        except PWTimeout:
            pass

    except Exception as exc:
        result = f"error: {str(exc)[:120]}"

    # 获取动作后的快照。元素稀疏且动作成功时提示旧视觉节点处理。
    snapshot = await get_page_snapshot(page)
    sparse = await is_snapshot_sparse(page, threshold=12)

    # 记录动作、结果和页面网址，供接手的旧节点判断下一步。
    history_entry = {
        "action": act,
        "target": target or None,
        "value": value or None,
        "reason": action.get("reason"),
        "result": result,
        "url": page.url,
    }

    return {
        "current_url": page.url,
        "page_snapshot": snapshot,
        "use_vision": sparse and result == "success",
        "action_history": [history_entry],
    }


async def _smart_click(page, text: str) -> bool:
    # 先尝试 Playwright 的定位器，将目标滚入视口后点击。
    locator_factories = [
        lambda: page.get_by_text(text, exact=True).first,
        lambda: page.get_by_role("link", name=text).first,
        lambda: page.get_by_role("checkbox", name=text).first,
        lambda: page.get_by_role("button", name=text).first,
        lambda: page.get_by_role("tab", name=text).first,
        lambda: page.get_by_label(text).first,
        lambda: page.get_by_text(text, exact=False).first,
    ]
    for get_loc in locator_factories:
        try:
            loc = get_loc()
            await loc.scroll_into_view_if_needed(timeout=2_000)
            await loc.click(timeout=_ACT_TIMEOUT)
            return True
        except Exception:
            continue

    # 定位器失效时，在 DOM 中按文字寻找候选元素。
    safe = text.replace("\\", "\\\\").replace("'", "\\'")
    try:
        clicked = await page.evaluate(f"""() => {{
            const tags = 'a, button, label, span, li, input[type="checkbox"]';
            const els = [...document.querySelectorAll(tags)];
            const el =
                els.find(e => e.textContent.trim() === '{safe}') ||
                els.find(e => e.textContent.trim().includes('{safe}'));
            if (el) {{
                el.scrollIntoView({{behavior: 'instant', block: 'center'}});
                el.click();
                return true;
            }}
            return false;
        }}""")
        if clicked:
            return True
    except Exception:
        pass

    # 最后尝试对第一个模糊文字匹配执行强制点击。
    try:
        await page.get_by_text(text, exact=False).first.click(
            timeout=_ACT_TIMEOUT, force=True
        )
        return True
    except Exception:
        pass

    return False


async def _set_price_range(page, min_price: str, max_price: str) -> bool:
    """按通用价格字段填写上限和可选下限，随后尝试提交。"""
    max_strategies = [
        lambda: page.get_by_placeholder("最高价").first.fill(max_price, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_label("最高价").first.fill(max_price, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_placeholder("Max").first.fill(max_price, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_placeholder("max").first.fill(max_price, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_label("Max").first.fill(max_price, timeout=_ACT_TIMEOUT),
        lambda: page.locator("input[placeholder*='max' i]").first.fill(max_price, timeout=_ACT_TIMEOUT),
        lambda: page.locator("input[aria-label*='max' i]").first.fill(max_price, timeout=_ACT_TIMEOUT),
        lambda: page.locator("input[id*='high' i]").first.fill(max_price, timeout=_ACT_TIMEOUT),
        lambda: page.locator("input[name*='high' i]").first.fill(max_price, timeout=_ACT_TIMEOUT),
    ]

    filled = False
    for strategy in max_strategies:
        try:
            await strategy()
            filled = True
            break
        except Exception:
            continue

    # 最高价是继续操作所需的字段。定位失败则退出。
    if not filled:
        return False

    # 尝试填最低价。找不到最低价输入框也会继续。
    min_strategies = [
        lambda: page.get_by_placeholder("最低价").first.fill(min_price, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_label("最低价").first.fill(min_price, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_placeholder("Min").first.fill(min_price, timeout=_ACT_TIMEOUT),
        lambda: page.locator("input[placeholder*='min' i]").first.fill(min_price, timeout=_ACT_TIMEOUT),
        lambda: page.locator("input[id*='low' i]").first.fill(min_price, timeout=_ACT_TIMEOUT),
    ]
    for strategy in min_strategies:
        try:
            await strategy()
            break
        except Exception:
            continue

    # 尝试点击提交控件，最后尝试回车。
    go_strategies = [
        lambda: page.get_by_role("button", name="确定", exact=True).first.click(timeout=2_000),
        lambda: page.get_by_role("button", name="Go").first.click(timeout=2_000),
        lambda: page.get_by_text("Go", exact=True).first.click(timeout=2_000),
        lambda: page.locator("input[type='submit']").first.click(timeout=2_000),
        lambda: page.keyboard.press("Enter"),
    ]
    for strategy in go_strategies:
        try:
            await strategy()
            return True
        except Exception:
            continue

    # 当前返回值也可能只表示上限已填入，尚未确认筛选已生效。
    return filled


async def _smart_type(page, field: str, text: str) -> bool:
    # 先按输入框提示、标签、角色和名称定位，再尝试通用输入框。
    strategies = [
        lambda: page.get_by_placeholder(field).first.fill(text, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_label(field).first.fill(text, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_role("searchbox", name=field).first.fill(text, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_role("textbox", name=field).first.fill(text, timeout=_ACT_TIMEOUT),
        # 最后匹配页面上的任意搜索框或文本框。
        lambda: page.get_by_role("searchbox").first.fill(text, timeout=_ACT_TIMEOUT),
        lambda: page.get_by_role("textbox").first.fill(text, timeout=_ACT_TIMEOUT),
    ]
    for strategy in strategies:
        try:
            await strategy()
            return True
        except Exception:
            continue
    return False
