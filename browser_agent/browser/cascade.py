"""分层取页策略，改编自 S9SharedCode 的 BrowserSkill。

顺序为 HTTP 正文提取、Playwright 文本元素驱动、Playwright 截图驱动。
淘宝搜索使用可见的持久化浏览器，供用户手动登录后继续取页。
"""
from __future__ import annotations

import asyncio
import re
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlsplit

import httpx
import trafilatura
from playwright.async_api import (
    BrowserContext, BrowserType, Error as PlaywrightError, Page, TimeoutError as PlaywrightTimeout, async_playwright,
)

from .llm_client import LLMClient
from .driver import A11yDriver, DriverConfig, DriverResult, SetOfMarksDriver
from .taobao_offers import parse_cards, read_search_cards, verify_shops


# 识别需要停止的访问拦截页面。
_GATEWAY_BLOCK_MARKERS = (
    ("captcha",    "Let's confirm you are human"),
    ("captcha",    "Enter the characters you see below"),
    ("captcha",    "Robot Check"),
    ("captcha",    "Please verify you are a human"),
    ("hcaptcha",   'class="h-captcha"'),
    ("hcaptcha",   "data-hcaptcha-widget-id"),
    ("recaptcha",  'class="g-recaptcha"'),
    ("recaptcha",  "g-recaptcha-response"),
    ("cloudflare", "Checking your browser before accessing"),
    ("cloudflare", "cf-browser-verification"),
    ("cloudflare", "cf-challenge-running"),
    ("login_wall", "You must be logged in"),
    ("login_wall", "Sign in to continue"),
    ("login_wall", "Please log in to continue"),
)


def detect_gateway_block(html: str, url: str = "") -> str | None:
    # 逐项查找标记，返回第一个命中的拦截类别。
    if urlsplit(url).hostname in {"login.taobao.com", "login.tmall.com"}:
        return "login_wall"
    if not html:
        return None
    h = html.lower()
    for kind, needle in _GATEWAY_BLOCK_MARKERS:
        if needle.lower() in h:
            return kind
    return None


_TAOBAO_LOGIN_PROMPT = re.compile(r"^(?:密码登录|短信登录|扫码登录|请重新登录)$")
_TAOBAO_VERIFICATION_PROMPT = re.compile(
    r"请完成安全验证|请完成验证|请进行安全验证|访问过于频繁|拖动(?:下方)?滑块"
)
_TAOBAO_VERIFICATION_REJECTED = re.compile(r"验证失败[，,]\s*点击框体重试")
_TAOBAO_ENTRY = "https://s.taobao.com/"
_TAOBAO_ENTRY_HOSTS = {"s.taobao.com", "www.taobao.com", "taobao.com"}
_TAOBAO_ACCOUNT_SETTINGS = re.compile(r"^(?:账号管理|账户管理)$")
_TAOBAO_SIGN_OUT = re.compile(r"^(?:退出|退出登录)$")
_TAOBAO_SIGN_IN_LINK = re.compile(r"^(?:亲[，,]?\s*)?请登录$|^你好[，,]?\s*请登录$")
_TAOBAO_ACCOUNT_LINK = 'a[href*="i.taobao.com/my_taobao"], #J_SiteNavLogin a[href*="my_taobao"]'
_TAOBAO_PROFILE = Path(__file__).resolve().parents[2] / ".browser-profile" / "taobao"
_TAOBAO_LOAD_SECONDS = 30
_TAOBAO_LOGIN_SECONDS = 120
_TAOBAO_WINDOW_CLOSED = "淘宝浏览器窗口已关闭，本次任务已结束。"


async def _taobao_login_visible(page: Page) -> bool:
    if detect_gateway_block("", page.url) == "login_wall":
        return True
    return await _taobao_frame_prompt_visible(page, _TAOBAO_LOGIN_PROMPT)


async def _taobao_frame_prompt_visible(page: Page, pattern: re.Pattern[str]) -> bool:
    # 登录和验证弹窗可能位于 iframe，且搜索页的地址栏保持不变。
    for frame in page.frames:
        try:
            for prompt in await frame.get_by_text(pattern).all():
                if await prompt.is_visible():
                    return True
        except PlaywrightError:
            if not frame.is_detached():
                raise
    return False


