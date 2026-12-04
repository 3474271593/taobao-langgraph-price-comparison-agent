"""淘宝比价与网页问答共用的 SiliconFlow 文本调用。"""

import json
import os
from pathlib import Path

import httpx
from dotenv import load_dotenv


BASE_URL = "https://api.siliconflow.cn/v1"
load_dotenv(Path(__file__).resolve().parent.parent / ".env", encoding="utf-8-sig")


def model_name() -> str:
    return os.getenv("SILICONFLOW_MODEL", "").strip()


async def complete(
    system: str,
    prompt: str,
    *,
    schema: dict | None = None,
    max_tokens: int = 4096,
) -> str:
    """发送文本请求。传入 schema 时要求模型返回一个 JSON 对象。"""
    api_key = os.getenv("SILICONFLOW_API_KEY", "").strip()
    model = model_name()
    if not api_key or not model:
        raise ValueError("请配置 SILICONFLOW_API_KEY 和 SILICONFLOW_MODEL。")

    base_url = os.getenv("SILICONFLOW_BASE_URL", BASE_URL).strip().rstrip("/")
    if base_url != BASE_URL:
        raise ValueError(f"SILICONFLOW_BASE_URL 应为 {BASE_URL}。")

    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "enable_thinking": False,
    }
    if schema is not None:
        system += f"\n\nReturn a JSON object matching this schema:\n{json.dumps(schema, ensure_ascii=False)}"
        payload["response_format"] = {"type": "json_object"}
    payload["messages"] = [
        {"role": "system", "content": system},
        {"role": "user", "content": prompt},
    ]

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"SiliconFlow 返回 HTTP {exc.response.status_code}。") from None
    except httpx.RequestError as exc:
        raise RuntimeError(f"SiliconFlow 请求失败（{type(exc).__name__}）。") from None

    try:
        choice = response.json()["choices"][0]
        content = choice["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise RuntimeError("SiliconFlow 响应缺少可读取的正文。") from None
    if choice.get("finish_reason") == "length":
        raise RuntimeError("SiliconFlow 回复达到输出长度上限。")
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("SiliconFlow 返回了空正文。")
    return content.strip()
