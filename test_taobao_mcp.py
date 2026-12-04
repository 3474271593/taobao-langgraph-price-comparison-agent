from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
import asyncio
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, Mock, patch
from playwright.async_api import async_playwright

from browser_agent.browser import taobao_mcp
from browser_agent.browser.mcp_stdio import ShoppingMcpClient
from browser_agent.browser.taobao_offers import format_comparison
from browser_agent import graph
from main import initial_state


SEARCH = "https://s.taobao.com/search?q=phone+256GB"
ITEM = "https://item.taobao.com/item.htm?id=123"
H5_SEARCH = "https://s.m.taobao.com/h5?q=phone"
H5_ITEM = "https://main.m.taobao.com/detail/index.html?id=123"
MCP_SOURCE = Path(__file__).resolve().parent.parent / "JD-Taobao-MCP-source-63a4e14"


def card(title="Phone 256GB", price_text="¥5999", card_text="Phone 256GB ¥5999", shop=""):
    return {"title": title, "url": ITEM, "price": 5999, "price_text": price_text,
            "card_text": card_text, "shop": shop}


class TaobaoMcpTests(IsolatedAsyncioTestCase):
    @skipUnless(find_spec("mcp"), "MCP SDK is an optional dependency")
    async def test_stdio_reuses_one_server_process_between_tool_calls(self):
        script = '''from mcp.server.fastmcp import FastMCP
from pathlib import Path
import os

mcp = FastMCP("fixture")

@mcp.tool()
def search_products(keyword: str) -> dict:
    if keyword == "fail":
        raise RuntimeError("Page.evaluate: Execution context was destroyed, most likely because of a navigation.")
    return {"keyword": keyword, "pid": os.getpid()}

@mcp.tool()
def browser_close() -> dict:
    Path(__file__).with_suffix(".closed").touch()
    return {"success": True}

mcp.run(transport="stdio")
'''
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            server = Path(directory) / "server.py"
            server.write_text(script, encoding="utf-8")
            client = ShoppingMcpClient(server, Path(directory) / "profile")
            try:
                first = await client.call("search_products", {"keyword": "first"})
                with self.assertRaisesRegex(RuntimeError, "search_products.*Execution context was destroyed") as error:
                    await client.call("search_products", {"keyword": "fail"})
                self.assertIn(str(Path(directory) / "taobao-mcp.log"), str(error.exception))
                self.assertIn("Execution context was destroyed", (Path(directory) / "taobao-mcp.log").read_text(encoding="utf-8"))
                second = await client.call("search_products", {"keyword": "second"})
            finally:
                await client.close()
            self.assertEqual((first["keyword"], second["keyword"]), ("first", "second"))
            self.assertEqual(first["pid"], second["pid"])
            self.assertTrue(server.with_suffix(".closed").is_file())

    async def test_login_waits_for_safe_page_before_checking_account(self):
        call = AsyncMock(side_effect=[
            {"success": True}, {"url": "about:blank"}, {"url": "https://login.taobao.com/"},
            {"url": "https://s.taobao.com/", "text": "请完成验证", "requires_user_verification": True},
            {"url": "https://s.taobao.com/", "text": "账号管理 退出"},
            {"likely_logged_in": True, "requires_user_verification": False},
        ])
        backend = taobao_mcp.TaobaoMcpBackend(call)
        with patch.object(taobao_mcp.asyncio, "sleep", AsyncMock()):
            self.assertIsNone(await backend.prepare_login(lambda _: None))
        self.assertEqual([c.args[0] for c in call.await_args_list], [
            "browser_start", "page_snapshot", "open_login", "page_snapshot", "page_snapshot", "check_login",
        ])

    async def test_login_redirect_can_finish_without_reopening_login(self):
        call = AsyncMock(side_effect=[
            {"success": True}, {"url": "about:blank"}, {"success": True},
            RuntimeError("Page.evaluate: Execution context was destroyed, most likely because of a navigation."),
            {"url": "https://s.taobao.com/", "text": "账号管理 退出"},
            {"likely_logged_in": True},
        ])
        with patch.object(taobao_mcp.asyncio, "sleep", AsyncMock()):
            self.assertIsNone(await taobao_mcp.TaobaoMcpBackend(call).prepare_login(lambda _: None))
        self.assertEqual([c.args[0] for c in call.await_args_list].count("open_login"), 1)

    @skipUnless(MCP_SOURCE.is_dir(), "requires bundled shopping server")
    async def test_taobao_search_waits_thirty_seconds_after_each_scroll(self):
        with patch.object(sys, "path", [str(MCP_SOURCE), *sys.path]):
            from jd_taobao_mcp.config import Settings
            from jd_taobao_mcp.service import ShoppingBrowserService
        for mode, rounds in [("mobile", 3), ("pc", 1)]:
            service = ShoppingBrowserService(replace(Settings.from_env(), taobao_search_mode=mode))
            page = Mock(url=H5_SEARCH if mode == "mobile" else "https://s.taobao.com/search?q=phone")
            page.mouse.wheel = AsyncMock()
            page.wait_for_timeout = AsyncMock()
            page.locator.return_value.count = AsyncMock(return_value=0)
            browser = Mock(lock=asyncio.Lock(), get_page=AsyncMock(return_value=page))
            with patch.object(service, "_open_search_page", AsyncMock(return_value={})), patch.object(
                service, "_browser_for_platform", return_value=browser
            ), patch("jd_taobao_mcp.service.extract_taobao_search", AsyncMock(return_value=[])):
                await service.search_products("taobao", "phone", include_details=False)
            self.assertEqual([c.args[0] for c in page.wait_for_timeout.await_args_list], [30_000] * rounds)

    @skipUnless(MCP_SOURCE.is_dir(), "requires bundled shopping server")
    async def test_taobao_search_reports_current_landing_and_stops_at_verification(self):
        with patch.object(sys, "path", [str(MCP_SOURCE), *sys.path]):
            from jd_taobao_mcp.config import Settings
            from jd_taobao_mcp.service import ShoppingBrowserService
        service = ShoppingBrowserService(replace(Settings.from_env(), taobao_search_mode="mobile"))
        for url, body, status, scrolls in [
            ("https://i.taobao.com/my_taobao", "", "wrong_page", 0),
            (H5_SEARCH, "请完成验证", "verification", 0),
            (H5_SEARCH, "抱歉，没有找到相关商品。", "empty", 3),
            (H5_SEARCH, "正在加载", "no_cards", 3),
        ]:
            with self.subTest(status=status):
                page = Mock(url=url)
                page.mouse.wheel = AsyncMock()
                page.wait_for_timeout = AsyncMock()
                page.locator.return_value.count = AsyncMock(return_value=1)
                page.locator.return_value.inner_text = AsyncMock(return_value=body)
                browser = Mock(lock=asyncio.Lock(), get_page=AsyncMock(return_value=page))
                with patch.object(service, "_open_search_page", AsyncMock(return_value={"url": H5_SEARCH})), patch.object(
                    service, "_browser_for_platform", return_value=browser
                ), patch("jd_taobao_mcp.service.extract_taobao_search", AsyncMock(return_value=[])) as extract:
                    result = await service.search_products("taobao", "phone", include_details=False)
                self.assertEqual(result["search_status"], status)
                self.assertEqual(result.get("search_url") or result.get("url"), url)
                self.assertEqual(page.mouse.wheel.await_count, scrolls)
                self.assertEqual(extract.await_count, int(scrolls != 0))

    @skipUnless(MCP_SOURCE.is_dir(), "requires bundled shopping server")
    async def test_search_extracts_current_h5_and_compatible_links_from_local_html(self):
        with patch.object(sys, "path", [str(MCP_SOURCE), *sys.path]):
            from jd_taobao_mcp.extractors.search import extract_taobao_search
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome")
            try:
                page = await browser.new_page()
                await page.set_content(f"""
                    <article class="goods-card">
                        <a href="{H5_ITEM}&amp;skuId=456&amp;sid=fixture">
                            <span class="item-title">Apple iPhone 17 256GB 国行</span>
                            <div class="sale-price">¥<br>5486.<br>38</div>
                        </a>
                        <span>原价 ¥5999</span>
                        <span class="shop-name">示例甲旗舰店</span>
                    </article>
                    <article><a href="{H5_ITEM}&amp;skuId=457">苹果 iPhone 17 256GB
                        <div>¥ 5750.00</div></a></article>
                    <article><a href="https://new.m.taobao.com/detail.htm?id=124">旧 H5 手机<div>¥5500</div></a></article>
                    <article><a href="{ITEM}">PC 手机<div>¥5600</div></a></article>
                    <article><a href="https://example.invalid/?redirect={H5_ITEM}">站外链接<div>¥1</div></a></article>
                """)
                items = await extract_taobao_search(page, 10)
            finally:
                await browser.close()
        self.assertEqual([(item["title"], item["price"], item["shop"]) for item in items], [
            ("Apple iPhone 17 256GB 国行", 5486.38, "示例甲旗舰店"),
            ("苹果 iPhone 17 256GB", 5750.0, ""),
            ("旧 H5 手机", 5500.0, ""), ("PC 手机", 5600.0, ""),
        ])
        self.assertEqual([item["url"] for item in items[:2]],
                         [H5_ITEM + "&skuId=456", H5_ITEM + "&skuId=457"])
        live_result = {"success": True, "items": items}
        backend = taobao_mcp.TaobaoMcpBackend(AsyncMock(return_value=live_result))
        result = await backend.browse({"task": "查价格", "browser_url": SEARCH})
        self.assertEqual([offer["price"] for offer in result["taobao_offers"]], [5486.38, 5750.0])

    async def test_h5_offers_keep_two_skus_and_rank_the_same_model_across_shops(self):
        titles = ["Apple iPhone 17 256GB 国行", "苹果 iPhone 17 256GB 青雾蓝", "iPhone 17 Pro 256GB"]
        items = [
            {**card(title=titles[0], price_text="¥ 5486. 38", card_text=titles[0] + " ¥ 5486. 38",
                    shop="示例甲旗舰店"), "url": H5_ITEM + "&skuId=456&sid=fixture"},
            {**card(title=titles[1], price_text="", card_text=titles[1] + " ¥5750",
                    shop="示例乙旗舰店"), "url": H5_ITEM + "&skuId=457"},
            {**card(title=titles[2], price_text="¥5200", card_text=titles[2] + " ¥5200",
                    shop="示例丙旗舰店"), "url": H5_ITEM + "&skuId=458"},
        ]
        call = AsyncMock(return_value={"success": True, "search_url": H5_SEARCH, "candidate_count": 3,
                                       "search_status": "cards", "items": items})
        backend = taobao_mcp.TaobaoMcpBackend(call)
        result = await backend.browse({"task": "查价格", "browser_url": SEARCH})
        offers = [taobao_mcp.TaobaoOffer(**row) for row in result["taobao_offers"]]
        self.assertEqual([o.url for o in offers], [H5_ITEM + f"&skuId={sku}" for sku in (456, 457, 458)])
        comparison = format_comparison(offers)
        self.assertIn("### iPhone 17 · 256GB", comparison)
        standard, pro = comparison.split("### iPhone 17 Pro")
        self.assertIn("示例甲旗舰店", standard)
        self.assertIn("示例乙旗舰店", standard)
        self.assertIn("搜索页最低报价 **¥5,486.38**", standard)
        self.assertIn("¥5,200.00", pro)
        self.assertIn("候选商品 3", result["browser_notice"])
        self.assertIn("MCP 返回 3", result["browser_notice"])
        self.assertIn("保留报价 3", result["browser_notice"])

    @skipUnless(MCP_SOURCE.is_dir(), "requires bundled shopping server")
    async def test_h5_reads_sibling_shop_and_captures_only_requested_card(self):
        with patch.object(sys, "path", [str(MCP_SOURCE), *sys.path]):
            from jd_taobao_mcp.extractors import search
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome")
            try:
                page = await browser.new_page()
                await page.set_content(f"""
                  <section style="display:flex;gap:20px">
                    <div style="width:310px">
                      <div class="cardWrapper"><a href="{H5_ITEM}&amp;skuId=456">
                        iPhone 17 512GB <span>¥7666.92</span></a></div>
                      <div><span title="天猫校园教育官方旗舰店">天猫校园教育官方…</span><span> › </span></div>
                    </div>
                    <div style="width:310px">
                      <div class="cardWrapper"><a href="{H5_ITEM}&amp;skuId=457">
                        iPhone 17 256GB <span>¥5981.38</span></a></div>
                      <div><span>中国移动天猫手机官方旗舰店</span><span> › </span></div>
                    </div>
                    <div style="width:310px">
                      <div class="cardWrapper"><a href="{H5_ITEM}&amp;skuId=458">
                        iPhone 17 256GB <span>¥5999</span></a></div>
                      <div style="height:30px;background:#bbb"></div>
                    </div>
                  </section>
                """)
                items = await search.extract_taobao_search(page, 10)
                self.assertEqual([item["shop"] for item in items],
                                 ["天猫校园教育官方旗舰店", "中国移动天猫手机官方旗舰店", ""])
                target = H5_ITEM + "&skuId=458"
                images = await search.capture_taobao_shop_cards(page, [target, H5_ITEM + "&skuId=999"])
                self.assertEqual([image["url"] for image in images], [target])
                self.assertTrue(images[0]["image_data_url"].startswith("data:image/jpeg;base64,"))
            finally:
                await browser.close()

    async def test_shop_vision_merges_only_by_exact_sku_and_keeps_original_price(self):
        inputs = [
            {**card(shop="结构化旗舰店"), "url": H5_ITEM + "&skuId=456"},
            {**card(), "url": H5_ITEM + "&skuId=457"},
        ]
        call = AsyncMock(side_effect=[
            {"success": True, "shop_card_capture": True, "items": inputs},
            {"captures": [
                {"url": H5_ITEM + "&skuId=456", "image_data_url": "data:image/jpeg;base64,unused"},
                {"url": H5_ITEM + "&skuId=457", "image_data_url": "data:image/jpeg;base64,wanted"},
            ]},
        ])
        recognize = AsyncMock(return_value="截图识别旗舰店")
        backend = taobao_mcp.TaobaoMcpBackend(call, recognize_shop=recognize)
        result = await backend.browse({"task": "查询价格", "browser_url": SEARCH})
        self.assertEqual(call.await_args.args, ("capture_taobao_shop_cards", {
            "product_urls": [H5_ITEM + "&skuId=457"],
        }))
        recognize.assert_awaited_once_with("data:image/jpeg;base64,wanted")
        self.assertEqual([(o["shop"], o["price"]) for o in result["taobao_offers"]],
                         [("结构化旗舰店", 5999.0), ("截图识别旗舰店", 5999.0)])
        self.assertEqual(result["taobao_offers"][1]["shop_source"], "vision")

    async def test_shop_image_reads_shop_from_original_ollama_client(self):
        from browser_agent.browser.llm_client import LLMResult
        image = "data:image/jpeg;base64,fixture"
        with patch.object(taobao_mcp.LLMClient, "vision", AsyncMock(
            return_value=LLMResult({"shop": "中国移动天猫手机官方旗舰店"}, "")
        )) as vision:
            shop = await taobao_mcp.TaobaoMcpBackend(AsyncMock())._read_shop_image(image)
        self.assertEqual(shop, "中国移动天猫手机官方旗舰店")
        self.assertEqual(vision.await_args.args[0], image)

    async def test_shop_image_reports_ollama_connection_failure(self):
        model = Mock(ainvoke=AsyncMock(side_effect=ConnectionError("Connection refused")))
        with patch.object(taobao_mcp.LLMClient, "_get_llava", return_value=model):
            with self.assertRaisesRegex(RuntimeError, "Ollama"):
                await taobao_mcp.TaobaoMcpBackend(AsyncMock())._read_shop_image("data:image/jpeg;base64,fixture")

    async def test_shop_capture_diagnostics_distinguish_missing_images_and_recognizer_failure(self):
        target = H5_ITEM + "&skuId=457"
        search = {"success": True, "shop_card_capture": True, "items": [{**card(), "url": target}]}
        images = {"captures": [{"url": target, "image_data_url": "data:image/jpeg;base64,wanted"}]}
        for reply, expected in [
            ({"captures": []}, "请求 1，截到 0"),
            (images, "请求 1，截到 1，Ollama 视觉服务不可用"),
        ]:
            with self.subTest(expected=expected):
                call = AsyncMock(side_effect=[search, reply])
                handler = AsyncMock(side_effect=RuntimeError("offline"))
                backend = taobao_mcp.TaobaoMcpBackend(call, recognize_shop=handler)
                result = await backend.browse({"task": "查询价格", "browser_url": SEARCH})
                self.assertIn(expected, result["browser_notice"])
                self.assertEqual(result["taobao_offers"][0]["price"], 5999)

    async def test_screenshot_does_not_report_platform_channel_as_a_store(self):
        target = H5_ITEM + "&skuId=457"
        call = AsyncMock(side_effect=[
            {"success": True, "shop_card_capture": True, "items": [{**card(), "url": target}]},
            {"captures": [{"url": target, "image_data_url": "data:image/jpeg;base64,wanted"}]},
        ])
        backend = taobao_mcp.TaobaoMcpBackend(call, recognize_shop=AsyncMock(return_value="百亿补贴官方频道"))
        result = await backend.browse({"task": "查询价格", "browser_url": SEARCH})
        self.assertIsNone(result["taobao_offers"][0]["shop"])

    async def test_empty_search_explains_the_stage_that_returned_no_offers(self):
        for status, message in [("wrong_page", "未到达淘宝搜索页"), ("empty", "页面显示没有搜索结果"),
                                ("no_cards", "未识别到商品卡"), ("cards", "过滤后没有可核对的报价")]:
            with self.subTest(status=status):
                call = AsyncMock(return_value={"success": True, "search_url": H5_SEARCH, "candidate_count": 0,
                                               "search_status": status, "items": []})
                result = await taobao_mcp.TaobaoMcpBackend(call).browse({"task": "查价格", "browser_url": SEARCH})
                self.assertIn(message, result["browser_notice"])

    async def test_graph_uses_mcp_quotes_and_formats_a_shop_followup_without_search(self):
        call = AsyncMock(return_value={"success": True, "items": [card(shop="示例旗舰店")]})
        backend = taobao_mcp.TaobaoMcpBackend(call)
        with patch.object(graph, "planner_node", AsyncMock(side_effect=[
            {"task_type": "shopping", "browser_url": SEARCH}, {"task_type": "conversation", "browser_url": ""},
        ])):
            app = graph.build_graph(taobao_mcp=backend)
            result = await app.ainvoke(initial_state("查最低价"))
            followup = await app.ainvoke(initial_state("刚才最低价是哪家店？"))
        self.assertIn("采集时间", result["final_answer"])
        self.assertIn("5,999", result["final_answer"])
        self.assertIn("示例旗舰店", followup["final_answer"])
        self.assertEqual(call.await_count, 1)

    async def test_search_disables_batch_details_and_rejects_ambiguous_prices(self):
        call = AsyncMock(return_value={"success": True, "items": [
            card(), card(price_text="", card_text="Phone 256GB"),
            card(price_text="¥2999", card_text="Phone 256GB ¥2999起"),
            card(price_text="¥99", card_text="Phone 256GB\n定金\n¥99"),
            card(price_text="¥199", card_text="Phone 256GB\n每期 ¥199"),
            card(price_text="", card_text="Phone 256GB ¥99 ¥3999"),
            card(title="Phone 128GB", card_text="Phone 128GB ¥5999"),
        ]})
        backend = taobao_mcp.TaobaoMcpBackend(call)
        result = await backend.browse({"task": "查价格", "browser_url": SEARCH})

        call.assert_awaited_once_with("search_products", {
            "platform": "taobao", "keyword": "phone 256GB", "include_details": False,
        })
        self.assertEqual([(o["product_id"], o["specs"], o["price"]) for o in result["taobao_offers"]],
                         [("123", "256GB", 5999.0)])

    async def test_shop_followup_uses_previous_product_and_reuses_verified_shop(self):
        call = AsyncMock(side_effect=[{"success": True, "items": [card()]}, {
            "success": True, "product_url": ITEM, "shop": "示例旗舰店", "price": 6999,
        }])
        backend = taobao_mcp.TaobaoMcpBackend(call)
        await backend.browse({"task": "查询最低价", "browser_url": SEARCH})
        followup = {"task": "刚才最低价是哪家店？", "browser_url": SEARCH}
        first = await backend.browse(followup)
        second = await backend.browse(followup)
        self.assertIn("示例旗舰店", first["browser_content"])
        self.assertIn("5,999", first["browser_content"])
        self.assertEqual(first["browser_content"], second["browser_content"])
        self.assertEqual([c.args[0] for c in call.await_args_list], ["search_products", "get_product_detail"])
        self.assertEqual(call.await_args_list[-1].args[1], {"url": ITEM})

    async def test_verification_blocks_more_navigation_until_explicit_resume(self):
        call = AsyncMock(side_effect=[
            {"success": True, "items": [card()]},
            {"success": False, "requires_user_verification": True},
            {"url": ITEM, "text": "请完成验证", "requires_user_verification": True},
            {"url": ITEM, "text": "Phone 256GB", "requires_user_verification": False},
            {"success": True, "snapshot": {"url": ITEM},
             "product_like_data": {"product_url": ITEM, "shop": "示例旗舰店"}},
        ])
        backend = taobao_mcp.TaobaoMcpBackend(call)
        await backend.browse({"task": "查询最低价", "browser_url": SEARCH})
        followup = {"task": "刚才最低价是哪家店？", "browser_url": SEARCH}
        paused = await backend.browse(followup)
        self.assertIn("5,999", paused["browser_content"])
        self.assertIn("/resume", paused["browser_content"])
        self.assertIn("/resume", (await backend.browse(followup))["browser_content"])
        self.assertEqual(call.await_count, 2)
        self.assertIn("验证", await backend.resume())
        self.assertIn("示例旗舰店", await backend.resume())
        self.assertIn("示例旗舰店", (await backend.browse(followup))["browser_content"])
        self.assertEqual([c.args[0] for c in call.await_args_list], [
            "search_products", "get_product_detail", "page_snapshot", "page_snapshot", "extract_current_page",
        ])

    async def test_search_warning_keeps_partial_quotes_and_blocks_next_search(self):
        call = AsyncMock(return_value={"success": True, "verification_warning": True, "items": [card()]})
        backend = taobao_mcp.TaobaoMcpBackend(call)
        state = {"task": "查价格", "browser_url": SEARCH}
        result = await backend.browse(state)
        self.assertEqual(result["taobao_offers"][0]["price"], 5999)
        self.assertIn("/resume", result["browser_notice"])
        self.assertEqual((await backend.browse(state))["browser_path"], "blocked")
        self.assertEqual(call.await_count, 1)
