"""独立发送一次 SiliconFlow 聊天请求，验证本地密钥与模型配置。"""

from configparser import ConfigParser, Error as ConfigError
from http.client import HTTPException, HTTPSConnection
import json
from pathlib import Path
import sys


ENV_PATH = Path(__file__).with_name(".env")
API_HOST = "api.siliconflow.cn"
BASE_URL = f"https://{API_HOST}/v1"
HTTP_HINTS = {
    400: "检查模型 ID 和请求参数。",
    401: "检查 API Key 是否有效。",
    403: "检查账号或密钥是否有权访问此模型。",
    404: "检查模型 ID 是否存在。",
    429: "请求受到限流。",
    503: "模型服务暂时不可用。",
    504: "模型服务响应超时。",
}


def read_settings() -> tuple[str, str]:
    """读取同目录的 .env，并检查发起本次测试所需的配置。"""
    config = ConfigParser(interpolation=None, inline_comment_prefixes=("#",))
    try:
        config.read_string("[siliconflow]\n" + ENV_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ConfigError):
        raise ValueError("无法读取 .env，请确认该文件位于测试文件同一目录且使用 KEY=VALUE 格式。") from None

    settings = config["siliconflow"]
    api_key = settings.get("SILICONFLOW_API_KEY", "").strip().strip("\"'")
    model = settings.get("SILICONFLOW_MODEL", "").strip().strip("\"'")
    base_url = settings.get("SILICONFLOW_BASE_URL", BASE_URL).strip().strip("\"'")
    if not api_key or not model:
        raise ValueError("请在 .env 填写 SILICONFLOW_API_KEY 和 SILICONFLOW_MODEL。")
    if base_url.rstrip("/") != BASE_URL:
        raise ValueError(f"SILICONFLOW_BASE_URL 应为 {BASE_URL}。")
    return api_key, model


def request_chat(api_key: str, model: str) -> tuple[str, str]:
    """向官方 HTTPS 接口发送固定提示词，并验证收到非空的模型回复。"""
    payload = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": "请用一句话回答：LangGraph 是什么？"}],
            "stream": False,
            "max_tokens": 256,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    connection = HTTPSConnection(API_HOST, timeout=30)
    try:
        connection.request("POST", "/v1/chat/completions", body=payload, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            hint = HTTP_HINTS.get(response.status, "请检查服务状态和账户配置。")
            raise ValueError(f"SiliconFlow 返回 HTTP {response.status}。{hint}")
        try:
            result = json.loads(response.read())
            reply = result["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ValueError("接口返回 HTTP 200，但响应缺少可读取的聊天内容。") from None
    finally:
        connection.close()

    if not isinstance(reply, str) or not reply.strip():
        raise ValueError("接口返回 HTTP 200，但模型的正文为空。")
    return str(result.get("model") or model), reply.strip()


def main() -> int:
    try:
        api_key, model = read_settings()
        response_model, reply = request_chat(api_key, model)
    except ValueError as error:
        print(f"测试失败。{error}", file=sys.stderr)
        return 1
    except (OSError, HTTPException, UnicodeError) as error:
        print(f"测试失败。网络或请求编码出现错误（{type(error).__name__}）。", file=sys.stderr)
        return 1

    print("SiliconFlow API 测试通过（HTTP 200）。")
    print("模型", response_model.replace(api_key, "[已隐藏]"))
    print("回复", reply.replace(api_key, "[已隐藏]"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
