# 购物报告与失败出口。将比对结果、详情或取页错误组合成 Markdown。
from browser_agent.state import BrowserState


async def responder_node(state: BrowserState) -> dict:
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

    # 优先展示已有比较结果或核验过的商品详情。
    if browser_path == "taobao-mcp-detail":
        lines.append(browser_content)
    elif comparison:
        lines.append(comparison)
    else:
        lines.append(
            "No matching products were available from the extracted page. "
            "The page structure may have changed or the task could not be completed."
        )

    # 页脚记录实际取页方式和动作轮次。
    turns = len(actions)
    lines.append(f"\n---\n*Browsed via {browser_path} path in {turns} driver turn(s)*")

    return {"final_answer": "\n".join(lines), "status": "done"}
