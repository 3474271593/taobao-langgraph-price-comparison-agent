"""取页节点。依次尝试可用的取页策略并写回页面正文和动作。"""
from pathlib import Path
from uuid import uuid4

from browser_agent.state import BrowserState
from browser_agent.browser.cascade import BrowserCascade
from browser_agent.browser.taobao_mcp import TaobaoMcpBackend, is_previous_shop_question, is_taobao_page


async def browser_skill_node(
    state: BrowserState, *, cascade: BrowserCascade | None = None,
    taobao_mcp: TaobaoMcpBackend | None = None,
) -> dict:
    if taobao_mcp is not None and (
        state.get("task_type") == "shopping" or is_previous_shop_question(state["task"])
        or is_taobao_page(state.get("browser_url", ""))
    ):
        return await taobao_mcp.browse(state)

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

    # 测试代码：保存本次运行的模型截图及加载超时截图。
    project_dir = Path(__file__).resolve().parents[2]
    screenshots_dir = project_dir / "test-results" / "browser-screenshots" / uuid4().hex
    if cascade is None:
        cascade = BrowserCascade()
    cascade.artifacts_dir = str(screenshots_dir)
    result = await cascade.run(
        url, goal, min_price=state.get("min_price"), max_price=state.get("max_price"),
        max_price_inclusive=state.get("max_price_inclusive", True),
    )

    # 正文用于后续处理，路径用于分流，动作记录用于查看执行过程。
    return {
        "browser_content": result.content,
        "browser_path": result.path,
        "browser_actions": result.actions,
        **({"taobao_offers": result.taobao_offers} if result.taobao_offers is not None else {}),
        "status": "extracting" if result.success else "done",
    }