async def _taobao_account_menu_visible(page: Page) -> bool:
    if (await _taobao_frame_prompt_visible(page, _TAOBAO_ACCOUNT_SETTINGS)
            and await _taobao_frame_prompt_visible(page, _TAOBAO_SIGN_OUT)):
        return True
    # 菜单收起时，只接受与可见账号入口同组的账号管理及真实退出链接。
    return await page.evaluate(
        r"""accountSelector => {
            const linkedLogout = el => {
                if (!/^(退出|退出登录)$/.test(el.textContent.trim()) || !el.href) return false;
                let url;
                try { url = new URL(el.href, location.href); } catch { return false; }
                return url.protocol === 'https:' &&
                    /(?:^|\.)(?:taobao|tmall)\.com$/.test(url.hostname) &&
                    /\/(?:logout|signout)(?:[./_-]|$)/i.test(url.pathname);
            };
            for (const account of document.querySelectorAll(accountSelector)) {
                if (!account.getClientRects().length ||
                    getComputedStyle(account).visibility !== 'visible') continue;
                for (let group = account.parentElement, depth = 0;
                     group && group !== document.body && depth < 4;
                     group = group.parentElement, depth++) {
                    const links = [...group.querySelectorAll('a[href]')];
                    if (links.length > 12) break;
                    if (links.some(el => /^(账号管理|账户管理)$/.test(el.textContent.trim())) &&
                        links.some(linkedLogout)) return true;
                }
            }
            return false;
        }""",
        _TAOBAO_ACCOUNT_LINK,
    )


async def _taobao_challenge(page: Page) -> tuple[str | None, bool]:
    body = await page.inner_text("body", timeout=1000)
    block = detect_gateway_block(body, page.url)
    rejected = bool(_TAOBAO_VERIFICATION_REJECTED.search(body)) or await _taobao_frame_prompt_visible(
        page, _TAOBAO_VERIFICATION_REJECTED,
    )
    verification = (rejected or (block is not None and block != "login_wall")
                    or bool(_TAOBAO_VERIFICATION_PROMPT.search(body))
                    or await _taobao_frame_prompt_visible(page, _TAOBAO_VERIFICATION_PROMPT))
    if verification:
        return "验证", rejected
    if block == "login_wall" or await _taobao_login_visible(page):
        return "登录", False
    return None, False


def _taobao_page_is_changing(exc: PlaywrightError) -> bool:
    return isinstance(exc, PlaywrightTimeout) or any(marker in str(exc).lower() for marker in (
        "execution context was destroyed", "cannot find context with specified id",
        "frame was detached", "page is navigating",
    ))


async def _taobao_products_visible(page: Page) -> bool:
    # 同一个商品卡片必须同时有可见标题和价格，避免把导航栏或筛选项当作商品。
    cards = page.locator(
        '[class*="doubleCardWrapper"], [class*="singleCardWrapper"], '
        'a[href*="item.taobao.com/item.htm"], a[href*="detail.tmall.com/item.htm"]'
    )
    return await cards.evaluate_all(
        r"""cards => cards.some(card => {
            const visible = el => el.getClientRects().length > 0 &&
                getComputedStyle(el).visibility === 'visible';
            if (!visible(card)) return false;
            const text = card.innerText;
            const price = /[¥￥]\s*\d|\d(?:[.,]\d+)*\s*元/;
            const priceNodes = [...card.querySelectorAll('[class*="price" i]')];
            const titleNodes = [...card.querySelectorAll('[class*="title" i]')];
            const hasTitle = titleNodes.some(el => visible(el) && /\p{L}/u.test(el.innerText)) ||
                text.split('\n').some(line => /\p{L}/u.test(line) && !price.test(line) && line.trim().length >= 4);
            return hasTitle && (price.test(text) || priceNodes.some(el =>
                visible(el) && /\d/.test(el.innerText) && /price(?:int|text|value)/i.test(el.className)));
        })"""
    )


# 直接请求和 HTTP 正文提取。
_UA = "Mozilla/5.0 (compatible; BrowserAgent/1.0)"


