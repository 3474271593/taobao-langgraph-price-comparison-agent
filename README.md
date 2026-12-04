# 基于 LangGraph 的淘宝商品智能比价 Agent

用自然语言指定商品、型号、规格和预算，在本地 Web 工作台或终端查看淘宝报价。报价来自本次淘宝 H5 查询，可能随账号、地区、库存和活动变化。多轮对话可复用最近四轮上下文，也可以提供普通网页链接进行问答。

## 工作流

```mermaid
flowchart LR
    Entry["CLI 或 Web"] --> P["Planner"]
    P -->|历史报价或直接回答| A["Answer 或已有报价"]
    P --> B["Browser Skill"]
    B -->|淘宝| M["JD-Taobao-MCP stdio"]
    M --> H["淘宝 H5"]
    H --> X["Extractor"]
    X --> C["Comparator"]
    C --> R["Responder"]
    B -->|普通网页| W["HTTP、A11y、视觉取页"]
    W --> A
    H -->|指定商品详情或受阻| R
```

[LangGraph](browser_agent/graph.py) 负责任务分流。[MCP 后端](browser_agent/browser/taobao_mcp.py) 核验实际 H5 落地页和搜索关键词。报价按商品规格及价格口径分组，支持预算过滤、升降序和并列最低价。商品参考链接保留商品 ID 及 SKU，Agent 需要打开详情时使用淘宝 H5。商品卡截图可通过本机 Ollama `llava:7b` 识别可见的店铺名称。

## 安装与配置

需要 Python 3.11+、[uv](https://docs.astral.sh/uv/)、可用的 SiliconFlow 文本模型和独立的 [JD-Taobao-MCP](https://github.com/HaonanYu123/JD-Taobao-MCP) 服务。以下 PowerShell 命令在本项目根目录执行。

```powershell
uv sync
uv run playwright install chromium
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

在本地 `.env` 填写 `SILICONFLOW_API_KEY` 和账号可用的 `SILICONFLOW_MODEL`。默认地址为 `https://api.siliconflow.cn/v1`。将配套 MCP 源码放在项目同级的 `JD-Taobao-MCP-source-63a4e14` 目录，或者在 `.env` 指定 `TAOBAO_MCP_SERVER` 指向实际的 `server.py`。MCP 可共用 Agent 的 Python 环境。使用独立环境时设置 `TAOBAO_MCP_PYTHON` 指向安装了 MCP、Playwright、python-dotenv 的解释器。相对路径以 Agent 根目录为准。

当前工作区的同级服务源码已经包含 H5 补丁。其他环境可以按下面的命令把本项目的[配套补丁](patches/jd-taobao-mcp-h5.patch)应用到同一基线源码。

```powershell
$mcpPatch = (Resolve-Path 'patches/jd-taobao-mcp-h5.patch').Path
Push-Location '..\JD-Taobao-MCP-source-63a4e14'
try {
    git apply --check $mcpPatch
    if ($LASTEXITCODE -eq 0) { git apply $mcpPatch }
} finally { Pop-Location }
```

Agent 启动外置服务时固定传入 `TAOBAO_SEARCH_MODE=mobile`、`TAOBAO_H5_ONLY=true` 和只读配置。入口在桌面 Chrome 或其他 Chromium 浏览器里承载淘宝 H5，淘宝认证可按平台流程合法重定向。登录、验证码和安全验证在淘宝窗口里手动完成。共享的外置服务按启动环境启用该项目的 H5 约束。

## 启动

```powershell
uv run python main.py --web
uv run python main.py
uv run python main.py --chat
uv run python main.py "淘宝找 500 元以内的无线耳机，按价格从低到高比较"
```

- Web 工作台地址为 `http://127.0.0.1:4173/`。首次淘宝任务检查登录，遇到登录或验证时可使用「重新打开窗口」「检查并继续」「取消」。每个会话独立维护历史报价和待恢复任务。
- 无参数 CLI 先检查淘宝登录，`--chat` 直接打开终端对话。终端可输入 `/resume` 继续、`/reopen` 重开窗口或 `/cancel` 取消本轮。使用 `exit` 或 Ctrl+C 结束。单次查询在需要人工处理时也支持上述命令。
- 旧命令中的 `--taobao-mcp` 和 `--extra taobao-mcp` 仍可使用。Web 和终端共用本地浏览器资料目录，同一时间启动一个入口可避免争用 Chromium 资料锁。
- 默认端口被占用时，可运行 `uv run python -c "from web_server import serve; serve(port=4174)"`，再访问 `http://127.0.0.1:4174/`。

## 验证

```powershell
uv run python -m compileall -q browser_agent main.py web_agent.py web_server.py
node --check web/app.js
```

## 运行数据

密钥保存在本地 `.env`，淘宝会话保存在 `.browser-profile/jd-taobao-mcp/`。Web 服务只监听本机回环地址。LangGraph 的会话状态保存在当前进程内，浏览器登录资料可跨进程复用。文本模型会收到任务、相关历史或用于作答的网页正文。商品卡店铺识别使用本机 Ollama。

JD-Taobao-MCP 是外置 MIT 项目，配套补丁保留[许可声明](patches/JD-Taobao-MCP.LICENSE)。本机可选的 `llava:7b` 模型及许可详见[Ollama 模型页面](https://ollama.com/library/llava:7b)。
