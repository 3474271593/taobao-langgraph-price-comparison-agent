"""Own Web conversations and coordinate the single local Taobao browser."""
from collections import deque
from dataclasses import dataclass, field
from uuid import UUID

from markdown_it import MarkdownIt

from browser_agent.browser.taobao_mcp import TaobaoMcpBackend
from browser_agent.browser.taobao_offers import TaobaoOffer, comparison_group
from browser_agent.graph import build_graph
from browser_agent.state import initial_state

MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
MESSAGES = {
    "login_required": "请在淘宝窗口登录，然后点击「检查并继续」。",
    "verification_required": "请在淘宝窗口手动完成验证，然后点击「检查并继续」。",
    "window_closed": "淘宝窗口或页面已关闭，请重新打开窗口。",
    "taobao_busy": "另一条会话正在等待淘宝操作，请先继续或取消该任务。",
    "not_pending": "当前会话没有待恢复的淘宝任务。",
}
_CLOSED = ("target page, context or browser has been closed", "connection closed",
           "browser has been closed", "淘宝 mcp 连接已经关闭")


class TaobaoWait(Exception):
    pass


class WebTaobaoBackend(TaobaoMcpBackend):
    def __init__(self, call, browser_busy):
        super().__init__(call)
        self.browser_busy = browser_busy
        self.ready = False

    async def browse(self, state):
        if self.browser_busy():
            raise TaobaoWait("taobao_busy")
        try:
            if not self.ready:
                status = await self.login_status(reopen=True)
                if status != "ready":
                    raise TaobaoWait(status)
                self.ready = True
            return await super().browse(state)
        except RuntimeError as exc:
            if any(reason in str(exc).lower() for reason in _CLOSED):
                self.ready = False
                raise TaobaoWait("window_closed") from exc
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
    reopened: bool = False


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
                )
            self.conversations[conversation_id] = Conversation(backend)
        return self.conversations[conversation_id]

    async def run_graph(self, state, backend):
        graph = build_graph(self.cascade, taobao_mcp=backend)
        async for result in graph.astream(state, stream_mode="values"):
            if self.active:
                self.active = (self.active[0], result["status"])
        return result

    async def chat(self, conversation_id, question):
        if self.pending and self.pending.owner == conversation_id:
            return self.pending_reply(self.pending)
        conversation = self.conversation(conversation_id)
        state = initial_state(question, list(conversation.history))
        self.active = (conversation_id, "planning")
        try:
            result = await self.run_graph(state, conversation.backend)
        except TaobaoWait as exc:
            status = str(exc)
            if status == "taobao_busy":
                return {"status": status, "message": MESSAGES[status]}
            self.pending = Pending(conversation_id, question, status)
            return self.pending_reply(self.pending)
        finally:
            self.active = None
        if conversation.backend and conversation.backend.paused:
            self.pending = Pending(conversation_id, question, "verification_required", self.payload(result))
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
            pending.reopened |= action == "reopen"
            if status != "ready":
                pending.status = status
                return self.pending_reply(pending)
            backend.ready = True
            if backend.paused:
                resumes_detail = backend.has_pending_offer
                answer = await backend.resume_after_login(reopened=pending.reopened)
                if backend.paused:
                    pending.status = "verification_required"
                    return {**self.pending_reply(pending), "message": answer}
                if resumes_detail:
                    self.pending = None
                    detail = self.finish(conversation, pending.question, {"final_answer": answer})
                    return {**detail, "items": pending.partial.get("items", []),
                            "url": pending.partial.get("url", "")}
        except RuntimeError as exc:
            if any(reason in str(exc).lower() for reason in _CLOSED):
                pending.status = "window_closed"
                return self.pending_reply(pending)
            raise
        self.pending = None
        try:
            reply = await self.chat(conversation_id, pending.question)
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
