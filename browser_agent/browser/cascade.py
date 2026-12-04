"""分层取页策略，改编自 S9SharedCode 的 BrowserSkill。

顺序为 HTTP 正文提取、Playwright 文本元素驱动、Playwright 截图驱动。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import trafilatura
from playwright.async_api import Error as PlaywrightError, Page, async_playwright

from .llm_client import LLMClient
from .driver import A11yDriver, DriverConfig, DriverResult, SetOfMarksDriver
from .taobao_offers import is_taobao_page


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


def detect_gateway_block(html: str) -> str | None:
    # 逐项查找标记，返回第一个命中的拦截类别。
    if not html:
        return None
    h = html.lower()
    for kind, needle in _GATEWAY_BLOCK_MARKERS:
        if needle.lower() in h:
            return kind
    return None


# 直接请求和 HTTP 正文提取。
_UA = "Mozilla/5.0 (compatible; BrowserAgent/1.0)"
_TAOBAO_REQUIRED = "淘宝链接需要通过 JD-Taobao-MCP 查询。"


class _TaobaoRedirect(RuntimeError):
    pass


async def _fetch_html(url: str, timeout: float = 30.0) -> tuple[str, str]:
    """请求页面并返回响应 HTML 和重定向后的实际网址。"""
    async def reject_taobao(request: httpx.Request) -> None:
        if is_taobao_page(str(request.url)):
            raise _TaobaoRedirect(_TAOBAO_REQUIRED)

    async with httpx.AsyncClient(
        event_hooks={"request": [reject_taobao]},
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


# 按低成本到高成本顺序选择取页策略。
class BrowserCascade:
    def __init__(
        self,
        *,
        max_steps_a11y: int = 15,
        max_steps_vision: int = 12,
        artifacts_dir: str | None = None,
    ):
        # 两种浏览器驱动分别限制最大动作轮数。可选目录保存调试用截图和元素列表。
        self.max_steps_a11y = max_steps_a11y
        self.max_steps_vision = max_steps_vision
        self.artifacts_dir = artifacts_dir
        self._client = LLMClient()

    async def run(self, url: str, goal: str) -> CascadeResult:
        if is_taobao_page(url):
            return CascadeResult(False, "blocked", _TAOBAO_REQUIRED, url)
        # 第一步直接请求页面。有可用正文即返回，需要操作时继续进入浏览器。
        print("[cascade] layer1: fetching HTML via httpx ...")
        layer1_error: str | None = None
        html, final_url = "", url
        try:
            html, final_url = await _fetch_html(url)
            print(f"[cascade] layer1: fetch ok — {len(html)} chars")
        except _TaobaoRedirect as exc:
            return CascadeResult(False, "blocked", str(exc), url)
        except Exception as exc:
            layer1_error = str(exc)
            print(f"[cascade] layer1: fetch failed — {layer1_error}")

        if html:
            block = detect_gateway_block(html)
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
        self, url: str, goal: str, *, layer1_error: str | None = None,
    ) -> CascadeResult:
        # 第二步用文本元素清单驱动页面。成功后形成取页结果。
        print("[cascade] layer2b: running A11yDriver ...")
        a11y_result = await self._drive(
            A11yDriver, url, goal, self.max_steps_a11y,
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
        vis_result = await self._drive(SetOfMarksDriver, url, goal, self.max_steps_vision)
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
        )

    @staticmethod
    async def _navigate(page: Page, url: str, *, timeout_ms: int = 45000) -> None:
        print(f"[cascade] navigating to {url} ...")
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        print(f"[cascade] loaded — {page.url}")

    async def _drive(
        self, DriverCls, url: str, goal: str, max_steps: int,
    ):
        # 按驱动模式分开保存测试截图和元素清单。
        artifacts_dir = None
        if self.artifacts_dir:
            sub = Path(self.artifacts_dir) / DriverCls.LAYER_NAME
            sub.mkdir(parents=True, exist_ok=True)
            artifacts_dir = str(sub)
            print(f"[cascade] {DriverCls.LAYER_NAME} test artifacts: {sub}")

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            ctx = await browser.new_context(
                viewport={"width": 1366, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="en-US",
            )
            blocked_navigation = False

            async def stop_taobao(route):
                nonlocal blocked_navigation
                if route.request.is_navigation_request() and is_taobao_page(route.request.url):
                    blocked_navigation = True
                    await route.abort()
                else:
                    await route.continue_()

            await ctx.route("**/*", stop_taobao)
            page = await ctx.new_page()
            try:
                try:
                    await self._navigate(page, url)
                except PlaywrightError:
                    if blocked_navigation:
                        return DriverResult(success=False, note=_TAOBAO_REQUIRED, terminal_failure=True)
                    raise
                if is_taobao_page(page.url):
                    return DriverResult(success=False, note=_TAOBAO_REQUIRED, terminal_failure=True)
                # 渲染后再次判断是否出现登录或验证页面。命中时返回失败状态。
                rendered_html = await page.content()
                block = detect_gateway_block(rendered_html)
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
        self, DriverCls, page: Page, goal: str, max_steps: int, artifacts_dir: str | None,
    ):
        # 把操作目标、动作上限和失败上限传入当前驱动。
        cfg = DriverConfig(
            goal=goal, max_steps=max_steps, max_failures=3, artifacts_dir=artifacts_dir,
        )
        drv = DriverCls(page, self._client, cfg)
        result = await drv.run()
        if is_taobao_page(page.url):
            return DriverResult(success=False, note=_TAOBAO_REQUIRED, terminal_failure=True)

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
