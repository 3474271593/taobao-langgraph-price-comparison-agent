from typing import Literal, NotRequired, TypedDict


class ConversationTurn(TypedDict):
    task: str
    answer: str
    url: str
    resolved_task: NotRequired[str]
    taobao_offers: NotRequired[list[dict]]


# 节点共享的数据协议。每个节点只需返回它更新的字段。
class BrowserState(TypedDict):
    task: str
    conversation: NotRequired[list[ConversationTurn]]

    # 规划节点写入。
    browser_url: str        # 取页的起始网址
    resolved_task: NotRequired[str]
    browser_goal: str       # 页面操作目标和结束条件
    task_type: str          # 购物或网页问答
    min_price: NotRequired[float | None]
    max_price: NotRequired[float | None]
    max_price_inclusive: NotRequired[bool]
    price_order: NotRequired[Literal["asc", "desc"] | None]

    # 取页节点写入。
    browser_content: str    # 交给问答或提取节点的正文
    browser_path: str       # 取页方式或受阻状态
    browser_actions: list   # 浏览器每轮动作及结果
    taobao_offers: NotRequired[list[dict]]
    browser_notice: NotRequired[str]

    # 购物阶段的结构化商品及比较结果。
    # 【改造点·商品字段】条目字段来自 extractor.py 的商品模型。
    extracted_items: list[dict]
    comparison_result: str

    # 最终输出和进度。
    final_answer: str
    error_code: NotRequired[str]
    status: str             # 进度还可能为 extracting


def initial_state(task: str, history: list[ConversationTurn] | None = None) -> BrowserState:
    return {
        "task": task, "conversation": history or [], "browser_url": "", "browser_goal": "",
        "task_type": "", "browser_content": "", "browser_path": "", "browser_actions": [],
        "extracted_items": [], "comparison_result": "", "final_answer": "", "status": "planning",
    }


def retry_state(previous: BrowserState, history: list[ConversationTurn]) -> BrowserState:
    state = initial_state(previous["task"], history)
    return {
        **state,
        "status": "browsing", "task_type": previous.get("task_type", ""),
        "browser_url": previous.get("browser_url", ""), "browser_goal": previous.get("browser_goal", ""),
        "resolved_task": previous.get("resolved_task", previous["task"]),
        "min_price": previous.get("min_price"), "max_price": previous.get("max_price"),
        "max_price_inclusive": previous.get("max_price_inclusive", True),
        "price_order": previous.get("price_order"),
    }
