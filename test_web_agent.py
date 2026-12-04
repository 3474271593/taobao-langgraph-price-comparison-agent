import asyncio
import json
import threading
from http.server import ThreadingHTTPServer
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.request import Request, urlopen
from uuid import uuid4

from web_agent import WebAgent
from web_server import make_handler
from browser_agent.browser.cascade import CascadeResult


class WebAgentTests(IsolatedAsyncioTestCase):
    async def test_web_preserves_quotes_for_model_free_follow_up(self):
        agent = WebAgent(MagicMock())
        conversation = uuid4()
        source = "https://s.taobao.com/search?q=iPhone"
        offer = {"product_id": "1", "url": "https://item.taobao.com/item.htm?id=1", "name": "Apple iPhone 17",
                 "specs": "256GB", "price": 5291.38, "price_basis": "页面标价"}
        with patch.object(agent, "run_graph", AsyncMock(return_value={
            "final_answer": "原报告", "browser_url": source, "taobao_offers": [offer], "extracted_items": [offer],
        })):
            await agent.chat(conversation, "帮我找哪个店铺的苹果17便宜")
        with patch("browser_agent.siliconflow.complete", AsyncMock(side_effect=RuntimeError("ConnectError"))) as model:
            result = await agent.chat(conversation, "256GB的多少钱")
        model.assert_not_awaited()
        self.assertEqual(result["status"], "complete")
        self.assertIn("5,291.38", result["answer"])

    async def test_graph_still_reads_a_non_taobao_page_with_mcp_configured(self):
        source = "https://example.org/manual"
        cascade = MagicMock()
        cascade.run = AsyncMock(return_value=CascadeResult(True, "httpx", "按绿色按钮启动设备。", source))
        client = AsyncMock()
        agent = WebAgent(cascade, client)
        plan = json.dumps({"url": source, "goal": "read instructions", "task_type": "informational",
                           "reason": "explicit page"})
        complete = AsyncMock(side_effect=[plan, "按绿色按钮启动设备。"])
        with patch("browser_agent.siliconflow.complete", complete):
            result = await agent.chat(uuid4(), f"读 {source}，告诉我如何启动设备")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["url"], source)
        self.assertIn("按绿色按钮", complete.await_args.args[1])
        cascade.run.assert_awaited_once()
        client.call.assert_not_awaited()

    async def test_http_serves_frontend_and_runs_graph_with_same_conversation(self):
        agent = WebAgent(MagicMock())
        agent.run_graph = AsyncMock(side_effect=[
            {"final_answer": "**已完成**"}, {"final_answer": "这是后续回答"},
        ])
        loop = asyncio.get_running_loop()
        with ThreadingHTTPServer(("127.0.0.1", 0), None) as server:
            port = server.server_port
            server.RequestHandlerClass = make_handler(agent, loop, port)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{port}"
            conversation = str(uuid4())

            def post(task):
                request = Request(origin + "/api/chat",
                                  json.dumps({"task": task, "conversation_id": conversation}).encode(),
                                  {"Content-Type": "application/json", "Origin": origin})
                with urlopen(request, timeout=5) as response:
                    return json.load(response)

            def home():
                with urlopen(origin, timeout=5) as response:
                    return response.read().decode()

            try:
                self.assertIn("对话工作台", await asyncio.to_thread(home))
                reply = await asyncio.to_thread(post, "初次问题")
                self.assertIn("<strong>已完成</strong>", reply["html"])
                await asyncio.to_thread(post, "继续追问")
                state = agent.run_graph.await_args.args[0]
                self.assertEqual(state["conversation"][0]["task"], "初次问题")
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()

    async def test_reopen_and_continue_original_question_without_crossing_sessions(self):
        browser = AsyncMock()
        browser.call.side_effect = [
            {"current_url": "about:blank"},
            {},
            {"url": "https://login.taobao.com/member/login.jhtml", "text": "扫码登录"},
            {"current_url": "about:blank"},
            {},
            {"url": "https://login.taobao.com/member/login.jhtml", "text": "扫码登录"},
            {"running": True},
            {"url": "https://www.taobao.com/", "text": "账号管理"},
            {"likely_logged_in": True, "cookie_names": ["tracknick"]},
            {"success": True, "items": []},
        ]
        agent = WebAgent(MagicMock(), browser)
        first, second = uuid4(), uuid4()
        plan = {
            "browser_url": "https://s.taobao.com/search?q=耳机",
            "task_type": "shopping", "extracted_items": [],
        }

        async def graph(state, backend):
            update = await backend.browse({**state, **plan})
            return {**plan, **update, "final_answer": "查询结果"}

        agent.run_graph = AsyncMock(side_effect=graph)
        pending = await agent.chat(first, "查耳机")
        self.assertEqual(pending["status"], "login_required")
        self.assertEqual((await agent.recover(second, "continue"))["status"], "not_pending")
        self.assertEqual((await agent.recover(first, "reopen"))["status"], "login_required")
        resumed = await agent.recover(first, "continue")
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual(agent.run_graph.await_args.args[0]["task"], "查耳机")

    async def test_browser_disconnect_preserves_task_for_reopening(self):
        browser = AsyncMock()
        browser.call.side_effect = RuntimeError("Target page, context or browser has been closed")
        agent = WebAgent(MagicMock(), browser)
        conversation = uuid4()

        async def graph(state, backend):
            return await backend.browse({**state, "browser_url": "https://s.taobao.com/search?q=耳机"})

        agent.run_graph = AsyncMock(side_effect=graph)
        self.assertEqual((await agent.chat(conversation, "买耳机"))["status"], "window_closed")
        self.assertEqual(agent.pending.question, "买耳机")

    async def test_other_conversation_cannot_take_over_paused_taobao_window(self):
        agent = WebAgent(MagicMock(), AsyncMock())
        first, second = uuid4(), uuid4()
        agent.client.call.side_effect = RuntimeError("Target page, context or browser has been closed")

        async def graph(state, backend):
            return await backend.browse({**state, "browser_url": "https://s.taobao.com/search?q=耳机"})

        agent.run_graph = AsyncMock(side_effect=graph)
        await agent.chat(first, "查耳机")
        self.assertEqual((await agent.chat(second, "查另一款"))["status"], "taobao_busy")
        self.assertEqual((await agent.recover(first, "cancel"))["status"], "cancelled")
        self.assertIsNone(agent.pending)
