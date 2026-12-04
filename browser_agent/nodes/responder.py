# 购物报告与失败出口。将比对结果、备用商品摘要或取页错误组合成 Markdown。
from browser_agent.state import BrowserState


async def responder_node(state: BrowserState) -> dict:
    items = state.get("extracted_items", [])
    comparison = state.get("comparison_result", "")
    actions = state.get("browser_actions", [])
    browser_path = state.get("browser_path", "")
    browser_content = state.get("browser_content", "")

    lines: list[str] = [f"# Result: {state['task']}\n"]

    # 取页受阻时直接汇报原因。
    if browser_path == "blocked":
        lines.append("**Could not complete the task.**\n")
        if browser_content:
            lines.append(browser_content)
        else:
            lines.append(
                "The page was blocked (CAPTCHA, login wall, or all browser layers exhausted). "
                "Try again or use a different source."
            )
        return {"final_answer": "\n".join(lines), "status": "done"}

    if notice := state.get("browser_notice"):
        lines.extend([notice, ""])

    # 优先展示已有比较结果。缺少比较结果时才展示商品摘要。
    if browser_path == "taobao-mcp-detail":
        lines.append(browser_content)
    elif comparison:
        lines.append(comparison)
    elif items:
        lines.append("## Products Found\n")
        for i, item in enumerate(items[:3], 1):
            price_max = item.get("price_max")
            price_value = item.get("price")
            price = f"¥{price_value:,.2f}" if price_value is not None else "N/A"
            if price_max is not None and price_max != price_value:
                price += f"–¥{price_max:,.2f}"
            lines.append(f"**{i}. {item['name']}** — {price}")
            for field in ("shop", "url", "specs", "processor", "ram", "storage", "display", "rating"):
                if item.get(field):
                    lines.append(f"   - {field.capitalize()}: {item[field]}")
            lines.append("")
    else:
        lines.append(
            "No matching products were available from the extracted page. "
            "The page structure may have changed or the task could not be completed."
        )

    # 页脚记录实际取页方式和动作轮次。
    turns = len(actions)
    lines.append(f"\n---\n*Browsed via {browser_path} path in {turns} driver turn(s)*")

    return {"final_answer": "\n".join(lines), "status": "done"}
