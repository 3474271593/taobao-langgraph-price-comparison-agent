from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from browser_agent.browser import taobao_offers
from test_taobao_session import finish


def card(product_id, *lines):
    return {
        "url": f"https://detail.tmall.com/item.htm?id={product_id}&spm=tracking",
        "lines": list(lines),
        "title": "",
        "shortOffer": True,
    }


class TaobaoOfferTests(TestCase):
    def test_search_labels_stay_separate_from_shop_and_price_type(self):
        cards = [
            card(1, "国家补贴", "同款高人气", "256GB", "¥", "5491.38", "国补后"),
            card(2, "品牌旗舰店", "256GB", "¥", "5999", "补贴后"),
        ]
        offers = taobao_offers.parse_cards(cards, "苹果17")
        self.assertEqual([offer.price for offer in offers], [5491.38, 5999])
        self.assertEqual([offer.price_basis for offer in offers], ["国补后", "补贴后"])
        self.assertEqual([offer.shop for offer in offers], [None, None])
        self.assertEqual(offers[0].url, "https://detail.tmall.com/item.htm?id=1")
        self.assertEqual(offers[0].specs, "256GB")

    def test_store_is_joined_by_product_and_ties_remain_visible(self):
        cards = [card(i, "256GB", "¥", price, "国补后") for i, price in [(1, "5491.38"), (2, "5491.38"), (3, "5599")]]
        offers = taobao_offers.parse_cards(cards, "苹果17")
        page = MagicMock()
        tab = MagicMock(close=AsyncMock())
        page.context.new_page = AsyncMock(return_value=tab)
        with patch.object(taobao_offers, "_read_shop", AsyncMock(side_effect=["天猫校园教育官方旗舰店", None, "示例专营店"])) as read:
            finish(taobao_offers.verify_shops(page, offers))
        self.assertEqual(read.await_args_list[0].args[1], offers[0].detail_url)
        report = taobao_offers.format_comparison(offers)
        self.assertIn("天猫校园教育官方旗舰店", report)
        self.assertIn("有同价报价的店铺未确认", report)
        self.assertIn("搜索页最低报价", report)

    def test_detail_store_filter_ignores_generic_actions(self):
        self.assertIsNone(taobao_offers.confirmed_shop(["免费开店", "0元开店", "进店", "品牌旗舰店"]))
        self.assertEqual(taobao_offers.confirmed_shop([
            "天猫校园教育官方旗舰店\n4.7", "天猫校园教育官方旗舰店",
        ]), "天猫校园教育官方旗舰店")

    def test_installment_deposit_threshold_and_starting_prices_are_not_quotes(self):
        cards = [
            card(1, "定金", "¥100"), card(2, "满 ¥100 减 10 元"),
            card(3, "¥3999起拍"), card(4, "每月 ¥199"),
            card(5, "¥5399", "物流包邮", "券后价详见商品页"),
        ]
        offers = taobao_offers.parse_cards(cards, "苹果17")
        self.assertEqual([(offer.price, offer.price_basis) for offer in offers], [
            (5399, "页面标价（优惠未注明）"),
        ])

    def test_short_offer_labels_do_not_split_same_offer_group(self):
        cards = [card(1, "同款低价", "256GB", "¥5491.38", "国补后"),
                 card(2, "同款高人气", "256GB", "¥5491.38", "国补后")]
        cards[0]["title"], cards[1]["title"] = "同款低价", "同款高人气"
        offers = taobao_offers.parse_cards(cards, "苹果17")
        self.assertEqual(offers[0].name, offers[1].name)
