"""解析已取得的淘宝报价和店铺证据，按规格及价格口径比较。"""
from dataclasses import dataclass
import re
from urllib.parse import parse_qs, quote, urlsplit


H5_ITEM_PAGES = {
    ("main.m.taobao.com", "/detail/index.html"),
    ("new.m.taobao.com", "/detail.htm"),
    ("item.m.taobao.com", "/item.htm"),
}
_ITEM_PAGES = H5_ITEM_PAGES | {("item.taobao.com", "/item.htm"), ("detail.tmall.com", "/item.htm")}


def is_taobao_page(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".")
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and (
        host in {"taobao.com", "tmall.com"} or host.endswith((".taobao.com", ".tmall.com"))
    )


def taobao_search_url(keyword: str) -> str:
    return f"https://s.m.taobao.com/h5?q={quote(keyword, safe='')}"


_PRICE = re.compile(r"[¥￥]\s*((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\s*\.\s*[0-9]{1,2})?)(?![\d.,])")
_RANGE_END = re.compile(r"^\s*[-–—~～至]\s*[¥￥]?\s*\d")
_NON_QUOTE_PREFIX = re.compile(r"(?:定金|订金|预约金|首付|月供|每期|每月|满减|满|已省|立减|优惠券|券额|运费)\s*[:：]?$")
_NON_QUOTE_SUFFIX = re.compile(r"^\s*(?:起|[/／]\s*(?:期|月))")
_CAPACITY = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*(GB|TB)(?![A-Za-z])", re.IGNORECASE)
_PRICE_BASES = ("国补后", "券后价", "券后", "补贴后", "活动价", "预估到手价", "到手价", "预售价")
_GENERIC_SHOP_LABELS = {"旗舰店", "品牌旗舰店", "官方旗舰店", "天猫自营", "进店", "店铺", "免费开店"}


@dataclass
class TaobaoOffer:
    product_id: str
    url: str
    name: str
    specs: str
    price: float
    price_basis: str
    shop: str | None = None
    detail_url: str | None = None
    shop_source: str | None = None


