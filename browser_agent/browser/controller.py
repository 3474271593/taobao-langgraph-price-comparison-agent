# 旧节点用的 Playwright 会话管理器。主流程的窗口和上下文由 cascade.py 创建。
from playwright.async_api import async_playwright, Browser, Page, Playwright, BrowserContext


class BrowserController:
    """为旧执行和视觉节点提供共享的 Playwright 页面。"""

    _playwright: Playwright | None = None
    _browser: Browser | None = None
    _context: BrowserContext | None = None
    _page: Page | None = None

    @classmethod
    async def get_page(cls) -> Page:
        # 第一次要用页面时才启动浏览器。后续调用共享该标签页。
        if cls._page is None:
            await cls._start()
        return cls._page

    @classmethod
    async def _start(cls) -> None:
        # 启动 Chromium、创建上下文和一个页面。此处配置属于旧链路。
        cls._playwright = await async_playwright().start()
        cls._browser = await cls._playwright.chromium.launch(
            headless=False,
            args=[
                "--no-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
            ],
        )
        cls._context = await cls._browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        cls._page = await cls._context.new_page()

    @classmethod
    async def close(cls) -> None:
        # 按页面、上下文、浏览器、Playwright 的顺序关闭并清空引用。
        if cls._page:
            await cls._page.close()
            cls._page = None
        if cls._context:
            await cls._context.close()
            cls._context = None
        if cls._browser:
            await cls._browser.close()
            cls._browser = None
        if cls._playwright:
            await cls._playwright.stop()
            cls._playwright = None
