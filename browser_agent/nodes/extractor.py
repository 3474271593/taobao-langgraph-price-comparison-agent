"""商品提取节点。把网页正文变成可比较的商品列表。"""
from pydantic import BaseModel, Field

from browser_agent import siliconflow
from browser_agent.state import BrowserState
from browser_agent.prompts.templates import EXTRACTOR_SYSTEM


class Product(BaseModel):
    name: str
    price: float = Field(ge=0, allow_inf_nan=False, description="Displayed CNY price or lower end of a price range")
    price_max: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    shop: str | None = None
    url: str | None = None
    specs: str | None = None
    brand: str | None = None
    processor: str | None = None
    ram: str | None = None
    storage: str | None = None
    display: str | None = None
    rating: float | None = None
    reviews: int | None = None


# 模型必须把多件商品放进 products 数组，默认是空数组。
class ProductList(BaseModel):
    products: list[Product] = Field(default_factory=list)


async def extractor_node(state: BrowserState) -> dict:
    if "taobao_offers" in state:
        return {"extracted_items": state["taobao_offers"]}

    page_text = state.get("browser_content", "")[:12000]

    # 空白正文直接返回零件商品。
    if not page_text.strip():
        return {"extracted_items": []}

    try:
        task = state.get("resolved_task") or state.get("task", "")
        content = await siliconflow.complete(
            EXTRACTOR_SYSTEM,
            f"Extract products for this task: {task}\n\nPage text:\n{page_text}",
            schema=ProductList.model_json_schema(),
        )
        products = ProductList.model_validate_json(content).products
    except (RuntimeError, ValueError) as exc:
        print(f"[extractor] error: {exc}")
        return {"extracted_items": []}

    minimum = state.get("min_price")
    maximum = state.get("max_price")
    inclusive = state.get("max_price_inclusive", True)
    matches = []
    for product in products:
        highest = product.price_max if product.price_max is not None else product.price
        if highest < product.price or (minimum is not None and product.price < minimum):
            continue
        if maximum is not None and (highest > maximum or (highest == maximum and not inclusive)):
            continue
        if product.url and product.url not in page_text:
            product.url = None
        matches.append(product)

    order = state.get("price_order")
    if order:
        matches.sort(key=lambda product: product.price, reverse=(order == "desc"))
    return {"extracted_items": [product.model_dump(exclude_none=True) for product in matches[:5]]}
