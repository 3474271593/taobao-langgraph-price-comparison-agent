from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

import main
from browser_agent.browser import cascade
from browser_agent.graph import route_after_planner
from browser_agent.nodes import answer, planner
from browser_agent.state import ConversationTurn
from test_taobao_session import SEARCH, finish


class ConversationTests(TestCase):
    def test_short_static_page_can_be_used_for_question_answering(self):
        self.assertTrue(cascade._is_useful_extract("Example Domain\nThis domain is for use in documentation examples.",
                                                   "读取页面内容并说明它的用途"))
        self.assertFalse(cascade._is_useful_extract("这一部分不是完整内容", "点击展开查看详情"))
        self.assertFalse(cascade._is_useful_extract("", "读取页面内容"))

    def test_capacity_price_follow_up_reads_structured_quotes_without_model(self):
        from browser_agent.browser.taobao_offers import TaobaoOffer
        from dataclasses import asdict

        def offer(product_id, specs, price):
            return asdict(TaobaoOffer(product_id=product_id, url=f"https://item.taobao.com/item.htm?id={product_id}",
                                     name="Apple iPhone 17", specs=specs, price=price,
                                     price_basis="页面标价", shop="示例店铺"))

        state = {"task": "256GB的多少钱", "conversation": [
            {"task": "帮我找哪个店铺的苹果17便宜", "answer": "截断后的报告", "url": SEARCH,
             "taobao_offers": [offer("1", "规格未确认", 5199), offer("2", "256GB", 5291.38),
                               offer("3", "512GB", 6999)]},
        ]}
        with patch.object(planner.siliconflow, "complete", AsyncMock(side_effect=RuntimeError("ConnectError"))) as complete:
            update = finish(planner.planner_node(state))
        complete.assert_not_awaited()
        self.assertIn("5,291.38", update["final_answer"])
        self.assertNotIn("5,199", update["final_answer"])
        self.assertNotIn("6,999", update["final_answer"])

    def test_planner_connection_failure_returns_model_error_before_browsing(self):
        with patch.object(planner.siliconflow, "complete", AsyncMock(side_effect=RuntimeError("ConnectError"))):
            update = finish(planner.planner_node({"task": "帮我查一下"}))
        self.assertEqual(route_after_planner(update), "done")
        self.assertIn("模型", update["final_answer"])
        self.assertIn("ConnectError", update["final_answer"])

    def test_terminal_runs_two_turns_with_shared_graph_and_closes_once(self):
        graph = object()
        first = ConversationTurn(task="查苹果17 256GB", resolved_task="查苹果17 256GB", answer="第一轮", url=SEARCH)
        second = ConversationTurn(task="那 512GB 呢", answer="第二轮", url=SEARCH)
        with patch.object(main.console, "input", side_effect=[first["task"], second["task"], "exit"]), \
             patch.object(main, "build_graph", return_value=graph) as build, \
             patch.object(main, "BrowserCascade") as browser, \
             patch.object(main, "run_agent", AsyncMock(side_effect=[first, second])) as run, \
             patch.object(main.asyncio, "Runner") as runner:
            browser.return_value.close = AsyncMock()
            browser.return_value.prepare_taobao_login = AsyncMock(return_value=None)
            replies = iter([first["task"], second["task"], "exit"])
            def read_input(_prompt):
                browser.return_value.prepare_taobao_login.assert_awaited_once()
                return next(replies)
            main.console.input.side_effect = read_input
            runner.return_value.__enter__.return_value.run.side_effect = finish
            main.run_interactive()
        build.assert_called_once_with(browser.return_value)
        self.assertEqual(run.await_args_list[0].kwargs["history"], [])
        self.assertEqual(run.await_args_list[1].kwargs["history"], [first])
        self.assertTrue(all(call.kwargs["graph"] is graph for call in run.await_args_list))
        browser.return_value.close.assert_awaited_once()

    def test_shopping_follow_up_uses_resolved_task_and_a_fresh_search(self):
        history = [ConversationTurn(task="查苹果17 256GB", answer="第一轮", url=SEARCH)]
        reply = """{"goal":"find prices","task_type":"shopping","keywords":"苹果17 512GB",
                    "resolved_task":"查苹果17 512GB的价格","reason":"follow-up"}"""
        with patch.object(planner.siliconflow, "complete", AsyncMock(return_value=reply)) as complete:
            update = finish(planner.planner_node({"task": "那512GB呢", "conversation": history}))
        self.assertIn("查苹果17 256GB", complete.await_args.args[1])
        self.assertEqual(update["resolved_task"], "查苹果17 512GB的价格")
        self.assertIn("512GB", update["browser_url"])
        self.assertNotEqual(update["browser_url"], SEARCH)

    def test_explaining_previous_result_routes_to_answer_without_browser_content(self):
        state = {
            "task": "国补后是什么意思？",
            "task_type": "conversation",
            "conversation": [ConversationTurn(task="查苹果17", answer="页面显示国补后 5491.38 元。", url=SEARCH)],
        }
        self.assertEqual(route_after_planner(state), "answer")
        self.assertEqual(route_after_planner({"task_type": "shopping"}), "browser_skill")
        self.assertEqual(route_after_planner({"task_type": "informational"}), "browser_skill")
        with patch.object(answer.siliconflow, "complete", AsyncMock(return_value="解释")) as complete:
            self.assertEqual(finish(answer.answer_node(state))["final_answer"], "解释")
        self.assertIn("5491.38", complete.await_args.args[1])

    def test_two_browser_turns_own_one_context_until_session_closes(self):
        context = MagicMock(close=AsyncMock())
        page = MagicMock(goto=AsyncMock(), url=SEARCH)
        page.is_closed.return_value = False
        context.pages = [page]
        browser = cascade.BrowserCascade(reuse_taobao_session=True)
        with patch.object(cascade, "async_playwright") as playwright, \
             patch.object(browser, "_wait_for_taobao_login", AsyncMock(return_value=None)) as check_login, \
             patch.object(browser, "_launch_taobao_context", AsyncMock(return_value=context)) as launch, \
             patch.object(browser, "_run_browser_layers", AsyncMock(return_value=cascade.CascadeResult(False, "blocked", "", SEARCH))) as layers:
            self.assertIsNone(finish(browser.prepare_taobao_login()))
            finish(browser.run(SEARCH, "first"))
            finish(browser.run(SEARCH, "second"))
            context.close.assert_not_awaited()
            self.assertEqual(layers.await_count, 2)
            self.assertTrue(all(call.kwargs["page"] is page for call in layers.await_args_list))
            check_login.assert_awaited_once_with(page, keep_waiting=True)
            finish(browser.close())
        launch.assert_awaited_once()
        context.close.assert_awaited_once()
        playwright.return_value.__aexit__.assert_awaited_once()

    def test_task_prompt_is_skipped_when_startup_login_is_not_confirmed(self):
        with patch.object(main.console, "input", return_value="exit") as read, \
             patch.object(main, "build_graph"), patch.object(main, "BrowserCascade") as browser, \
             patch.object(main.asyncio, "Runner") as runner:
            browser.return_value.close = AsyncMock()
            browser.return_value.prepare_taobao_login = AsyncMock(return_value="未确认登录")
            runner.return_value.__enter__.return_value.run.side_effect = finish
            with self.assertRaises(SystemExit) as stopped:
                main.run_interactive()
        self.assertEqual(stopped.exception.code, 1)
        read.assert_not_called()
        browser.return_value.close.assert_awaited_once()
