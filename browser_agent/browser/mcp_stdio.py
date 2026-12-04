"""Keep the MCP SDK and its stdio subprocess in one asyncio task across turns."""
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timedelta
from http import HTTPStatus
from pathlib import Path

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED, CallToolResult

_TOOL_READ_TIMEOUT = timedelta(seconds=75)


class ShoppingMcpError(RuntimeError):
    """MCP 不可用或未返回可用结果。"""


class ShoppingMcpConnectionError(ShoppingMcpError):
    """本轮连接失效，下次使用需要确认新的浏览器会话。"""


class ShoppingMcpClient:
    def __init__(self, server: Path, profile_dir: Path, *, python: str | None = None):
        self._server = server.resolve()
        self._profile_dir = profile_dir.resolve()
        self._python = python or sys.executable
        self._log_file = self._profile_dir.parent / "taobao-mcp.log"
        self._requests: asyncio.Queue[tuple[str, dict, asyncio.Future] | None] = asyncio.Queue()
        self._worker: asyncio.Task[ShoppingMcpError | None] | None = None
        self._inflight: asyncio.Future | None = None
        self._closing = False

    @property
    def connection_id(self) -> object | None:
        worker = self._worker
        return worker if worker is not None and not worker.done() and not self._closing else None

    async def call(self, name: str, arguments: dict) -> dict:
        if self._closing:
            raise ShoppingMcpError("淘宝 MCP 正在关闭。")
        if self._worker is not None and self._worker.done():
            # Retire requests left behind by an exited stdio worker.
            if not self._worker.cancelled():
                self._worker.exception()
            self._requests = asyncio.Queue()
            self._worker = None
        if self._worker is None:
            self._worker = asyncio.create_task(self._serve())
        worker = self._worker
        future = asyncio.get_running_loop().create_future()
        self._requests.put_nowait((name, arguments, future))
        try:
            done, _ = await asyncio.wait({future, worker}, return_when=asyncio.FIRST_COMPLETED)
            if future in done:
                return future.result()
            if not worker.cancelled():
                if (error := worker.exception()) is not None:
                    raise ShoppingMcpError(f"淘宝 MCP 子进程启动或通信失败（{type(error).__name__}）。") from error
                if (error := worker.result()) is not None:
                    raise error
            raise ShoppingMcpConnectionError("淘宝 MCP 连接已经关闭。")
        except asyncio.CancelledError:
            active = self._inflight is future
            future.cancel()
            if active:
                # 等旧连接和浏览器关闭，避免下一轮排进已失效的队列。
                await asyncio.wait({worker})
            raise
        finally:
            future.cancel()

    @classmethod
    def for_project(cls, project: Path) -> "ShoppingMcpClient":
        project = project.resolve()
        default_server = project.parent / "JD-Taobao-MCP-source-63a4e14" / "server.py"
        server = Path(os.getenv("TAOBAO_MCP_SERVER") or default_server).expanduser()
        python = os.getenv("TAOBAO_MCP_PYTHON", "").strip()
        if python:
            path = Path(python).expanduser()
            if path.is_absolute() or path.parent != Path(".") or (project / path).is_file():
                python = str((project / path).resolve())
        return cls(project / server, project / ".browser-profile" / "jd-taobao-mcp", python=python)

    async def close(self) -> None:
        worker = self._worker
        if worker is None:
            return
        if not self._closing:
            self._closing = True
            if self._inflight is not None:
                self._inflight.cancel()
            self._requests.put_nowait(None)
        try:
            await asyncio.wait({worker}, timeout=8)
        finally:
            if not worker.done():
                worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            if self._worker is worker:
                self._worker = None
                self._requests = asyncio.Queue()
                self._closing = False

    async def _serve(self) -> ShoppingMcpError | None:
        if not self._server.is_file():
            return ShoppingMcpError("找不到 JD-Taobao-MCP 的 server.py，请检查 TAOBAO_MCP_SERVER。")

        env = {"BROWSER_PROFILE_DIR": str(self._profile_dir), "PLAYWRIGHT_HEADLESS": "false",
               "ARTIFACTS_DIR": str(self._profile_dir.parent / "mcp-artifacts"),
               "ALLOW_STATE_CHANGING_ACTIONS": "false", "PYTHONUTF8": "1",
               "TAOBAO_SEARCH_MODE": "mobile", "TAOBAO_H5_ONLY": "true"}
        parameters = StdioServerParameters(
            command=self._python,
            args=[str(self._server)],
            cwd=str(self._server.parent),
            env=env,
        )
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=75)) as session:
                async with asyncio.timeout(20):
                    await session.initialize()
                while (request := await self._requests.get()) is not None and not self._closing:
                    name, arguments, future = request
                    if future.cancelled():
                        continue
                    self._inflight = future
                    try:
                        # Mobile search has three 30-second waits in addition to navigation.
                        timeout = timedelta(minutes=4) if name == "search_products" else _TOOL_READ_TIMEOUT
                        operation = asyncio.create_task(session.call_tool(name, arguments, read_timeout_seconds=timeout))
                        try:
                            done, _ = await asyncio.wait({operation, future}, return_when=asyncio.FIRST_COMPLETED)
                            if operation not in done:
                                return ShoppingMcpConnectionError("淘宝 MCP 请求已取消，连接将重新建立。")
                            response = operation.result()
                        finally:
                            if not operation.done():
                                operation.cancel()
                                await asyncio.gather(operation, return_exceptions=True)
                        data = self._decode(response)
                    except (BrokenResourceError, ClosedResourceError, EndOfStream):
                        return ShoppingMcpConnectionError("淘宝 MCP 连接已经关闭。")
                    except McpError as exc:
                        if exc.error.code == CONNECTION_CLOSED:
                            return ShoppingMcpConnectionError("淘宝 MCP 连接已经关闭。")
                        if exc.error.code == HTTPStatus.REQUEST_TIMEOUT:
                            return ShoppingMcpConnectionError(str(self._tool_failure(name, exc)))
                        if not future.done():
                            future.set_exception(self._tool_failure(name, exc))
                    except Exception as exc:
                        if not future.done():
                            future.set_exception(self._tool_failure(name, exc))
                    else:
                        if not future.done():
                            future.set_result(data)
                    finally:
                        self._inflight = None
                try:
                    async with asyncio.timeout(4):
                        await session.call_tool("browser_close", {})
                except Exception:
                    pass  # Closing stdio also terminates the child process.
        return None

    def _tool_failure(self, name: str, exc: Exception) -> ShoppingMcpError:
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
            return ShoppingMcpError(f"{message}（无法写入 {self._log_file}：{log_error}）")
        return ShoppingMcpError(f"{message}（日志：{self._log_file}）")

    @staticmethod
    def _decode(response: CallToolResult) -> dict:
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
