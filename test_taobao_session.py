"""淘宝搜索会话的离线回归测试。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from playwright.async_api import Error as PlaywrightError

from browser_agent.browser import cascade
from browser_agent.browser import driver


SEARCH = "https://s.taobao.com/search?q=test"


def finish(coroutine):
    # 模拟操作均立即完成，因此离线测试无需创建浏览器或网络套接字。
    try:
        coroutine.send(None)
    except StopIteration as done:
        return done.value
    coroutine.close()
    raise AssertionError("Unexpected suspension in the offline test")


class TaobaoSessionTests(TestCase):
    def test_driver_fallback_and_next_run_reuse_the_configured_profile(self):
        with TemporaryDirectory(dir=Path.cwd()) as temp, patch.object(cascade, "async_playwright") as playwright:
            chromium = playwright.return_value.__aenter__.return_value.chromium
            contexts = [MagicMock(), MagicMock()]
            for context in contexts:
                context.pages = [MagicMock(goto=AsyncMock())]
                context.close = AsyncMock()
                context.pages[0].url = SEARCH
                context.pages[0].locator.return_value.evaluate_all = AsyncMock(return_value=[])
            chromium.launch_persistent_context = AsyncMock(side_effect=contexts)
            profile = Path(temp) / "taobao"
            browser = cascade.BrowserCascade(taobao_profile_dir=profile)
            with patch.object(browser, "_drive", new_callable=AsyncMock) as drive, \
                 patch.object(browser, "_wait_for_taobao_login", AsyncMock(return_value=None)):
                drive.side_effect = [
                    cascade.DriverResult(success=False, note="try vision"),
                    cascade.DriverResult(success=True, note="done"),
                    cascade.DriverResult(success=True, note="done"),
                ]
                self.assertEqual(finish(browser.run(SEARCH, "search")).path, "vision")
                self.assertEqual(finish(browser.run(SEARCH, "search")).path, "a11y")
                self.assertIs(drive.await_args_list[0].kwargs["page"], contexts[0].pages[0])
                self.assertIs(drive.await_args_list[1].kwargs["page"], contexts[0].pages[0])
                self.assertIs(drive.await_args_list[2].kwargs["page"], contexts[1].pages[0])
            for context in contexts:
                context.close.assert_awaited_once()
                self.assertEqual(context.pages[0].goto.await_args_list[0].args[0], cascade._TAOBAO_ENTRY)
                self.assertEqual(context.pages[0].goto.await_args.kwargs["timeout"], 30000)
            for call in chromium.launch_persistent_context.await_args_list:
                self.assertEqual(call.args[0], profile)
                self.assertFalse(call.kwargs["headless"])

    def test_home_login_only_accepts_visible_account_settings_and_exit(self):
        page = MagicMock(url=cascade._TAOBAO_ENTRY)
        page.is_closed.return_value = False
        page.evaluate = AsyncMock(return_value=False)
        account = MagicMock(is_visible=AsyncMock(return_value=True), hover=AsyncMock())
        page.locator.return_value.all = AsyncMock(return_value=[account])
        with patch.object(cascade, "_taobao_challenge", AsyncMock(return_value=(None, False))), \
             patch.object(cascade, "_taobao_frame_prompt_visible", AsyncMock(side_effect=[
                 True, False, False, True, True,  # First only settings; after hover both are visible.
             ])):
            result = finish(cascade.BrowserCascade()._wait_for_taobao_login(page))
        self.assertIsNone(result)
        account.hover.assert_awaited_once()

    def test_guest_link_never_counts_as_login(self):
        page = MagicMock(url=cascade._TAOBAO_ENTRY)
        page.is_closed.return_value = False
        page.evaluate = AsyncMock(return_value=False)
        with patch.object(cascade, "_taobao_challenge", AsyncMock(return_value=(None, False))), \
             patch.object(cascade, "_taobao_frame_prompt_visible", AsyncMock(side_effect=[False, True])), \
             patch.object(cascade.time, "monotonic", side_effect=[0, 120]):
            result = finish(cascade.BrowserCascade()._wait_for_taobao_login(page))
        self.assertIn("未能在淘宝入口确认登录", result)
        page.locator.assert_not_called()

    def test_official_home_redirect_accepts_account_menu_before_generic_login_link(self):
        page = MagicMock(url="https://www.taobao.com/index.html")
        page.is_closed.return_value = False
        with patch.object(cascade, "_taobao_challenge", AsyncMock(return_value=(None, False))), \
             patch.object(cascade, "_taobao_account_menu_visible", AsyncMock(return_value=True)), \
             patch.object(cascade, "_taobao_frame_prompt_visible", new_callable=AsyncMock) as other_prompt:
            result = finish(cascade.BrowserCascade()._wait_for_taobao_login(page))
        self.assertIsNone(result)
        other_prompt.assert_not_awaited()

    def test_visible_logout_state_rechecks_home_before_search(self):
        page = MagicMock(url=SEARCH, goto=AsyncMock())
        browser = cascade.BrowserCascade()
        browser._taobao_login_confirmed = True
        with patch.object(cascade, "_taobao_login_visible", AsyncMock(return_value=True)), \
             patch.object(browser, "_wait_for_taobao_login", AsyncMock(return_value=None)) as check:
            self.assertIsNone(finish(browser._ensure_taobao_login(page)))
        self.assertEqual(page.goto.await_args.args[0], cascade._TAOBAO_ENTRY)
        check.assert_awaited_once_with(page, keep_waiting=False)

    def test_interactive_preflight_keeps_the_window_after_reminder(self):
        page = MagicMock(url=cascade._TAOBAO_ENTRY)
        page.is_closed.return_value = False
        with patch.object(cascade, "_taobao_challenge", AsyncMock(side_effect=[("登录", False), (None, False)])), \
             patch.object(cascade, "_taobao_account_menu_visible", AsyncMock(return_value=True)), \
             patch.object(cascade.time, "monotonic", side_effect=[0, 120, 120]), \
             patch.object(cascade.asyncio, "sleep", new_callable=AsyncMock), \
             patch("builtins.print") as output:
            result = finish(cascade.BrowserCascade()._wait_for_taobao_login(page, keep_waiting=True))
        self.assertIsNone(result)
        self.assertTrue(any("当前窗口会保留" in call.args[0] for call in output.call_args_list))

    def test_search_challenge_has_distinct_notice_after_login(self):
        page = MagicMock(url=SEARCH)
        page.is_closed.return_value = False
        browser = cascade.BrowserCascade()
        browser._taobao_login_confirmed = True
        with patch.object(cascade, "_taobao_challenge", AsyncMock(side_effect=[("验证", False), (None, False)])), \
             patch.object(cascade, "_taobao_products_visible", AsyncMock(return_value=True)), \
             patch.object(cascade.asyncio, "sleep", new_callable=AsyncMock), \
             patch("builtins.print") as output:
            result = finish(browser._wait_for_taobao_search(page, SEARCH, None))
        self.assertIsNone(result)
        self.assertTrue(any("已确认登录，淘宝搜索仍要求安全验证" in call.args[0] for call in output.call_args_list))

    def test_login_on_original_page_waits_for_products_after_form_disappears(self):
        page = MagicMock(url=SEARCH)
        page.is_closed.return_value = False
        page.inner_text = AsyncMock(return_value="")
        page.goto = AsyncMock()
        with patch.object(cascade, "_taobao_login_visible", AsyncMock(side_effect=[True, False, False])), \
             patch.object(cascade, "_taobao_products_visible", AsyncMock(side_effect=[False, True])) as products, \
             patch.object(cascade.asyncio, "sleep", new_callable=AsyncMock):
            result = finish(cascade.BrowserCascade()._wait_for_taobao_search(page, SEARCH, None))
        self.assertIsNone(result)
        self.assertEqual(products.await_count, 2)
        page.goto.assert_not_called()

    def test_login_timeout_is_reported_as_login_timeout(self):
        page = MagicMock(url=SEARCH)
        page.is_closed.return_value = False
        page.inner_text = AsyncMock(return_value="")
        with patch.object(cascade, "_taobao_login_visible", AsyncMock(return_value=True)), \
             patch.object(cascade.time, "monotonic", side_effect=[0, 1, 121]), \
             patch.object(cascade.asyncio, "sleep", new_callable=AsyncMock):
            result = finish(cascade.BrowserCascade()._wait_for_taobao_search(page, SEARCH, None))
        self.assertIn("登录超时", result)

    def test_slider_rejection_in_frame_takes_priority_over_login(self):
        page = MagicMock(url=SEARCH)
        page.is_closed.return_value = False
        page.inner_text = AsyncMock(return_value="密码登录")
        frame = MagicMock()
        rejection = MagicMock(is_visible=AsyncMock(return_value=True))
        frame.get_by_text.side_effect = lambda pattern: MagicMock(all=AsyncMock(return_value=(
            [rejection] if pattern.search("验证失败，点击框体重试") else []
        )))
        page.frames = [frame]
        with patch.object(cascade, "_taobao_login_visible", AsyncMock(return_value=True)), \
             patch.object(cascade.time, "monotonic", side_effect=[0, 1, 121]), \
             patch.object(cascade.asyncio, "sleep", new_callable=AsyncMock):
            result = finish(cascade.BrowserCascade()._wait_for_taobao_search(page, SEARCH, None))
        self.assertIn("滑块验证失败", result)

    def test_normal_loading_uses_30_seconds(self):
        page = MagicMock(url=SEARCH)
        page.is_closed.return_value = False
        page.inner_text = AsyncMock(return_value="加载中...")
        with patch.object(cascade, "_taobao_login_visible", AsyncMock(return_value=False)), \
             patch.object(cascade, "_taobao_products_visible", AsyncMock(return_value=False)), \
             patch.object(cascade.time, "monotonic", side_effect=[0, 30]):
            result = finish(cascade.BrowserCascade()._wait_for_taobao_search(page, SEARCH, None))
        self.assertIn("搜索页加载超时", result)

    def test_closed_window_during_wait_is_reported_directly(self):
        page = MagicMock(url=SEARCH)
        page.is_closed.return_value = True
        result = finish(cascade.BrowserCascade()._wait_for_taobao_search(page, SEARCH, None))
        self.assertIn("窗口已关闭", result)
        page.inner_text.assert_not_called()

    def test_wait_recovers_when_login_navigation_replaces_the_document(self):
        page = MagicMock(url=SEARCH)
        page.is_closed.return_value = False
        page.inner_text = AsyncMock(return_value="")
        with patch.object(cascade, "_taobao_login_visible", AsyncMock(side_effect=[
            True, PlaywrightError("Execution context was destroyed"), False,
        ])), patch.object(cascade, "_taobao_products_visible", AsyncMock(return_value=True)), \
             patch.object(cascade.asyncio, "sleep", new_callable=AsyncMock):
            self.assertIsNone(finish(cascade.BrowserCascade()._wait_for_taobao_search(page, SEARCH, None)))

    def test_login_landing_page_returns_to_the_original_search(self):
        page = MagicMock(url="https://login.taobao.com/member/login.jhtml")
        page.is_closed.return_value = False
        page.inner_text = AsyncMock(return_value="")

        async def advance(_seconds):
            page.url = "https://www.taobao.com/" if page.url.startswith("https://login.") else SEARCH

        page.goto = AsyncMock()
        with patch.object(cascade, "_taobao_products_visible", AsyncMock(return_value=True)), \
             patch.object(cascade.asyncio, "sleep", AsyncMock(side_effect=advance)):
            result = finish(cascade.BrowserCascade()._wait_for_taobao_search(page, SEARCH, None))
        self.assertIsNone(result)
        page.goto.assert_awaited_once()
        self.assertEqual(page.goto.await_args.args[0], SEARCH)

    def test_profile_in_use_reports_conflict(self):
        with patch.object(cascade, "async_playwright") as playwright:
            chromium = playwright.return_value.__aenter__.return_value.chromium
            chromium.launch_persistent_context = AsyncMock(
                side_effect=PlaywrightError("Opening in existing browser session.")
            )
            result = finish(cascade.BrowserCascade().run(SEARCH, "search"))
        self.assertEqual(result.path, "blocked")
        self.assertIn("正在使用", result.content)

    def test_windows_falls_back_to_edge_when_headed_chromium_is_missing(self):
        chromium = MagicMock()
        context = MagicMock()
        chromium.launch_persistent_context = AsyncMock(side_effect=[
            PlaywrightError("Executable doesn't exist at chromium.exe"), context,
        ])
        browser = cascade.BrowserCascade()
        with patch.object(cascade.sys, "platform", "win32"):
            self.assertIs(finish(browser._launch_taobao_context(chromium)), context)
        fallback = chromium.launch_persistent_context.await_args
        self.assertEqual(fallback.kwargs["channel"], "msedge")
        self.assertTrue(fallback.kwargs["chromium_sandbox"])
        self.assertEqual(fallback.args[0], browser.taobao_profile_dir)

    def test_taobao_read_only_driver_does_not_dispatch_clicks(self):
        page = MagicMock()
        model = MagicMock()
        agent = driver.BaseDriver(page, model, driver.DriverConfig(goal="search", read_only=True))
        agent._decide = AsyncMock(return_value=({"actions": [{"type": "click", "mark": 7}]}, MagicMock()))
        with patch.object(driver, "enumerate_interactives", new_callable=AsyncMock), \
             patch.object(driver, "_dispatch", new_callable=AsyncMock) as dispatch:
            finish(agent.step(1))
        dispatch.assert_not_called()
