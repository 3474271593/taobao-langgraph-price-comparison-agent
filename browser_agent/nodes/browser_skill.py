"""取页节点。依次尝试可用的取页策略并写回页面正文和动作。"""
from browser_agent.state import BrowserState
from browser_agent.browser.cascade import BrowserCascade
from browser_agent.browser.mcp_stdio import ShoppingMcpError
from browser_agent.browser.taobao_mcp import TaobaoMcpBackend, is_previous_shop_question
from browser_agent.browser.taobao_offers import is_taobao_page


async def browser_skill_node(
    state: BrowserState, *, cascade: BrowserCascade | None = None,
    taobao_mcp: TaobaoMcpBackend | None = None,
) -> dict:
    if (
        state.get("task_type") == "shopping" or is_previous_shop_question(state["task"])
        or is_taobao_page(state.get("browser_url", ""))
    ):
        if taobao_mcp is None:
            return {"browser_content": "淘宝查询需要 JD-Taobao-MCP，请检查服务配置。",
                    "browser_path": "blocked", "browser_actions": [], "status": "done"}
        try:
            return await taobao_mcp.browse(state)
        except ShoppingMcpError as exc:
            return {"browser_content": str(exc), "browser_path": "blocked",
                    "browser_actions": [], "status": "done"}

    # 读取规划产出的起始网址和操作目标。
    url = state.get("browser_url", "")
    goal = state.get("browser_goal", "")

    # 无网址时走失败出口。
    if not url:
        return {
            "browser_content": "任务规划未生成可访问的网址，浏览器尚未打开页面。请查看上方的 planner 日志。",
            "browser_path": "blocked",
            "browser_actions": [],
            "status": "done",
        }

    if cascade is None:
        cascade = BrowserCascade()
    result = await cascade.run(url, goal)

    # 正文用于后续处理，路径用于分流，动作记录用于查看执行过程。
    return {
        "browser_content": result.content,
        "browser_path": result.path,
        "browser_actions": result.actions,
        "status": "extracting" if result.success else "done",
    }
