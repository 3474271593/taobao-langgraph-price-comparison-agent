"""浏览器动作驱动，改编自 S9SharedCode 的浏览器驱动。

文本和视觉两种模式共用元素编号、动作协议、每轮执行和结束逻辑。
文本模式发元素清单给 SiliconFlow，视觉模式还向本地 llava:7b 提供标注截图。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional

from playwright.async_api import Page

from .llm_client import LLMClient, LLMResult
from .dom import Element, PageSnapshot, enumerate_interactives
from .highlight import annotate, to_data_url


# 模型动作的 JSON 结构。每轮最多包含两个动作。
ACTION_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["thinking", "actions"],
    "properties": {
        "thinking": {"type": "string", "description": "1–2 sentences of reasoning"},
        "actions": {
            "type": "array",
            "minItems": 1,
            "maxItems": 2,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["type"],
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["click", "type", "key", "scroll", "drag", "wait", "done"],
                    },
                    "mark":      {"type": "integer"},
                    "value":     {"type": "string"},
                    "clear":     {"type": "boolean"},
                    "from_x":   {"type": "integer"},
                    "from_y":   {"type": "integer"},
                    "to_x":     {"type": "integer"},
                    "to_y":     {"type": "integer"},
                    "amount":   {"type": "integer"},
                    "seconds":  {"type": "number"},
                    "success":  {"type": "boolean"},
                    "note":     {"type": "string"},
                    "direction": {"type": "string"},
                },
            },
        },
    },
}


# 视觉模式的实际提示词。让模型用编号引用可见元素。
SYSTEM_PROMPT_VISION = (
    "You are a browser-driving agent. Each turn you receive a screenshot of "
    "the current page with numbered dashed boxes over every visible "
    "interactive element, plus a text legend mapping each number to "
    "[id]<tag>name</tag>. Your job is to make progress toward the user's goal "
    "by emitting a short list of actions. Available actions:\n"
    "  click(mark)                — click the centre of the boxed element\n"
    "  type(mark, value, clear?)  — focus the element then type `value`\n"
    "  key(value)                 — press a key like 'Enter', 'Tab', 'Escape'\n"
    "  scroll(direction, amount?) — direction in ['up','down','left','right']\n"
    "  drag(from_x, from_y, to_x, to_y) — mouse drag in CSS pixels\n"
    "  wait(seconds)              — pause to let the page settle\n"
    "  done(success, note)        — finish; success=true if the goal is met\n"
    "Return MULTIPLE actions in a turn only when their effect is obvious; "
    "otherwise emit one action and let the next screenshot inform the next "
    "step. For a goal requiring visible products and prices, confirm both "
    "in the page content before reporting success. Be terse in `thinking`."
)

# 【改造点·浏览器操作规则】文本驱动按元素名称决策。搜索框和筛选器的操作约束可在本提示词审查。
SYSTEM_PROMPT_A11Y = (
    "You are a browser-driving agent. Each turn you receive ONLY a text "
    "legend of the page's visible interactive elements, formatted as "
    "[id]<tag role=\"role\">name</tag>. There is no screenshot. Make progress "
    "toward the user's goal by emitting a short list of actions. Available "
    "actions:\n"
    "  click(mark)                — click the centre of the named element\n"
    "  type(mark, value, clear?)  — focus the element then type `value`\n"
    "  key(value)                 — press a key like 'Enter', 'Tab', 'ArrowDown'\n"
    "  scroll(direction, amount?) — direction in ['up','down','left','right']\n"
    "  wait(seconds)              — pause to let the page settle\n"
    "  done(success, note)        — finish; success=true if the goal is met\n"
    "Choose the element whose `name` best matches the next step toward the "
    "goal. You CANNOT see the page — rely on the names.\n"
    "\n"
    "CRITICAL RULES:\n"
    "  - Never bundle `done` with other actions in the same turn.\n"
    "  - Dropdown triggers (ending with ▾ or :) must be the SINGLE action "
    "    that turn — options only appear in the next turn.\n"
    "  - Verify URL / page state on the next turn before declaring done.\n"
    "  - If the goal requires products and prices, confirm both are visible. "
    "Search tabs and pagination alone do not show products.\n"
    "  - At most 2 actions per turn. Most turns should be ONE action.\n"
    "Be terse in `thinking` — one or two sentences."
)

SYSTEM_PROMPT = SYSTEM_PROMPT_VISION  # 兼容外部对旧常量名的引用


# 定义公用的每轮记录、驱动设置和最终结果。
@dataclass
# 保存每轮动作、执行结果和模型调用信息。
class StepRecord:
    turn: int
    thinking: str
    actions: list[dict]
    outcome: str
    provider: str
    model: str
    latency_ms: int
    tokens_in: int
    tokens_out: int


@dataclass
# 执行目标、步数上限、连续失败上限及可选调试目录。
class DriverConfig:
    goal: str
    max_steps: int = 12
    max_failures: int = 3
    artifacts_dir: Optional[str] = None
    pause_between_steps: float = 0.5
    provider: Optional[str] = None
    model: Optional[str] = None
    read_only: bool = False


@dataclass
# 驱动结果保存成功状态、结束原因和每轮记录。
class DriverResult:
    success: bool
    note: str
    steps: list[StepRecord] = field(default_factory=list)
    terminal_failure: bool = False


# 将模型返回的动作交给 Playwright 执行。
async def _dispatch(action: dict, page: Page, snap: PageSnapshot) -> str:
    t = action.get("type", "")
    # 通过当前快照的编号找到元素中心，再执行鼠标点击。
    if t == "click":
        el = snap.by_id(int(action.get("mark", -1)))
        if not el:
            return f"error: no element with mark {action.get('mark')!r}"
        await page.mouse.click(el.cx, el.cy)
        return "ok"
    # 先聚焦目标，按需要清空，再输入指定内容。
    if t == "type":
        el = snap.by_id(int(action.get("mark", -1)))
        if not el:
            return f"error: no element with mark {action.get('mark')!r}"
        await page.mouse.click(el.cx, el.cy)
        if action.get("clear", True):
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Delete")
        await page.keyboard.type(str(action.get("value", "")))
        return "ok"
    # 键盘和滚动用于向当前焦点发送按键或改变视口。
    if t == "key":
        await page.keyboard.press(str(action.get("value", "Enter")))
        return "ok"
    if t == "scroll":
        d = str(action.get("direction", "down"))
        amt = int(action.get("amount", 600))
        dx, dy = 0, 0
        if d == "down":    dy = amt
        elif d == "up":    dy = -amt
        elif d == "right": dx = amt
        elif d == "left":  dx = -amt
        await page.mouse.wheel(dx, dy)
        return "ok"
    # 分多段移动鼠标，按顺序完成拖动。
    if t == "drag":
        fx, fy = int(action["from_x"]), int(action["from_y"])
        tx, ty = int(action["to_x"]),   int(action["to_y"])
        await page.mouse.move(fx, fy)
        await page.mouse.down()
        for i in range(1, 26):
            await page.mouse.move(fx + (tx - fx) * i / 25, fy + (ty - fy) * i / 25)
        await page.mouse.up()
        return "ok"
    if t == "wait":
        await asyncio.sleep(float(action.get("seconds", 0.5)))
        return "ok"
    if t == "done":
        return "ok"
    return f"error: unknown action {t!r}"


# 两类驱动公用的决策和执行循环。
class BaseDriver:
    """负责每轮调用与执行，子类通过 _decide() 提供决策。"""

    SYSTEM_PROMPT: str = ""
    LAYER_NAME: str = "base"

    def __init__(self, page: Page, client: LLMClient, config: DriverConfig):
        self.page = page
        self.client = client
        self.config = config
        self.steps: list[StepRecord] = []

    def _history_text(self) -> str:
        if not self.steps:
            return "(no actions yet)"
        # 只附最近五轮记录，供模型根据已有操作选下一步。
        recent = self.steps[-5:]
        lines = []
        for s in recent:
            acts = ", ".join(
                f"{a['type']}({a.get('mark') or a.get('value', '')})"
                for a in s.actions[:3]
            )
            lines.append(f"turn {s.turn}: {acts} → {s.outcome}")
        return "\n".join(lines)

    async def _decide(self, snap: PageSnapshot, turn: int):
        raise NotImplementedError

    async def step(self, turn: int) -> tuple[bool, bool, str]:
        # 每轮重新枚举当前页面。模型的编号只对应这次快照。
        snap = await enumerate_interactives(self.page)
        parsed, result = await self._decide(snap, turn)

        # 模型未给出可解析结果时，没有可执行动作，记录失败原因。
        if not parsed:
            rec = StepRecord(
                turn, "", [],
                f"error: parsed output missing; raw={result.text[:120]!r}",
                result.provider, result.model, result.latency_ms,
                result.input_tokens, result.output_tokens,
            )
            self.steps.append(rec)
            return False, False, "no parsed output"

        thinking = parsed.get("thinking", "")
        actions = parsed.get("actions") or []
        outcomes: list[str] = []
        done_seen, success_seen, done_note = False, False, ""
        # 依序执行动作。遇到结束指令或动作错误就结束本轮。
        for a in actions:
            if self.config.read_only and a.get("type") not in {"wait", "done"}:
                outcomes.append("error: this browser session allows only wait and done")
                break
            if a.get("type") == "done":
                done_seen = True
                success_seen = bool(a.get("success", False))
                done_note = a.get("note", "")
                outcomes.append(f"done({success_seen})")
                break
            try:
                outcome = await _dispatch(a, self.page, snap)
            except Exception as e:
                outcome = f"error: {type(e).__name__}: {e}"
            outcomes.append(outcome)
            if outcome.startswith("error"):
                break
            await asyncio.sleep(self.config.pause_between_steps)

        # 记录计划动作和实际结果，供下一轮模型和最终摘要使用。
        rec = StepRecord(
            turn=turn, thinking=thinking, actions=actions,
            outcome=" | ".join(outcomes) or "ok",
            provider=result.provider, model=result.model,
            latency_ms=result.latency_ms,
            tokens_in=result.input_tokens, tokens_out=result.output_tokens,
        )
        self.steps.append(rec)
        return done_seen, success_seen, done_note

    async def run(self) -> DriverResult:
        # 达到连续失败上限、步数上限，或模型发出结束指令时停止。
        failures = 0
        for turn in range(1, self.config.max_steps + 1):
            done, success, note = await self.step(turn)
            last = self.steps[-1]
            if "error" in last.outcome:
                failures += 1
                if failures >= self.config.max_failures:
                    return DriverResult(
                        False, f"gave up after {failures} consecutive failures",
                        steps=self.steps,
                    )
            else:
                failures = 0
            if done:
                return DriverResult(success, note, steps=self.steps)
        return DriverResult(
            False, f"step cap reached ({self.config.max_steps})",
            steps=self.steps,
        )


# 截图驱动。
class SetOfMarksDriver(BaseDriver):
    """为截图绘制元素编号，再交给本地视觉模型选择动作。"""

    SYSTEM_PROMPT = SYSTEM_PROMPT_VISION
    LAYER_NAME = "vision"

    async def _decide(self, snap: PageSnapshot, turn: int):
        # 截取当前视口并在 Python 中标号，编号与元素快照一致。
        raw_png = await self.page.screenshot(full_page=False)
        marked = annotate(raw_png, snap.elements, snap.dpr)
        data_url = to_data_url(marked)

        # 启用调试目录时，保存本轮图像和元素清单用于复查。
        if self.config.artifacts_dir:
            from pathlib import Path
            d = Path(self.config.artifacts_dir)
            d.mkdir(parents=True, exist_ok=True)
            (d / f"turn_{turn:02d}_raw.png").write_bytes(raw_png)
            (d / f"turn_{turn:02d}_marked.png").write_bytes(marked)
            (d / f"turn_{turn:02d}_legend.txt").write_text(snap.legend(), encoding="utf-8")

        prompt = (
            f"GOAL: {self.config.goal}\n\n"
            f"VIEWPORT: {snap.viewport_w}x{snap.viewport_h} (CSS px, dpr={snap.dpr})\n"
            f"INTERACTIVE ELEMENTS ({len(snap.elements)}):\n{snap.legend()}\n\n"
            f"RECENT ACTIONS:\n{self._history_text()}\n\n"
            f"What is the next set of actions?"
        )
        # 把截图、任务目标、元素清单和动作约定交给视觉模型。
        result = await self.client.vision(
            data_url, prompt, system=self.SYSTEM_PROMPT,
            schema=ACTION_SCHEMA, schema_name="AgentOutput", max_tokens=1024,
            provider=self.config.provider, model=self.config.model,
        )
        return result.parsed, result


# 文本元素驱动。
class A11yDriver(BaseDriver):
    """把页面元素清单以文本形式发送给 SiliconFlow。"""

    SYSTEM_PROMPT = SYSTEM_PROMPT_A11Y
    LAYER_NAME = "a11y"

    async def _decide(self, snap: PageSnapshot, turn: int):
        # 启用调试目录时，保存本轮图像和元素清单用于复查。
        if self.config.artifacts_dir:
            from pathlib import Path
            d = Path(self.config.artifacts_dir)
            d.mkdir(parents=True, exist_ok=True)
            raw_png = await self.page.screenshot(full_page=False)
            (d / f"turn_{turn:02d}_raw.png").write_bytes(raw_png)
            (d / f"turn_{turn:02d}_legend.txt").write_text(snap.legend(), encoding="utf-8")

        prompt = (
            f"GOAL: {self.config.goal}\n\n"
            f"PAGE URL: {self.page.url}\n"
            f"VIEWPORT: {snap.viewport_w}x{snap.viewport_h}\n"
            f"INTERACTIVE ELEMENTS ({len(snap.elements)}):\n{snap.legend()}\n\n"
            f"RECENT ACTIONS:\n{self._history_text()}\n\n"
            f"What is the next set of actions? Names are your only guide — "
            f"no screenshot is available."
        )
        # 把当前 URL、任务目标、元素名称和近期动作发送给文本模型。
        result = await self.client.chat(
            prompt, system=self.SYSTEM_PROMPT,
            schema=ACTION_SCHEMA, schema_name="AgentOutput", max_tokens=1024,
            provider=self.config.provider, model=self.config.model,
        )
        return result.parsed, result
