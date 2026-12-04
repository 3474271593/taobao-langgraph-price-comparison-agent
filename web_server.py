"""Serve the local shopping and webpage Q&A workspace on the loopback interface."""
import asyncio
import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError

from browser_agent import APP_NAME
from browser_agent.browser.cascade import BrowserCascade
from browser_agent.browser.mcp_stdio import ShoppingMcpClient
from web_agent import WebAgent

WEB = Path(__file__).resolve().parent / "web"
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class Question(BaseModel):
    task: str = Field(min_length=1, max_length=4000)
    conversation_id: UUID


class Recovery(BaseModel):
    conversation_id: UUID
    action: Literal["reopen", "continue", "cancel"]


class LocalWebServer(ThreadingHTTPServer):
    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            # Windows 的 SO_REUSEADDR 可让两个实例同时接收同一端口的请求。
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_handler(agent, loop, port):
    busy = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_request(self, code="-", size="-"):
            prefix = "/api/chat/status/"
            if self.path.startswith(prefix):
                self.log_message('"%s %s{conversation_id} %s" %s %s',
                                 self.command, prefix, self.request_version, code, size)
            else:
                super().log_request(code, size)

        def reply(self, status, body, content_type="application/json; charset=utf-8"):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            prefix = "/api/chat/status/"
            if self.path.startswith(prefix):
                try:
                    conversation_id = UUID(self.path.removeprefix(prefix))
                except ValueError:
                    return self.reply(400, {"error": "会话编号无效。"})
                return self.reply(200, {"stage": agent.progress(conversation_id)})
            if self.path not in ASSETS:
                return self.reply(404, {"error": "页面不存在"})
            name, mime = ASSETS[self.path]
            self.reply(200, (WEB / name).read_bytes(), mime)

        def do_POST(self):
            if self.path not in {"/api/chat", "/api/chat/resume"}:
                return self.reply(404, {"error": "接口不存在"})
            host = self.headers.get("Host")
            if host not in {f"127.0.0.1:{port}", f"localhost:{port}"} or self.headers.get("Origin") != f"http://{host}":
                return self.reply(403, {"error": "请在本机首页提交问题。"})
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "请输入有效的问题。"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 256_000:
                    return self.reply(413, {"error": "消息过长，请缩短后重试。"})
                body = self.rfile.read(length)
                model = Question if self.path == "/api/chat" else Recovery
                request = model.model_validate_json(body)
                if isinstance(request, Question) and not request.task.strip():
                    raise ValueError("empty")
            except (ValueError, ValidationError):
                return self.reply(400, {"error": "请输入有效的问题。"})
            if not busy.acquire(blocking=False):
                return self.reply(409, {"error": "Agent 正在处理另一条请求，请稍后重试。"})
            try:
                if isinstance(request, Question):
                    work = agent.chat(request.conversation_id, request.task.strip())
                else:
                    work = agent.recover(request.conversation_id, request.action)
                reply = asyncio.run_coroutine_threadsafe(work, loop).result()
                self.reply(200, reply)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                logging.exception("%s 请求处理失败", APP_NAME)
                self.reply(500, {"error": "本轮执行失败，请检查模型或淘宝浏览器连接后重试。"})
            finally:
                busy.release()

    return Handler


def serve(port=4173):
    cascade = BrowserCascade()
    client = ShoppingMcpClient.for_project(WEB.parent)
    agent = WebAgent(cascade, client)
    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        with LocalWebServer(("127.0.0.1", port), make_handler(agent, loop, port)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            print(f"{APP_NAME} · http://127.0.0.1:{port}/", flush=True)
            try:
                runner.run(asyncio.Event().wait())
            except KeyboardInterrupt:
                pass
            finally:
                server.shutdown()
                runner.run(client.close())
