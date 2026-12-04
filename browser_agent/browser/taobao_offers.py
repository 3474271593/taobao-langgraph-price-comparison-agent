"""从淘宝搜索报价及其对应的商品详情采集可核验的店铺信息。"""
from dataclasses import dataclass
import re
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Error as PlaywrightError, Page


_ITEM_HOSTS = {"item.taobao.com", "detail.tmall.com"}
_MOBILE_ITEM_PAGE = ("main.m.taobao.com", "/detail/index.html")
_CARD_SELECTOR = (
    'a[href*="item.taobao.com/item.htm"], a[href*="detail.tmall.com/item.htm"]'
)
# 店铺名应与商品卖家栏的进店入口相邻。导航、推荐、页脚中的店铺链接不参与归属判断。
_DETAIL_SELLER_NAMES = r"""() => {
    const excluded = 'nav, footer, [class*="site-nav" i], [class*="recommend" i], [class*="related" i], [class*="similar" i]';
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const isShopLink = el => {
        if (!el.href) return false;
        let url;
        try {
            url = new URL(el.href, location.href);
        } catch {
            return false;
        }
        return url.protocol === 'https:' && (
            /^shop\d+\.taobao\.com$/.test(url.hostname) ||
            url.hostname.endsWith('.shop.taobao.com') ||
            (url.hostname !== 'detail.tmall.com' && url.hostname.endsWith('.tmall.com') && /^\/(?:shop\/|index\.htm|$)/.test(url.pathname))
        );
    };
    const selectors = '[class*="shopname" i], [class*="sellername" i], a[href*=".taobao.com"], a[href*=".tmall.com"]';
    const labels = new Set();
    for (const el of document.querySelectorAll(selectors)) {
        if (!visible(el) || el.closest(excluded)) continue;
        if (!/shopname|sellername/i.test(el.classList.value) && !isShopLink(el)) continue;
        for (let panel = el.parentElement, depth = 0; panel && depth < 4; panel = panel.parentElement, depth++) {
            const text = panel.innerText || '';
            if (panel === document.body || text.length > 450) break;
            const enterShop = /^(?:进店|进入店铺|进店逛逛)\s*[>〉›]?$/;
            const entered = [...panel.querySelectorAll('a, button, [role="button"]')]
                .some(control => visible(control) && enterShop.test((control.innerText || '').trim())) ||
                text.split('\n').some(line => enterShop.test(line.trim()));
            if (!entered) continue;
            for (const name of (el.innerText || el.getAttribute('title') || '').split('\n')) {
                const value = name.trim();
                if (value.length >= 3 && value.length <= 80 && /[\p{L}]/u.test(value) &&
                    !/进店|开店|客服|联系客服|关注|收藏/.test(value)) labels.add(value);
            }
            break;
        }
    }
    return labels.size ? [...labels] : null;
}"""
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


def _product_url(url: str) -> tuple[str, str] | None:
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    ids = query.get("id", [])
    supported_path = (parsed.netloc in _ITEM_HOSTS and parsed.path == "/item.htm"
                      or (parsed.netloc, parsed.path) == _MOBILE_ITEM_PAGE)
    if (parsed.scheme != "https" or not supported_path
            or len(ids) != 1 or not re.fullmatch(r"[0-9]+", ids[0])):
        return None
    sku = query.get("skuId", query.get("sku_id", [""]))[0]
    sku_arg = f"&skuId={sku}" if re.fullmatch(r"[0-9]+", sku) else ""
    return ids[0], f"https://{parsed.netloc}{parsed.path}?id={ids[0]}{sku_arg}"


async def read_search_cards(page: Page) -> list[dict]:
    return await page.locator(_CARD_SELECTOR).evaluate_all(
        """links => links.filter(link => link.getClientRects().length).map(link => {
            const card = link.closest('[class*="doubleCardWrapper"], [class*="singleCardWrapper"]') || link;
            const title = [...card.querySelectorAll('[class*="title" i]')]
                .find(node => node.getClientRects().length && node.innerText?.trim());
            return {
                url: link.href,
                lines: card.innerText.split('\\n').map(line => line.trim()).filter(Boolean),
                title: title?.innerText?.trim() || '',
                shortOffer: link.classList.value.includes('itemCard--')
            };
        }).slice(0, 80)"""
    )


def parse_cards(cards: list[dict], search_term: str) -> list[TaobaoOffer]:
    offers = {}
    for card in cards:
        product = _product_url(card["url"])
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
        short_offer = card.get("shortOffer")
        title = " ".join(card["title"].split()) if not short_offer else ""
        if not title and not short_offer:
            continue
        name = title or (f"搜索词：{search_term}" if search_term else "页面未标明型号")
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


async def _read_shop(tab: Page, url: str) -> str | None:
    await tab.goto(url, wait_until="domcontentloaded", timeout=14000)
    product = _product_url(url)
    landing = _product_url(tab.url)
    if not product or not landing or landing[0] != product[0]:
        return None
    try:
        labels_handle = await tab.wait_for_function(_DETAIL_SELLER_NAMES, timeout=6500, polling=300)
    except PlaywrightError:
        return None
    try:
        labels = await labels_handle.json_value()
    finally:
        await labels_handle.dispose()
    landing = _product_url(tab.url)
    return confirmed_shop(labels) if landing and landing[0] == product[0] else None


async def verify_shops(page: Page, offers: list[TaobaoOffer], *, limit: int = 5) -> None:
    # 每个商品只访问一次，先查低价及并列项。所有详情共享搜索页的会话。
    candidates = {}
    for offer in sorted(offers, key=lambda offer: offer.price):
        candidates.setdefault(offer.product_id, offer.detail_url or offer.url)
    if not candidates:
        return
    shops = {}
    tab = await page.context.new_page()
    try:
        for product_id, url in list(candidates.items())[:limit]:
            try:
                shops[product_id] = await _read_shop(tab, url)
            except PlaywrightError:
                if tab.is_closed():
                    break
    finally:
        await tab.close()
    for offer in offers:
        offer.shop = shops.get(offer.product_id)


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
