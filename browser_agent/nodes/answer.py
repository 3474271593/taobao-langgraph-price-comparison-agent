"""网页问答节点。根据取到的页面正文回答问题。"""
import json

from browser_agent import siliconflow
from browser_agent.state import BrowserState
from browser_agent.prompts.templates import ANSWER_SYSTEM, CONVERSATION_SYSTEM


async def answer_node(state: BrowserState) -> dict:
    page_text = state.get("browser_content", "")
    browser_path = state.get("browser_path", "")
    task = state.get("resolved_task") or state["task"]

    if state.get("task_type") == "conversation":
        system = CONVERSATION_SYSTEM
        history = json.dumps(state.get("conversation", []), ensure_ascii=False)
        prompt = f"Recent conversation (JSON):\n{history}\n\nCurrent question: {task}"
    elif browser_path == "blocked" or not page_text.strip():
        return {
            "final_answer": (
                "Could not retrieve page content. "
                "The page may be blocked (CAPTCHA/login wall) or returned no text."
            ),
            "status": "done",
        }
    else:
        system = ANSWER_SYSTEM
        prompt = (
            f"User task: {task}\n\n"
            f"Page URL: {state.get('browser_url', '')}\n\n"
            f"Page content:\n{page_text[:20000]}"
        )

    try:
        answer = await siliconflow.complete(system, prompt)
    # 模型异常转成终端可展示的错误结果。
    except Exception as exc:
        print(f"[answer] error: {exc}")
        return {"final_answer": f"回答模型调用失败。{exc}", "error_code": "answer_failed", "status": "done"}

    return {"final_answer": answer, "status": "done"}
