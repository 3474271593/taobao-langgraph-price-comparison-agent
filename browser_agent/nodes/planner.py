"""规划节点。把用户任务转换为网址、页面操作目标和任务类型。"""
import json
import re
from typing import Literal
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, Field

from browser_agent import siliconflow
from browser_agent.browser.taobao_offers import TaobaoOffer, format_comparison
from browser_agent.state import BrowserState
from browser_agent.prompts.templates import PLANNER_SYSTEM, PLANNER_USER


class BrowserPlan(BaseModel):
    url: str = Field(default="", description="Page URL for informational tasks or a user-supplied Taobao/Tmall URL")
    goal: str = Field(description="Specific goal for the browser driver")
    task_type: Literal["shopping", "informational", "conversation"] = Field(description="Type of task")
    reason: str = Field(description="Brief explanation of the plan")
    resolved_task: str = Field(default="", description="Current task with any follow-up references resolved")
    keywords: str = Field(default="", description="Taobao query keywords without prices or site names")
    min_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_price_inclusive: bool = True
    price_order: Literal["asc", "desc"] | None = None


_CAPACITY_PRICE = re.compile(
    r"(?:那|上一轮(?:的)?|刚才(?:的)?)?\s*(\d+\s*(?:GB|TB))\s*(?:的|版|版本)?\s*(?:多少钱|什么价|价格(?:是多少)?|呢)\s*[？?。]?",
    re.I,
)


def previous_capacity_quote(state: BrowserState) -> str | None:
    match = _CAPACITY_PRICE.fullmatch(state["task"].strip())
    if not match:
        return None
    capacity = re.sub(r"\s+", "", match[1]).upper()
    recent = next((turn for turn in reversed(state.get("conversation", []))
                   if turn.get("url") or "taobao_offers" in turn), {})
    matches = [TaobaoOffer(**item) for item in recent.get("taobao_offers", [])
               if re.sub(r"\s+", "", item.get("specs", "")).upper() == capacity]
    if not matches:
        return None
    return f"上一轮已确认 **{capacity}** 的淘宝搜索页报价如下。\n\n{format_comparison(matches)}"


async def planner_node(state: BrowserState) -> dict:
    if quote_answer := previous_capacity_quote(state):
        print("[planner] 使用本会话已确认规格的淘宝报价")
        return {"task_type": "conversation", "final_answer": quote_answer, "status": "done"}
    try:
        task = state["task"]
        user_prompt = PLANNER_USER.format(task=task)
        if history := state.get("conversation"):
            user_prompt = f"Recent conversation (JSON):\n{json.dumps(history, ensure_ascii=False)}\n\n{user_prompt}"
        content = await siliconflow.complete(
            PLANNER_SYSTEM,
            user_prompt,
            schema=BrowserPlan.model_json_schema(),
        )
        plan = BrowserPlan.model_validate_json(content)
        url = plan.url.strip()
        goal = plan.goal
        if plan.task_type == "conversation":
            url = ""
        elif plan.task_type == "shopping":
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            taobao_host = host in {"taobao.com", "tmall.com"} or host.endswith((".taobao.com", ".tmall.com"))
            if not (parsed.scheme == "https" and taobao_host and url in task):
                keywords = plan.keywords.strip()
                url = f"https://s.taobao.com/search?q={quote(keywords, safe='')}" if keywords else ""
                goal = "Wait for relevant Taobao search results with visible product names and prices, then signal done."
        print(f"[planner] url       : {url}")
        print(f"[planner] goal      : {goal}")
        print(f"[planner] task_type : {plan.task_type}")
        # 将网址、目标和任务类型交给浏览器节点。
        return {
            "browser_url": url,
            "resolved_task": plan.resolved_task.strip() or task,
            "browser_goal": goal,
            "task_type": plan.task_type,
            "min_price": plan.min_price,
            "max_price": plan.max_price,
            "max_price_inclusive": plan.max_price_inclusive,
            "price_order": plan.price_order,
            "status": "browsing",
        }
    except Exception as exc:
        print(f"[planner] error: {exc}")
        return {
            "final_answer": f"任务规划模型调用失败，本轮尚未打开网页。{exc}",
            "error_code": "planning_failed",
            "status": "done",
        }
