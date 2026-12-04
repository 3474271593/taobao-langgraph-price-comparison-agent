"""按规格和价格口径比较淘宝商品。"""

from browser_agent.browser.taobao_offers import TaobaoOffer, format_comparison
from browser_agent.state import BrowserState


async def comparator_node(state: BrowserState) -> dict:
    offers = [TaobaoOffer(**item) for item in state.get("extracted_items", [])]
    return {"comparison_result": format_comparison(offers, price_order=state.get("price_order"))}