def product_identity(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    query = parse_qs(parsed.query)
    ids = query.get("id", [])
    supported_path = (parsed.netloc, parsed.path) in _ITEM_PAGES
    if (parsed.scheme != "https" or not supported_path
            or len(ids) != 1 or not re.fullmatch(r"[0-9]+", ids[0])):
        return None
    sku = query.get("skuId", query.get("sku_id", [""]))[0]
    sku_arg = f"&skuId={sku}" if re.fullmatch(r"[0-9]+", sku) else ""
    return ids[0], f"https://{parsed.netloc}{parsed.path}?id={ids[0]}{sku_arg}"


def parse_cards(cards: list[dict]) -> list[TaobaoOffer]:
    offers = {}
    for card in cards:
        product = product_identity(card["url"])
        text = "\n".join(card["lines"])
        prices = list(_PRICE.finditer(text))
        if not product or len(prices) != 1:
            continue
        price_match = prices[0]
        prefix = text[:price_match.start()].rstrip().split("\n")[-1].strip()
        remainder = text[price_match.end():]
        if _NON_QUOTE_PREFIX.search(prefix) or _RANGE_END.match(remainder) or _NON_QUOTE_SUFFIX.match(remainder):
            continue
        price = float(re.sub(r"[,\s]", "", price_match.group(1)))
        if not 0 < price < float("inf"):
            continue
        product_id, url = product
        name = " ".join(card["title"].split())
        if not name:
            continue
        capacities = {f"{number}{unit.upper()}" for number, unit in _CAPACITY.findall(text)}
        specs = next(iter(capacities)) if len(capacities) == 1 else "规格未确认"
        suffix = remainder.strip().split("\n")[0].strip()
        basis = next((label for label in _PRICE_BASES if label in {prefix, suffix}), "页面标价（优惠未注明）")
        basis = "券后价" if basis == "券后" else basis
        key = (product_id, name, specs, price, basis)
        offers.setdefault(key, TaobaoOffer(product_id, url, name, specs, price, basis, detail_url=card["url"]))
    return list(offers.values())


def confirmed_shop(labels: list[str]) -> str | None:
    names = {
        line.strip()
        for label in labels
        for line in label.splitlines()
        if len(line.strip()) >= 3
        and line.strip() not in _GENERIC_SHOP_LABELS
        and "开店" not in line
        and re.search(r"[\u3400-\u9fffA-Za-z]", line)
    }
    return next(iter(names)) if len(names) == 1 else None


_IPHONE_MODEL = re.compile(r"(?<![A-Za-z0-9])iPhone\s*(\d+)\s*(Pro\s*Max|Pro|Air|Max|Plus|e)?", re.I)
_ACCESSORY = re.compile(r"手机壳|保护壳|保护套|钢化膜|保护膜|维修|展示机|模型机|二手|翻新|官换|扩容")


def comparison_group(offer: TaobaoOffer) -> tuple[str, str, str]:
    name = offer.name
    models = list(_IPHONE_MODEL.finditer(name))
    if (len(models) == 1 and models[0][1] == "17" and offer.specs != "规格未确认"
            and not _ACCESSORY.search(name)):
        suffix = " ".join((models[0][2] or "").lower().split())
        variant = {"": "iPhone 17", "pro": "iPhone 17 Pro", "pro max": "iPhone 17 Pro Max",
                   "promax": "iPhone 17 Pro Max"}.get(suffix)
        if variant:
            name = variant
    return name, offer.specs, offer.price_basis


def format_comparison(offers: list[TaobaoOffer], *, price_order: str | None = None) -> str:
    if not offers:
        return "本次没有获得符合条件、可核对链接和价格的淘宝搜索报价。"

    groups: dict[tuple[str, str, str], list[TaobaoOffer]] = {}
    for offer in offers:
        groups.setdefault(comparison_group(offer), []).append(offer)
    lines = ["以下价格来自搜索页。店铺名称来自商品卡或对应详情，各价格口径单独比较。"]
    for (name, specs, basis), group in groups.items():
        group.sort(key=lambda offer: offer.price)
        lowest = group[0].price
        verified = [offer for offer in group if offer.shop]
        lowest_offers = [offer for offer in group if offer.price == lowest]
        lines.extend([
            "", f"### {_markdown(name)} · {_markdown(specs)} · {basis}", "",
            "| 店铺 | 搜索页报价 | 商品 |",
            "| --- | ---: | --- |",
        ])
        displayed = reversed(group) if price_order == "desc" else group
        for offer in displayed:
            shop = _markdown(offer.shop or "店铺未确认")
            if offer.shop_source == "vision":
                shop += "（截图识别）"
            lines.append(f"| {shop} | ¥{offer.price:,.2f} | [商品详情]({offer.url}) |")
        lines.extend(["", f"搜索页最低报价 **¥{lowest:,.2f}**。"])
        if verified:
            best = verified[0].price
            shops = "、".join(dict.fromkeys(_markdown(offer.shop) for offer in verified if offer.price == best))
            lines.append(f"已识别店铺中的最低报价 **¥{best:,.2f}**（{shops}）。")
        else:
            lines.append("此组报价的店铺尚未核验。")
        if any(not offer.shop for offer in lowest_offers):
            lines.append("有同价报价的店铺未确认，无法确认全部最低价店铺。"
                         if len(lowest_offers) > 1 else "最低报价的店铺未确认。")
        if name.startswith("搜索词：") or specs == "规格未确认":
            lines.append("此组按搜索页所显示的信息汇总，具体型号或商品规格仍需在详情页核对。")
    return "\n".join(lines)


def _markdown(text: str) -> str:
    return text.replace("|", r"\|").replace("[", r"\[").replace("]", r"\]")
