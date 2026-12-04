# 编排各节点的执行顺序和任务分支。
from langgraph.graph import StateGraph, END

from browser_agent.browser.cascade import BrowserCascade
from browser_agent.browser.taobao_mcp import TaobaoMcpBackend, is_previous_shop_question
from browser_agent.state import BrowserState
from browser_agent.nodes.planner import planner_node
from browser_agent.nodes.browser_skill import browser_skill_node
from browser_agent.nodes.answer import answer_node
from browser_agent.nodes.extractor import extractor_node
from browser_agent.nodes.comparator import comparator_node
from browser_agent.nodes.responder import responder_node


def route_after_browser(state: BrowserState) -> str:
    """取页受阻时汇报错误，购物任务进入商品提取，其余进入网页问答。"""
    path = state.get("browser_path", "")
    task_type = state.get("task_type", "informational")

    if path in {"blocked", "taobao-mcp-detail"}:
        return "responder"
    if path == "taobao-mcp" or task_type == "shopping":
        return "extractor"
    return "answer"


def route_after_planner(state: BrowserState) -> str:
    if state.get("status") == "done":
        return "done"
    return "answer" if state.get("task_type") == "conversation" else "browser_skill"


def build_graph(cascade: BrowserCascade | None = None, *, taobao_mcp: TaobaoMcpBackend | None = None):
    # 所有节点共享 BrowserState，并按需返回增量字段。
    builder = StateGraph(BrowserState)

    async def browse(state: BrowserState) -> dict:
        return await browser_skill_node(state, cascade=cascade, taobao_mcp=taobao_mcp)

    def after_planner(state: BrowserState) -> str:
        if state.get("status") != "done" and taobao_mcp is not None and is_previous_shop_question(state["task"]):
            return "browser_skill"
        return route_after_planner(state)

    builder.add_node("planner",       planner_node)
    builder.add_node("browser_skill", browse)
    builder.add_node("answer",        answer_node)
    builder.add_node("extractor",     extractor_node)
    builder.add_node("comparator",    comparator_node)
    builder.add_node("responder",     responder_node)

    # 需要网页证据时才调用浏览器，已有结果的解释可以直接回答。
    builder.set_entry_point("planner")
    builder.add_conditional_edges(
        "planner", after_planner, {"answer": "answer", "browser_skill": "browser_skill", "done": END},
    )

    # 根据取页结果和任务类型选择下一节点。
    builder.add_conditional_edges(
        "browser_skill",
        route_after_browser,
        {
            "answer":    "answer",
            "extractor": "extractor",
            "responder": "responder",
        },
    )

    # 问答直接结束，购物继续比较并汇总。
    builder.add_edge("answer",     END)
    builder.add_edge("extractor",  "comparator")
    builder.add_edge("comparator", "responder")
    builder.add_edge("responder",  END)

    # 编译为命令行可以执行的工作流。
    return builder.compile()
