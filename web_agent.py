"""Own Web conversations and coordinate the single local Taobao browser."""
from collections import deque
from dataclasses import dataclass, field
from uuid import UUID

from markdown_it import MarkdownIt

from browser_agent.browser.taobao_mcp import TaobaoMcpBackend, is_window_closed
from browser_agent.browser.taobao_offers import TaobaoOffer, comparison_group
from browser_agent.graph import build_graph
from browser_agent.state import BrowserState, initial_state, retry_state

MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
MESSAGES = {
    "login_required": "请在淘宝窗口登录，然后点击「检查并继续」。",
    "verification_required": "请在淘宝窗口手动完成验证，然后点击「检查并继续」。",
    "window_closed": "淘宝窗口或页面已关闭，请重新打开窗口。",
    "taobao_busy": "另一条会话正在等待淘宝操作，请先继续或取消该任务。",
    "not_pending": "当前会话没有待恢复的淘宝任务。",
}


class TaobaoWait(Exception):
    def __init__(self, status: str, state: BrowserState):
        super().__init__(status)
        self.state = state


class WebTaobaoBackend(TaobaoMcpBackend):
    def __init__(self, call, browser_busy, *, connection_id):
        super().__init__(call, connection_id=connection_id)
        self.browser_busy = browser_busy

    async def browse(self, state):
        if self.browser_busy():
            raise TaobaoWait("taobao_busy", state)
        try:
            if not self.ready:
                status = await self.login_status(reopen=True)
                if status != "ready":
                    raise TaobaoWait(status, state)
                self.ready = True
            return await super().browse(state)
        except RuntimeError as exc:
            if is_window_closed(exc):
                self.ready = False
                raise TaobaoWait("window_closed", state) from exc
            raise


@dataclass
class Conversation:
    backend: WebTaobaoBackend | None
    history: deque = field(default_factory=lambda: deque(maxlen=4))


@dataclass
class Pending:
    owner: UUID
    question: str
    status: str
    partial: dict = field(default_factory=dict)
    state: BrowserState | None = None


class WebAgent:
    def __init__(self, cascade, client=None):
        self.cascade = cascade
        self.client = client
        self.conversations: dict[UUID, Conversation] = {}
        self.pending: Pending | None = None
        self.active: tuple[UUID, str] | None = None

    def conversation(self, conversation_id):
        if conversation_id not in self.conversations:
            backend = None
            if self.client is not None:
                backend = WebTaobaoBackend(
                    self.client.call, lambda: self.pending is not None and self.pending.owner != conversation_id,
                    connection_id=lambda: self.client.connection_id,
                )
            self.conversations[conversation_id] = Conversation(backend)
        return self.conversations[conversation_id]

    async def run_graph(self, state, backend):
        graph = build_graph(self.cascade, taobao_mcp=backend)
        async for result in graph.astream(state, stream_mode="values"):
            if self.active:
                self.active = (self.active[0], result["status"])
        return result

    async def chat(self, conversation_id, question, *, previous=None):
        if self.pending and self.pending.owner == conversation_id:
            return self.pending_reply(self.pending)
        conversation = self.conversation(conversation_id)
        history = list(conversation.history)
        state = initial_state(question, history) if previous is None else retry_state(previous, history)
        self.active = (conversation_id, "planning")
        try:
            result = await self.run_graph(state, conversation.backend)
        except TaobaoWait as exc:
            status = str(exc)
            if status == "taobao_busy":
                return {"status": status, "message": MESSAGES[status]}
            self.pending = Pending(conversation_id, question, status, state=exc.state)
            return self.pending_reply(self.pending)
        finally:
            self.active = None
        if conversation.backend and conversation.backend.paused:
            conversation.backend.ready = False
            self.pending = Pending(
                conversation_id, question, conversation.backend.pause_reason, self.payload(result), state=result,
            )
            return self.pending_reply(self.pending)
        status = "failed" if result.get("error_code") or result.get("browser_path") == "blocked" else "complete"
        return self.finish(conversation, question, result, status)

    async def recover(self, conversation_id, action):
        pending = self.pending
        if pending is None or pending.owner != conversation_id:
            return {"status": "not_pending", "message": MESSAGES["not_pending"]}
        conversation = self.conversation(conversation_id)
        backend = conversation.backend
        if action == "cancel":
            backend.cancel_pause()
            backend.ready = False
            self.pending = None
            return {**pending.partial, "status": "cancelled", "message": "已取消本轮淘宝查询。"}
        try:
            status = await backend.login_status(reopen=action == "reopen")
            if status != "ready":
                pending.status = status
                return self.pending_reply(pending)
            backend.ready = True
            if backend.paused:
                resumes_detail = backend.has_pending_detail
                answer = await backend.resume_after_login()
                if backend.paused:
                    pending.status = backend.pause_reason
                    return {**self.pending_reply(pending), "message": answer}
                if resumes_detail:
                    self.pending = None
                    result = {**(pending.state or {}), "final_answer": answer}
                    if "taobao_offers" in result:
                        offers = backend.current_offers()
                        result.update(taobao_offers=offers, extracted_items=offers)
                    return self.finish(conversation, pending.question, result)
        except RuntimeError as exc:
            if is_window_closed(exc):
                pending.status = "window_closed"
                return self.pending_reply(pending)
            raise
        self.pending = None
        try:
            reply = await self.chat(conversation_id, pending.question, previous=pending.state)
        except Exception:
            self.pending = pending
            raise
        if self.pending and self.pending.owner == conversation_id and not self.pending.partial:
            self.pending.partial = pending.partial
            return self.pending_reply(self.pending)
        return reply

    @staticmethod
    def pending_reply(pending):
        return {**pending.partial, "status": pending.status, "message": MESSAGES[pending.status]}

    @staticmethod
    def payload(result):
        answer = result.get("final_answer") or "本轮没有生成回答，请调整问题后重试。"
        if isinstance(answer, list):
            answer = "\n".join(str(value.get("text", "")) if isinstance(value, dict) else str(value) for value in answer)
        answer = answer.replace("完成后输入 /resume", "完成后点击「检查并继续」")
        items = result.get("extracted_items", [])
        groups = {comparison_group(TaobaoOffer(**item)) for item in items} if result.get("taobao_offers") else set()
        lowest = min((item["price"] for item in items), default=None) if len(groups) == 1 else None
        return {
            "answer": answer, "html": MARKDOWN.render(answer), "url": result.get("browser_url", ""),
            "items": [{**item, "lowest": lowest is not None and item["price"] == lowest} for item in items],
        }

    def finish(self, conversation, question, result, status="complete"):
        payload = self.payload(result)
        if status == "complete":
            turn = {
                "task": question[:800], "answer": payload["answer"][:2400],
                "url": payload["url"], "resolved_task": (result.get("resolved_task") or question)[:800],
            }
            if "taobao_offers" in result:
                turn["taobao_offers"] = result["taobao_offers"]
            conversation.history.append(turn)
        return {**payload, "status": status}

    def progress(self, conversation_id):
        active = self.active
        return active[1] if active and active[0] == conversation_id else "idle"