async def _fetch_html(url: str, timeout: float = 30.0) -> tuple[str, str]:
    """请求页面并返回响应 HTML 和重定向后的实际网址。"""
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=True,
        headers={"User-Agent": _UA},
    ) as c:
        r = await c.get(url)
        r.raise_for_status()
        return r.text, str(r.url)


def _trafilatura_extract(html: str) -> str:
    # 提取正文时保留链接。无正文时统一返回空串。
    text = trafilatura.extract(
        html, include_links=True, include_formatting=False, favor_recall=True,
    )
    return (text or "").strip()


def _is_useful_extract(content: str, goal: str) -> bool:
    """读取静态页面时，将已提取的正文交给问答节点判断信息是否足够。"""
    if not content.strip():
        return False
    interactive_verbs = ("click", "fill", "select", "type", "drag",
                         "filter", "sort", "submit", "navigate", "search",
                         "点击", "滚动", "展开", "填写", "筛选", "排序", "提交")
    if any(v in goal.lower() for v in interactive_verbs):
        return False
    return True


# 取页结果的数据结构。
@dataclass
class CascadeResult:
    success: bool
    path: str           # 当前使用的取页方式或失败状态
    content: str        # 供商品提取或问答使用的正文
    final_url: str
    actions: list[dict] = field(default_factory=list)
    error: str | None = None
    taobao_offers: list[dict] | None = None


