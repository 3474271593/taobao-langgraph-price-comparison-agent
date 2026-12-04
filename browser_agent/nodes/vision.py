# 旧截图分析节点。目前未注册到 graph.py。主流程在 browser/driver.py 内选择视觉动作。
from langchain_ollama import ChatOllama
from langchain_core.messages import HumanMessage

from browser_agent.state import BrowserState
from browser_agent.browser.controller import BrowserController
from browser_agent.browser.snapshot import take_screenshot_b64

# 旧链路可用本地 Ollama 模型在元素稀疏时补充页面说明。
_vision_llm: ChatOllama | None = None


def _get_vision_llm() -> ChatOllama:
    global _vision_llm
    # 【改造点·旧视觉模型】此处只管旧节点，当前主流程的视觉模型配置在 browser/llm_client.py。
    if _vision_llm is None:
        _vision_llm = ChatOllama(model="llava:7b", temperature=0)
    return _vision_llm


async def vision_node(state: BrowserState) -> dict:
    page = await BrowserController.get_page()
    b64 = await take_screenshot_b64(page)

    llm = _get_vision_llm()
    prompt = f"Describe the visible page elements and text relevant to this task: {state['task']}"

    # 将视口截图编码成图片消息，和用户任务提示一起交给模型。
    message = HumanMessage(content=[
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
        {"type": "text", "text": prompt},
    ])

    try:
        response = await llm.ainvoke([message])
        vision_desc = response.content
    except Exception as exc:
        vision_desc = f"[Vision analysis unavailable: {exc}]"

    # 把视觉描述追加到可访问性快照，供旧规划流程同时参考结构和画面。
    existing = state.get("page_snapshot", "")
    enhanced = f"{existing}\n\n[VISION: llava:7b]\n{vision_desc}".strip()

    return {
        "page_snapshot": enhanced,
        "use_vision": False,   # 清除本轮视觉补充标志
    }
