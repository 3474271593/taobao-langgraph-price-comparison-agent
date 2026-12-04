# 命令行入口。接收任务，运行 LangGraph，展示节点进度与最终答案。
import asyncio
import sys
from collections import deque
from pathlib import Path
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule

from browser_agent import APP_NAME
from browser_agent.graph import build_graph
from browser_agent.browser.cascade import BrowserCascade
from browser_agent.browser.mcp_stdio import ShoppingMcpClient
from browser_agent.browser.taobao_mcp import TaobaoMcpBackend
from browser_agent.siliconflow import model_name
from browser_agent.state import ConversationTurn, initial_state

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
) -> ConversationTurn:
    console.print(Panel(f"[bold]{task}[/bold]", title=APP_NAME, title_align="left", expand=False))
    console.print()

    if graph is None:
        graph = build_graph()
    final_answer: str = ""
    source_url = ""
    resolved_task = task

    # 流式接收节点更新，保存最近一次非空的最终答案。
    async for chunk in graph.astream(initial_state(task, history), stream_mode="updates"):
        for node_name, update in chunk.items():
            _print_update(node_name, update)
            if node_name == "planner":
                source_url = update.get("browser_url", "")
                resolved_task = update.get("resolved_task", task)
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
    return {"task": task, "resolved_task": resolved_task, "answer": str(final_answer), "url": source_url}


def run_interactive(*, login_first: bool = True, use_taobao_mcp: bool = False) -> None:
    source = "JD-Taobao-MCP" if use_taobao_mcp else "Playwright"
    console.print(f"[bold cyan]{APP_NAME}[/bold cyan] · {source}")
    console.print(
        f"LLM: SiliconFlow / {model_name() or '未配置'}   Vision: llava:7b (Ollama)\n"
        "可以连续提问，输入 exit 退出。",
        style="dim",
        markup=False,
    )
    cascade = BrowserCascade(reuse_taobao_session=True)
    client = None
    backend = None
    if use_taobao_mcp:
        project = Path(__file__).resolve().parent
        client = ShoppingMcpClient.for_project(project)
        backend = TaobaoMcpBackend(client.call)
    graph = build_graph(cascade, taobao_mcp=backend) if backend is not None else build_graph(cascade)
    history: deque[ConversationTurn] = deque(maxlen=4)

    # 同一个事件循环让 Playwright 连接在各轮之间保持可用。
    with asyncio.Runner() as runner:
        try:
            if backend is not None:
                try:
                    login_note = runner.run(backend.prepare_login(lambda message: console.print(message, markup=False)))
                except Exception as exc:
                    console.print(f"淘宝 MCP 启动失败（{type(exc).__name__}）：{exc}", markup=False)
                    raise SystemExit(1) from None
                if login_note:
                    console.print(login_note, markup=False)
                    raise SystemExit(1)
            elif login_first:
                login_note = runner.run(cascade.prepare_taobao_login())
                if login_note:
                    console.print(login_note, markup=False)
                    raise SystemExit(1)
            while True:
                try:
                    task = console.input("[bold]Task:[/bold] ").strip()
                except EOFError:
                    return
                if task.casefold() in {"exit", "quit", "/exit", "/quit"}:
                    return
                if not task:
                    continue
                try:
                    if task.casefold() == "/resume" and backend is not None:
                        console.print(Markdown(runner.run(backend.resume())))
                        continue
                    turn = runner.run(run_agent(task, graph=graph, history=list(history)))
                except Exception as exc:
                    console.print(f"本轮执行失败（{type(exc).__name__}）：{exc}", markup=False)
                    continue
                if turn["answer"]:
                    history.append({
                        **turn,
                        "task": turn["task"][:800],
                        "resolved_task": turn.get("resolved_task", turn["task"])[:800],
                        "answer": turn["answer"][:2400],
                    })
        except KeyboardInterrupt:
            console.print("\n已结束对话。")
            raise SystemExit(130) from None
        finally:
            if client is not None:
                runner.run(client.close())
            runner.run(cascade.close())


def main() -> None:
    if sys.argv[1:] in (["--web"], ["--web", "--taobao-mcp"]):
        from web_server import serve
        serve(use_taobao_mcp="--taobao-mcp" in sys.argv)
    elif sys.argv[1:] == ["--chat"]:
        run_interactive(login_first=False)
    elif sys.argv[1:] == ["--taobao-mcp"]:
        run_interactive(use_taobao_mcp=True)
    elif len(sys.argv) > 1:
        asyncio.run(run_agent(" ".join(sys.argv[1:])))
    else:
        run_interactive()


if __name__ == "__main__":
    main()