# 按低成本到高成本顺序选择取页策略。
class BrowserCascade:
    def __init__(
        self,
        *,
        max_steps_a11y: int = 15,
        max_steps_vision: int = 12,
        artifacts_dir: Optional[str] = None,
        taobao_profile_dir: Path = _TAOBAO_PROFILE,
        reuse_taobao_session: bool = False,
    ):
        # 两种浏览器驱动分别限制最大动作轮数。可选目录保存调试用截图和元素列表。
        self.max_steps_a11y = max_steps_a11y
        self.max_steps_vision = max_steps_vision
        self.artifacts_dir = artifacts_dir
        self.taobao_profile_dir = taobao_profile_dir
        self._client = LLMClient()
        self._session = AsyncExitStack() if reuse_taobao_session else None
        self._taobao_context: BrowserContext | None = None
        self._taobao_page: Page | None = None
        self._taobao_login_confirmed = False

    async def close(self) -> None:
        if self._session is not None:
            await self._session.aclose()
        self._taobao_context = None
        self._taobao_page = None
        self._taobao_login_confirmed = False

    @asynccontextmanager
    async def _open_taobao_browser(self):
        async with async_playwright() as playwright:
            context = await self._launch_taobao_context(playwright.chromium)
            try:
                yield context
            finally:
                await context.close()
                self._taobao_login_confirmed = False

    def _forget_taobao_browser(self, context: BrowserContext) -> None:
        if self._taobao_context is context:
            self._taobao_context = None
            self._taobao_page = None
            self._taobao_login_confirmed = False

    @asynccontextmanager
    async def _taobao_browser(self):
        if self._session is None:
            async with self._open_taobao_browser() as context:
                yield context
            return

        if self._taobao_context is None:
            # 上一个窗口若被手动关闭，先清理它的 Playwright，再按需打开。
            await self._session.aclose()
            self._taobao_context = await self._session.enter_async_context(self._open_taobao_browser())
            self._taobao_context.once("close", self._forget_taobao_browser)
        yield self._taobao_context

    async def _taobao_search_page(self, context: BrowserContext) -> Page:
        if self._taobao_page is not None:
            if not self._taobao_page.is_closed():
                return self._taobao_page
            # 用户关闭了搜索标签时，另开一张，保留他们自己打开的标签。
            page = await context.new_page()
        else:
            page = context.pages[0] if context.pages else await context.new_page()
            print(f"[cascade] 淘宝浏览器配置：{self.taobao_profile_dir}")
        if self._session is not None:
            self._taobao_page = page
        return page

    async def prepare_taobao_login(self) -> str | None:
        """在接受淘宝问题前，使用后续搜索会复用的窗口确认登录。"""
        try:
            async with self._taobao_browser() as context:
                page = await self._taobao_search_page(context)
                return await self._ensure_taobao_login(page, keep_waiting=self._session is not None)
        except PlaywrightError as exc:
            return self._taobao_browser_failure(exc)

    async def _ensure_taobao_login(self, page: Page, *, keep_waiting: bool = False) -> str | None:
        if self._taobao_login_confirmed:
            # 如果本页已经明确显示退出后的登录入口，先恢复会话再重新提交商品查询。
            if not (await _taobao_login_visible(page) or
                    await _taobao_frame_prompt_visible(page, _TAOBAO_SIGN_IN_LINK)):
                return None
            self._taobao_login_confirmed = False
        try:
            await self._navigate(page, _TAOBAO_ENTRY, timeout_ms=_TAOBAO_LOAD_SECONDS * 1000)
        except PlaywrightTimeout:
            pass  # 页面已打开时仍可继续检查账号菜单。
        note = await self._wait_for_taobao_login(page, keep_waiting=keep_waiting)
        self._taobao_login_confirmed = note is None
        return note

    async def _wait_for_taobao_login(self, page: Page, *, keep_waiting: bool = False) -> str | None:
        print(
            "[cascade] 正在确认淘宝登录状态。若页面提示登录，请在当前窗口手动扫码。"
            "登录后如仍在等待，可将鼠标移到左上角账号菜单。",
            flush=True,
        )
        deadline = time.monotonic() + _TAOBAO_LOGIN_SECONDS
        last_step = None
        visited_account_links = False
        returned_to_entry = False
        while not page.is_closed():
            step = None
            try:
                step, _ = await _taobao_challenge(page)
                current = urlsplit(page.url)
                at_entry = (
                    current.scheme == "https" and current.hostname in _TAOBAO_ENTRY_HOSTS
                    and current.path in {"", "/", "/search", "/index.htm", "/index.html"}
                    and not parse_qs(current.query).get("q")
                )
                if not step and at_entry:
                    if await _taobao_account_menu_visible(page):
                        print("[cascade] 已确认淘宝登录，可以开始查价。", flush=True)
                        return None
                    if await _taobao_frame_prompt_visible(page, _TAOBAO_SIGN_IN_LINK):
                        step = "登录"
                if step:
                    if step != last_step:
                        print(f"[cascade] 淘宝入口需要{step}。请在当前窗口手动操作。", flush=True)
                    visited_account_links = False
                    last_step = step
                elif at_entry:
                    if not visited_account_links:
                        for link in (await page.locator(_TAOBAO_ACCOUNT_LINK).all())[:3]:
                            if await link.is_visible():
                                visited_account_links = True
                                try:
                                    await link.hover(timeout=600)
                                except PlaywrightTimeout:
                                    continue
                                if await _taobao_account_menu_visible(page):
                                    print("[cascade] 已确认淘宝登录，可以开始查价。", flush=True)
                                    return None
                elif (last_step and not returned_to_entry and current.hostname
                      and (current.hostname == "taobao.com" or current.hostname.endswith(".taobao.com"))):
                    remaining_ms = round((deadline - time.monotonic()) * 1000)
                    if remaining_ms > 0:
                        returned_to_entry = True
                        await self._navigate(page, _TAOBAO_ENTRY, timeout_ms=min(remaining_ms, 10000))
            except PlaywrightError as exc:
                if page.is_closed():
                    return _TAOBAO_WINDOW_CLOSED
                if not _taobao_page_is_changing(exc):
                    raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if not keep_waiting:
                    if step == "验证":
                        return "淘宝入口安全验证尚未通过，未确认登录。"
                    return "未能在淘宝入口确认登录。请在项目浏览器里登录，并确认账号菜单显示「账号管理」和「退出」。"
                print(
                    "[cascade] 仍未确认淘宝入口登录。当前窗口会保留；若已登录，请展开左上角账号菜单。"
                    "按 Ctrl+C 可结束等待。",
                    flush=True,
                )
                deadline = time.monotonic() + _TAOBAO_LOGIN_SECONDS
                remaining = _TAOBAO_LOGIN_SECONDS
            await asyncio.sleep(min(1.0, remaining))
        return _TAOBAO_WINDOW_CLOSED

    @staticmethod
    def _taobao_browser_failure(exc: PlaywrightError) -> str:
        print(f"[cascade] 淘宝浏览器访问失败：{exc}")
        detail = str(exc).lower()
        if any(marker in detail for marker in (
            "processsingleton", "existing browser session", "profile is in use", "singletonlock",
        )):
            return "淘宝浏览器配置正在使用，请关闭另一个比价浏览器后重试。"
        if "has been closed" in detail:
            return _TAOBAO_WINDOW_CLOSED
        return "无法访问淘宝，请查看上方的浏览器错误。"

    async def run(
        self, url: str, goal: str, *, min_price: float | None = None,
        max_price: float | None = None, max_price_inclusive: bool = True,
    ) -> CascadeResult:
        print(f"[cascade] url  : {url}")
        print(f"[cascade] goal : {goal}")

        target = urlsplit(url)
        if target.hostname == "s.taobao.com" and target.path == "/search":
            # 淘宝搜索直接使用有登录状态的页面，避免匿名 HTTP 请求先返回登录拦截。
            return await self._run_taobao(url, goal, min_price, max_price, max_price_inclusive)

        # 第一步直接请求页面。有可用正文即返回，需要操作时继续进入浏览器。
        print("[cascade] layer1: fetching HTML via httpx ...")
        layer1_error: str | None = None
        html, final_url = "", url
        try:
            html, final_url = await _fetch_html(url)
            print(f"[cascade] layer1: fetch ok — {len(html)} chars")
        except Exception as exc:
            layer1_error = str(exc)
            print(f"[cascade] layer1: fetch failed — {layer1_error}")

        if html:
            block = detect_gateway_block(html, final_url)
            if block:
                print(f"[cascade] layer1: gateway block → {block!r}")
                return CascadeResult(
                    success=False, path="blocked",
                    content=f"blocked: {block}",
                    final_url=final_url,
                )
            content = _trafilatura_extract(html)
            useful = _is_useful_extract(content, goal)
            print(f"[cascade] layer1: extract → {len(content)} chars, useful={useful}")
            if useful:
                print("[cascade] layer1: ✓ sufficient — returning extract")
                return CascadeResult(
                    success=True, path="extract",
                    content=content, final_url=final_url,
                )
            print("[cascade] layer1: insufficient — escalating to a11y")
        else:
            print("[cascade] layer1: no HTML — escalating to a11y")

        return await self._run_browser_layers(url, goal, layer1_error=layer1_error)

    async def _run_browser_layers(
        self, url: str, goal: str, *, page: Page | None = None,
        layer1_error: str | None = None, search_deadline: float | None = None,
    ) -> CascadeResult:
        # 第二步用文本元素清单驱动页面。成功后形成取页结果。
        print("[cascade] layer2b: running A11yDriver ...")
        a11y_result = await self._drive(
            A11yDriver, url, goal, self.max_steps_a11y, page=page, search_deadline=search_deadline,
        )
        print(f"[cascade] layer2b: done — success={a11y_result.success}  "
              f"note={a11y_result.note!r}")

        if a11y_result.terminal_failure:
            print(f"[cascade] layer2b: page unavailable — {a11y_result.note}")
            return CascadeResult(
                success=False, path="blocked",
                content=a11y_result.note,
                final_url=getattr(a11y_result, "final_url", url),
            )

        if a11y_result.success:
            print("[cascade] layer2b: ✓ a11y succeeded")
            return CascadeResult(
                success=True, path="a11y",
                content=getattr(a11y_result, "extracted", "") or "",
                final_url=getattr(a11y_result, "final_url", url),
                actions=getattr(a11y_result, "actions", []),
            )
        print("[cascade] layer2b: a11y failed — escalating to vision")

        # 第三步用带编号的截图辅助操作，作为文本驱动失败后的备用策略。
        print("[cascade] layer3: running SetOfMarksDriver ...")
        vis_result = await self._drive(SetOfMarksDriver, url, goal, self.max_steps_vision, page=page)
        print(f"[cascade] layer3: done — success={vis_result.success}  "
              f"note={vis_result.note!r}")

        if vis_result.terminal_failure:
            print(f"[cascade] layer3: page unavailable — {vis_result.note}")
            return CascadeResult(
                success=False, path="blocked",
                content=vis_result.note,
                final_url=getattr(vis_result, "final_url", url),
            )

        if vis_result.success:
            print("[cascade] layer3: ✓ vision succeeded")
            return CascadeResult(
                success=True, path="vision",
                content=getattr(vis_result, "extracted", "") or "",
                final_url=getattr(vis_result, "final_url", url),
                actions=getattr(vis_result, "actions", []),
            )

        # 所有策略用尽后，优先向上游返回最后一个可用错误说明。
        last_err = vis_result.note or a11y_result.note or layer1_error or "all layers exhausted"
        print(f"[cascade] ✗ all layers exhausted — {last_err}")
        return CascadeResult(
            success=False, path="blocked",
            content=f"All layers exhausted: {last_err}",
            final_url=url,
            error=last_err,
        )

    async def _run_taobao(
        self, url: str, goal: str, min_price: float | None, max_price: float | None,
        max_price_inclusive: bool,
    ) -> CascadeResult:
        try:
            async with self._taobao_browser() as context:
                page = await self._taobao_search_page(context)
                try:
                    login_note = await self._ensure_taobao_login(page)
                    if login_note:
                        return CascadeResult(False, "blocked", login_note, page.url)
                    deadline = time.monotonic() + _TAOBAO_LOAD_SECONDS
                    try:
                        await self._navigate(page, url, timeout_ms=_TAOBAO_LOAD_SECONDS * 1000)
                    except PlaywrightTimeout:
                        pass  # 初始导航超时后仍检查是否已经出现登录或商品。
                    result = await self._run_browser_layers(url, goal, page=page, search_deadline=deadline)
                    if result.success:
                        await self._collect_taobao_offers(page, url, result, min_price, max_price, max_price_inclusive)
                    return result
                except PlaywrightError as exc:
                    if page.is_closed() or "target closed" in str(exc).lower():
                        return CascadeResult(False, "blocked", _TAOBAO_WINDOW_CLOSED, page.url)
                    print(f"[cascade] 淘宝浏览器访问失败：{exc}")
                    return CascadeResult(False, "blocked", "淘宝浏览器访问失败，请查看上方的错误。", page.url)
        except PlaywrightError as exc:
            return CascadeResult(False, "blocked", self._taobao_browser_failure(exc), url)

    async def _collect_taobao_offers(
        self, page: Page, url: str, result: CascadeResult, min_price: float | None,
        max_price: float | None, max_price_inclusive: bool,
    ) -> None:
        result.taobao_offers = []
        search_term = parse_qs(urlsplit(url).query).get("q", [""])[0]
        try:
            offers = parse_cards(await read_search_cards(page), search_term)
        except PlaywrightError as exc:
            print(f"[cascade] 淘宝报价采集失败：{type(exc).__name__}")
            return
        if not offers:
            return

        offers = [
            offer for offer in offers
            if (min_price is None or offer.price >= min_price)
            and (max_price is None or offer.price < max_price
                 or (max_price_inclusive and offer.price == max_price))
        ]
        try:
            await verify_shops(page, offers)
        except PlaywrightError as exc:
            print(f"[cascade] 淘宝店铺核验未完成：{type(exc).__name__}")
        result.taobao_offers = [asdict(offer) for offer in offers]
        for offer in result.taobao_offers:
            offer.pop("detail_url", None)
        print(f"[cascade] 淘宝报价 {len(offers)} 条，已核验店铺 {sum(bool(offer.shop) for offer in offers)} 条。")

    async def _launch_taobao_context(self, chromium: BrowserType) -> BrowserContext:
        options = {
            "headless": False,
            "chromium_sandbox": True,
            "locale": "zh-CN",
            "viewport": {"width": 1366, "height": 900},
        }
        try:
            return await chromium.launch_persistent_context(self.taobao_profile_dir, **options)
        except PlaywrightError as exc:
            if sys.platform != "win32" or "Executable doesn't exist at" not in str(exc):
                raise
        print("[cascade] 缺少 Playwright 有窗口版 Chromium，使用 Microsoft Edge。")
        return await chromium.launch_persistent_context(self.taobao_profile_dir, channel="msedge", **options)

    async def _wait_for_taobao_search(
        self, page: Page, url: str, artifacts_dir: str | None, *, deadline: float | None = None,
    ) -> str | None:
        search = urlsplit(url)
        keywords = parse_qs(search.query).get("q")
        if deadline is None:
            deadline = time.monotonic() + _TAOBAO_LOAD_SECONDS
        manual_step = ""
        returned_to_search = False
        verification_was_rejected = False

        while not page.is_closed():
            try:
                step, rejected = await _taobao_challenge(page)
                current = urlsplit(page.url)
                on_search = (current.hostname == search.hostname and current.path == search.path
                             and parse_qs(current.query).get("q") == keywords)
                results_visible = not step and on_search and await _taobao_products_visible(page)
            except PlaywrightError as exc:
                if page.is_closed():
                    return _TAOBAO_WINDOW_CLOSED
                if not _taobao_page_is_changing(exc):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(1.0, remaining))
                continue  # 手动登录提交后可能正在切换文档，继续等跳转。

            if step:
                if step == "登录":
                    self._taobao_login_confirmed = False
                if step == "验证" and self._taobao_login_confirmed:
                    step_notice = "已确认登录，淘宝搜索仍要求安全验证"
                elif step == "登录":
                    step_notice = "淘宝搜索需要重新登录，当前问题会保留"
                else:
                    step_notice = "淘宝搜索需要安全验证"
                if not manual_step:
                    deadline = time.monotonic() + _TAOBAO_LOGIN_SECONDS
                    print(f"[cascade] {step_notice}。请在已打开的淘宝浏览器窗口中操作"
                          f"，程序将在 {_TAOBAO_LOGIN_SECONDS} 秒内等待商品结果。", flush=True)
                    # 测试代码：记录弹窗，遮住页面和嵌入框架中的表单字段。
                    filename = "login_required.png" if step == "登录" else "verification_required.png"
                    await self._save_test_screenshot(page, artifacts_dir, filename, mask_inputs=True)
                elif step != manual_step:
                    print(f"[cascade] {step_notice}，请在同一个浏览器窗口中继续操作。", flush=True)
                manual_step = step
                if rejected and not verification_was_rejected:
                    print("[cascade] 淘宝页面报告滑块验证失败。程序将继续等待网页通过验证。", flush=True)
                verification_was_rejected = rejected
            elif results_visible:
                if manual_step:
                    print("[cascade] 淘宝商品与价格已出现，继续比价。")
                return None
            elif not on_search and manual_step and not returned_to_search and current.hostname and (
                current.hostname == "taobao.com" or current.hostname.endswith(".taobao.com")
                or current.hostname == "tmall.com" or current.hostname.endswith(".tmall.com")
            ):
                timeout_ms = round((deadline - time.monotonic()) * 1000)
                if timeout_ms > 0:
                    returned_to_search = True
                    try:
                        await self._navigate(page, url, timeout_ms=min(timeout_ms, 30000))
                    except PlaywrightTimeout:
                        pass  # 页面可能已经跳转，下一轮继续检查结果。

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if rejected:
                    return "淘宝页面仍显示滑块验证失败，未能获取商品价格。"
                if step and manual_step:
                    return f"淘宝{manual_step}超时，未能获取商品价格。"
                await self._save_test_screenshot(page, artifacts_dir, "loading_timeout.png")
                if manual_step:
                    return f"淘宝{manual_step}提示已消失，但等待超时，未见可用于比价的商品和价格。"
                return "淘宝搜索页加载超时，未见可用于比价的商品和价格。"
            await asyncio.sleep(min(1.0, remaining))
        if page.is_closed():
            return _TAOBAO_WINDOW_CLOSED
        if manual_step:
            return f"淘宝{manual_step}后页面未能及时加载，未获取商品价格。"
        return "淘宝搜索页加载超时，未获取商品价格。"

    @staticmethod
    async def _save_test_screenshot(
        page: Page, artifacts_dir: str | None, filename: str, *, mask_inputs: bool = False,
    ) -> None:
        if not artifacts_dir:
            return
        path = Path(artifacts_dir) / filename
        try:
            masks = [frame.locator("input, textarea") for frame in page.frames] if mask_inputs else []
            await page.screenshot(path=path, timeout=5000, mask=masks)
            print(f"[cascade] test screenshot: {path}")
        except (PlaywrightError, OSError) as exc:
            print(f"[cascade] test screenshot failed: {exc}")

    @staticmethod
    async def _navigate(page: Page, url: str, *, timeout_ms: int = 45000) -> None:
        print(f"[cascade] navigating to {url} ...")
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        print(f"[cascade] loaded — {page.url}")

    async def _drive(
        self, DriverCls, url: str, goal: str, max_steps: int, *,
        page: Page | None = None, search_deadline: float | None = None,
    ):
        # 按驱动模式分开保存测试截图和元素清单。
        artifacts_dir = None
        if self.artifacts_dir:
            sub = Path(self.artifacts_dir) / DriverCls.LAYER_NAME
            sub.mkdir(parents=True, exist_ok=True)
            artifacts_dir = str(sub)
            print(f"[cascade] {DriverCls.LAYER_NAME} test artifacts: {sub}")

        if page is not None:
            note = await self._wait_for_taobao_search(page, url, artifacts_dir, deadline=search_deadline)
            if note:
                out = DriverResult(success=False, note=note, terminal_failure=True)
                out.final_url = page.url
                return out
            observe_goal = f"{goal}\nThis is a signed-in shopping session. Only observe the page and signal done."
            return await self._run_driver(DriverCls, page, observe_goal, max_steps, artifacts_dir, read_only=True)

        # 其他页面沿用临时浏览器。淘宝搜索由 _run_taobao 持有浏览器生命周期。
        parsed_url = urlsplit(url)
        host = parsed_url.hostname or ""
        locale = "zh-CN" if host.endswith((".taobao.com", ".tmall.com")) else "en-US"
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            ctx = await browser.new_context(
                viewport={"width": 1366, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                locale=locale,
            )
            await ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            )
            page = await ctx.new_page()
            try:
                await self._navigate(page, url)
                # 渲染后再次判断是否出现登录或验证页面。命中时返回失败状态。
                rendered_html = await page.content()
                block = detect_gateway_block(rendered_html, page.url)
                if block:
                    print(f"[cascade._drive] {DriverCls.__name__}: gateway block → {block!r}")
                    out = DriverResult(
                        success=False,
                        note=f"gateway_blocked ({block}) at {page.url}",
                        terminal_failure=True,
                    )
                    out.final_url = page.url
                    return out

                await asyncio.sleep(1.0)
                return await self._run_driver(DriverCls, page, goal, max_steps, artifacts_dir)
            # 正常完成或出现异常，都关闭本次创建的浏览器。
            finally:
                await browser.close()

    async def _run_driver(
        self, DriverCls, page: Page, goal: str, max_steps: int, artifacts_dir: str | None, *,
        read_only: bool = False,
    ):
        # 把操作目标、动作上限和失败上限传入当前驱动。
        cfg = DriverConfig(
            goal=goal, max_steps=max_steps, max_failures=3, artifacts_dir=artifacts_dir, read_only=read_only,
        )
        drv = DriverCls(page, self._client, cfg)
        result = await drv.run()

        result.final_url = page.url
        result.extracted = ""
        result.actions = [
            {"turn": s.turn, "actions": s.actions, "outcome": s.outcome}
            for s in drv.steps
        ]
        result.turns = len(drv.steps)

        # 只采集驱动结束时的页面正文，较短时回退到 body 文本。
        if result.success:
            try:
                page_html = await page.content()
                traf = _trafilatura_extract(page_html)
                if len(traf) >= 500:
                    result.extracted = traf[:15000]
                    print(f"[cascade._drive] extraction=trafilatura {len(result.extracted)} chars")
                else:
                    inner = await page.inner_text("body")
                    result.extracted = inner[:15000]
                    print(f"[cascade._drive] extraction=inner_text {len(result.extracted)} chars")
            except Exception as exc:
                print(f"[cascade._drive] extraction failed — {exc}")
        return result
