"""Keep the MCP SDK and its stdio subprocess in one asyncio task across turns."""
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path


class ShoppingMcpClient:
    def __init__(self, server: Path, profile_dir: Path):
        self._server = server.resolve()
        self._profile_dir = profile_dir.resolve()
        self._log_file = self._profile_dir.parent / "taobao-mcp.log"
        self._requests: asyncio.Queue[tuple[str, dict, asyncio.Future] | None] = asyncio.Queue()
        self._worker: asyncio.Task | None = None

    async def call(self, name: str, arguments: dict) -> dict:
        if self._worker is not None and self._worker.done():
            # Retire requests left behind by an exited stdio worker.
            if not self._worker.cancelled():
                self._worker.exception()
            self._requests = asyncio.Queue()
            self._worker = None
        if self._worker is None:
            self._worker = asyncio.create_task(self._serve())
        future = asyncio.get_running_loop().create_future()
        self._requests.put_nowait((name, arguments, future))
        try:
            done, _ = await asyncio.wait({future, self._worker}, return_when=asyncio.FIRST_COMPLETED)
            if future in done:
                return future.result()
            await self._worker
            raise RuntimeError("淘宝 MCP 连接已经关闭。")
        finally:
            future.cancel()

    @classmethod
    def for_project(cls, project: Path) -> "ShoppingMcpClient":
        default_server = project.parent / "JD-Taobao-MCP-source-63a4e14" / "server.py"
        server = Path(os.getenv("TAOBAO_MCP_SERVER") or default_server).expanduser()
        return cls(server, project / ".browser-profile" / "jd-taobao-mcp")

    async def close(self) -> None:
        if self._worker is not None:
            self._requests.put_nowait(None)
            try:
                await asyncio.wait_for(self._worker, timeout=8)
            except (Exception, asyncio.CancelledError):
                pass  # Terminated connections and startup failures were reported by call().

    async def _serve(self) -> None:
        if not self._server.is_file():
            raise RuntimeError("找不到 JD-Taobao-MCP 的 server.py，请检查 TAOBAO_MCP_SERVER。")
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError as exc:
            raise RuntimeError("请用 uv run --extra taobao-mcp 启动 MCP 模式。") from exc

        env = {"BROWSER_PROFILE_DIR": str(self._profile_dir), "PLAYWRIGHT_HEADLESS": "false",
               "ALLOW_STATE_CHANGING_ACTIONS": "false", "PYTHONUTF8": "1"}
        if "TAOBAO_SEARCH_MODE" in os.environ:
            env["TAOBAO_SEARCH_MODE"] = os.environ["TAOBAO_SEARCH_MODE"]
        parameters = StdioServerParameters(
            command=os.getenv("TAOBAO_MCP_PYTHON") or sys.executable,
            args=[str(self._server)],
            cwd=str(self._server.parent),
            env=env,
        )
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=75)) as session:
                async with asyncio.timeout(20):
                    await session.initialize()
                while (request := await self._requests.get()) is not None:
                    name, arguments, future = request
                    if future.cancelled():
                        continue
                    try:
                        # Mobile search has three 30-second waits in addition to navigation.
                        timeout = timedelta(minutes=4) if name == "search_products" else None
                        response = await session.call_tool(name, arguments, read_timeout_seconds=timeout)
                        data = self._decode(response)
                    except Exception as exc:
                        if not future.done():
                            future.set_exception(self._tool_failure(name, exc))
                    else:
                        if not future.done():
                            future.set_result(data)
                try:
                    async with asyncio.timeout(4):
                        await session.call_tool("browser_close", {})
                except Exception:
                    pass  # Closing stdio also terminates the child process.

    def _tool_failure(self, name: str, exc: Exception) -> RuntimeError:
        # Keep the diagnostic line, omit request arguments, URL parameters and call logs.
        detail = next((line.strip() for line in str(exc).splitlines() if line.strip()), type(exc).__name__)
        detail = re.sub(r"(https?://[^\s?#]+)[?#]\S+", r"\1", detail)
        detail = re.sub(r"(?i)\b(cookie|authorization|password|token|api[_-]?key)\s*[:=].*", r"\1=<已隐藏>", detail)
        message = f"淘宝 MCP 工具 {name} 失败：{detail[:500]}"
        try:
            self._log_file.parent.mkdir(parents=True, exist_ok=True)
            with self._log_file.open("a", encoding="utf-8") as log:
                log.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}\n")
        except OSError as log_error:
            return RuntimeError(f"{message}（无法写入 {self._log_file}：{log_error}）")
        return RuntimeError(f"{message}（日志：{self._log_file}）")

    @staticmethod
    def _decode(response) -> dict:
        if response.isError:
            detail = next((block.text for block in response.content
                           if block.type == "text" and block.text.strip()), "服务端未返回错误详情")
            raise RuntimeError(detail)
        if isinstance(response.structuredContent, dict):
            return response.structuredContent
        for block in response.content:
            if block.type == "text":
                try:
                    data = json.loads(block.text)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    return data
        raise RuntimeError("淘宝 MCP 返回了无法识别的数据。")
