# 命令行入口。接收任务，运行 LangGraph，展示节点进度与最终答案。
import asyncio
import sys
from collections import deque
from collections.abc import Callable
from pathlib import Path
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule

from browser_agent import APP_NAME
from browser_agent.graph import build_graph
from browser_agent.browser.cascade import BrowserCascade
from browser_agent.browser.mcp_stdio import ShoppingMcpClient
from browser_agent.browser.taobao_mcp import TaobaoMcpBackend, is_window_closed
from browser_agent.siliconflow import model_name
from browser_agent.state import BrowserState, ConversationTurn, initial_state, retry_state

console = Console()

# 给各节点分配终端颜色，供进度展示。
_NODE_STYLE: dict[str, str] = {
    "planner":       "cyan",
    "browser_skill": "blue",
    "answer":        "magenta",
    "extractor":     "green",
    "comparator":    "green",
    "responder":     "white",
}


def _print_update(node_name: str, update: dict) -> None:
    # 按节点读本次更新的字段，只显示进度摘要。
    colour = _NODE_STYLE.get(node_name, "white")

    if node_name == "planner":
        task_type = update.get("task_type", "")
        url = update.get("browser_url", "")
        if task_type == "conversation":
            console.print(f"[{colour}]plan[/{colour}] → 根据对话直接回答")
            return
        console.print(
            f"[{colour}]plan[/{colour}] [{task_type}] → {url[:80]}"
        )

    elif node_name == "browser_skill":
        path = update.get("browser_path", "?")
        content_len = len(update.get("browser_content", ""))
        actions = update.get("browser_actions", [])
        console.print(
            f"[{colour}]browse[/{colour}] path={path}  "
            f"turns={len(actions)}  content={content_len} chars"
        )

    elif node_name == "answer":
        console.print(f"[{colour}]answer[/{colour}] ◉ 回答已生成")

    elif node_name == "extractor":
        items = update.get("extracted_items", [])
        console.print(f"[{colour}]extract[/{colour}] ⬇ {len(items)} product(s) found")

    elif node_name == "comparator":
        console.print(f"[{colour}]compare[/{colour}] ⚖ generating comparison ...")


async def run_agent(
    task: str, *, graph=None, history: list[ConversationTurn] | None = None,
    state: BrowserState | None = None, remember_plan: Callable[[dict], None] | None = None,
) -> ConversationTurn:
    if graph is None:
        client, _, session_graph = _cli_session()
        try:
            return await run_agent(task, graph=session_graph, history=history, state=state, remember_plan=remember_plan)
        finally:
            await client.close()
    console.print(Panel(f"[bold]{task}[/bold]", title=APP_NAME, title_align="left", expand=False))
    console.print()

    final_answer: str = ""
    source_url = state.get("browser_url", "") if state else ""
    resolved_task = state.get("resolved_task", task) if state else task
    offers = None

    # 流式接收节点更新，保存最近一次非空的最终答案。
    async for chunk in graph.astream(state or initial_state(task, history), stream_mode="updates"):
        for node_name, update in chunk.items():
            _print_update(node_name, update)
            if not update:
                continue
            if node_name == "planner" and update:
                resolved_task = update.get("resolved_task", task)
                if remember_plan is not None:
                    remember_plan(update)
            if "browser_url" in update:
                source_url = update["browser_url"]
            if "taobao_offers" in update:
                offers = update["taobao_offers"]
            if "final_answer" in update and update["final_answer"]:
                final_answer = update["final_answer"]

    console.print()
    console.print(Rule(style="dim"))
    console.print()

    if final_answer:
        # 兼容列表形式的文本块，合并后交给 Rich 渲染 Markdown。
        if isinstance(final_answer, list):
            final_answer = "\n".join(
                p.get("text", str(p)) if isinstance(p, dict) else str(p)
                for p in final_answer if p
            )
        console.print(Markdown(str(final_answer)))
    else:
        console.print("[red]Agent finished but produced no output.[/red]")
    turn: ConversationTurn = {"task": task, "resolved_task": resolved_task, "answer": str(final_answer), "url": source_url}
    if offers is not None:
        turn["taobao_offers"] = offers
    return turn


class TerminalTaobaoBackend(TaobaoMcpBackend):
    async def prepare_login(self, notify, *, timeout=120):
        note = await super().prepare_login(notify, timeout=timeout)
        self.ready = note is None
        return note

    async def browse(self, state: BrowserState) -> dict:
        try:
            if not self.ready:
                status = await self.login_status(reopen=True)
                if status != "ready":
                    return self.wait_for_user(status)
                self.ready = True
            return await super().browse(state)
        except RuntimeError as exc:
            if is_window_closed(exc):
                self.ready = False
                return self.wait_for_user("window_closed")
            raise


