# 商品比对节点。将入选的商品发给文本模型生成对比表。
import json

from browser_agent import siliconflow
from browser_agent.browser.taobao_offers import TaobaoOffer, format_comparison
from browser_agent.state import BrowserState
from browser_agent.prompts.templates import COMPARATOR_SYSTEM


async def comparator_node(state: BrowserState) -> dict:
    if "taobao_offers" in state:
        offers = [TaobaoOffer(**item) for item in state.get("extracted_items", [])]
        return {"comparison_result": format_comparison(offers, price_order=state.get("price_order"))}

    # 提取节点已执行预算过滤和用户要求的排序。
    items = state.get("extracted_items", [])[:3]

    if not items:
        return {"comparison_result": ""}

    # 序列化商品并保留中文等非 ASCII 字符。
    products_json = json.dumps(items, indent=2, ensure_ascii=False)
    task = state.get("resolved_task") or state.get("task", "")
    prompt = f"User task: {task}\n\nCompare these products:\n\n{products_json}"

    try:
        return {"comparison_result": await siliconflow.complete(COMPARATOR_SYSTEM, prompt)}
    except (RuntimeError, ValueError) as exc:
        print(f"[comparator] error: {exc}")
        return {"comparison_result": ""}
