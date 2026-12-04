"""接收 MCP 已核验的商品卡报价，交给比较节点。"""

from browser_agent.state import BrowserState


async def extractor_node(state: BrowserState) -> dict:
    return {"extracted_items": state.get("taobao_offers", [])}