def _cli_session():
    client = ShoppingMcpClient.for_project(Path(__file__).resolve().parent)
    backend = TerminalTaobaoBackend(client.call, connection_id=lambda: client.connection_id)
    return client, backend, build_graph(BrowserCascade(), taobao_mcp=backend)


def run_interactive(*, login_first: bool = True, task: str | None = None) -> None:
    if task is None:
        console.print(f"[bold cyan]{APP_NAME}[/bold cyan] · JD-Taobao-MCP / H5")
        console.print(
            f"LLM: SiliconFlow / {model_name() or '未配置'}   Vision: llava:7b (Ollama)\n"
            "可以连续提问，输入 exit 退出。",
            style="dim", markup=False,
        )
    client, backend, graph = _cli_session()
    history: deque[ConversationTurn] = deque(maxlen=4)
    pending: ConversationTurn | None = None
    queued_task = task
    planned: dict = {}

    # 同一个事件循环复用 MCP 子进程，直至终端会话关闭。
    with asyncio.Runner() as runner:
        try:
            if login_first:
                try:
                    login_note = runner.run(backend.prepare_login(lambda message: console.print(message, markup=False)))
                except Exception as exc:
                    console.print(f"淘宝 MCP 启动失败（{type(exc).__name__}）：{exc}", markup=False)
                    raise SystemExit(1) from None
                if login_note:
                    console.print(login_note, markup=False)
                    raise SystemExit(1)
            while True:
                try:
                    if queued_task is not None:
                        command, queued_task = queued_task, None
                    else:
                        command = console.input("[bold]Task:[/bold] ").strip()
                except EOFError:
                    return
                action = command.casefold()
                if action in {"exit", "quit", "/exit", "/quit"}:
                    return
                if not command:
                    continue
                try:
                    if action == "/cancel":
                        backend.cancel_pause()
                        pending = None
                        console.print("已取消待恢复的淘宝查询。")
                        if task is not None:
                            return
                        continue
                    if action in {"/resume", "/reopen"}:
                        if pending is None:
                            console.print("当前没有暂停的淘宝操作。")
                            continue
                        status = runner.run(backend.login_status(reopen=action == "/reopen"))
                        if status != "ready":
                            console.print("请确认淘宝窗口已经打开并完成登录或验证，再输入 /resume。")
                            continue
                        backend.ready = True
                        resumes_detail = backend.has_pending_detail
                        answer = runner.run(backend.resume_after_login())
                        if backend.paused:
                            console.print(Markdown(answer))
                            continue
                        if resumes_detail:
                            turn = {**pending, "answer": answer}
                            if "taobao_offers" in turn:
                                turn["taobao_offers"] = backend.current_offers()
                            console.print(Markdown(answer))
                        else:
                            state = retry_state({**planned, "task": pending["task"]}, list(history))
                            turn = runner.run(run_agent(pending["task"], graph=graph, state=state))
                    elif pending is not None:
                        console.print("请先处理待恢复的淘宝查询。可输入 /resume、/reopen 或 /cancel。")
                        continue
                    else:
                        planned.clear()
                        turn = runner.run(run_agent(command, graph=graph, history=list(history), remember_plan=planned.update))
                except Exception as exc:
                    console.print(f"本轮执行失败（{type(exc).__name__}）：{exc}", markup=False)
                    if task is not None and pending is None:
                        return
                    continue
                if backend.paused:
                    pending = turn
                    console.print("请在淘宝窗口手动完成登录或验证。输入 /resume 继续、/reopen 重开或 /cancel 取消。")
                    continue
                pending = None
                if turn["answer"]:
                    history.append({
                        **turn,
                        "task": turn["task"][:800],
                        "resolved_task": turn.get("resolved_task", turn["task"])[:800],
                        "answer": turn["answer"][:2400],
                    })
                if task is not None:
                    return
        except KeyboardInterrupt:
            console.print("\n已结束对话。")
            raise SystemExit(130) from None
        finally:
            runner.run(client.close())


def main() -> None:
    arguments = [arg for arg in sys.argv[1:] if arg != "--taobao-mcp"]
    if arguments == ["--web"]:
        from web_server import serve
        serve()
    elif arguments == ["--chat"]:
        run_interactive(login_first=False)
    elif arguments:
        run_interactive(login_first=False, task=" ".join(arguments))
    else:
        run_interactive()


if __name__ == "__main__":
    main()
