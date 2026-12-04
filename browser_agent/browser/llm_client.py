"""浏览器动作模型的接口适配，沿用原 V9Client 的调用形状。

文本操作使用 SiliconFlow。截图操作通过本地 Ollama 调用 llava:7b。
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from langchain_core.messages import HumanMessage
from langchain_ollama import ChatOllama

from browser_agent import siliconflow


@dataclass
class LLMResult:
    """封装模型动作、原始文本、提供方与调用耗时，供驱动读取。"""
    parsed: dict | None
    text: str
    provider: str = "siliconflow"
    model: str = ""
    latency_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None


def _extract_json(text: str) -> dict | None:
    """先去掉 Markdown 代码围栏，再尝试从模型返回中解析 JSON。"""
    text = text.strip()
    m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", text)
    if m:
        text = m.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    # 纯 JSON 解析失败时，尝试解析正文里的花括号片段。此处没有做动作结构校验。
    m = re.search(r"\{[\s\S]+\}", text)
    if m:
        try:
            return json.loads(m.group())
        except json.JSONDecodeError:
            pass
    return None


def _content_to_str(content) -> str:
    # 兼容普通文本和模型返回的内容块列表。
    if isinstance(content, list):
        return " ".join(
            p.get("text", str(p)) if isinstance(p, dict) else str(p)
            for p in content if p
        )
    return str(content)


class LLMClient:
    """以 chat 和 vision 两个方法为浏览器驱动提供统一调用入口。"""

    def __init__(self):
        self._llava: ChatOllama | None = None

    # 【改造点·视觉模型】本地 Ollama 模型名写在这里。只有进入截图路径才创建客户端。
    def _get_llava(self) -> ChatOllama:
        if self._llava is None:
            self._llava = ChatOllama(model="llava:7b", temperature=0)
        return self._llava

    # 文本服务和模型由 SiliconFlow 配置统一决定。
    async def chat(
        self,
        prompt: str,
        *,
        system: str,
        schema: dict,
        schema_name: str = "",
        max_tokens: int = 1024,
        provider: str | None = None,
        model: str | None = None,
    ) -> LLMResult:
        t0 = time.time()
        try:
            text = await siliconflow.complete(system, prompt, schema=schema, max_tokens=max_tokens)
            parsed = _extract_json(text)
        # 调用或解析失败时返回原始错误文字，由驱动检查 parsed 字段。
        except Exception as exc:
            text = str(exc)
            parsed = None
        return LLMResult(
            parsed=parsed,
            text=text,
            model=siliconflow.model_name(),
            latency_ms=int((time.time() - t0) * 1000),
        )

    async def vision(
        self,
        image_data_url: str,
        prompt: str,
        *,
        system: str,
        schema: dict,
        schema_name: str = "",
        max_tokens: int = 1024,
        provider: str | None = None,
        model: str | None = None,
    ) -> LLMResult:
        t0 = time.time()
        # 把动作字段结构附到提示词。适配器通过提示词请求 JSON，再解析回复。
        schema_hint = (
            f"\n\nRespond with valid JSON matching this schema:\n{json.dumps(schema, indent=2)}"
        )
        # 视觉调用将图片与文本放进同一条多模态消息。
        full_prompt = system + schema_hint + "\n\n" + prompt
        message = HumanMessage(content=[
            {"type": "image_url", "image_url": {"url": image_data_url}},
            {"type": "text", "text": full_prompt},
        ])
        error = None
        try:
            llm = self._get_llava()
            resp = await llm.ainvoke([message])
            text = _content_to_str(resp.content)
            parsed = _extract_json(text)
        # 调用或解析失败时返回原始错误文字，由驱动检查 parsed 字段。
        except Exception as exc:
            text = str(exc)
            parsed = None
            error = text or type(exc).__name__
        return LLMResult(
            parsed=parsed,
            text=text,
            provider="ollama",
            model="llava:7b",
            latency_ms=int((time.time() - t0) * 1000),
            error=error,
        )
