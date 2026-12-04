# 基于 LangGraph 的淘宝商品智能比价 Agent

个人开发项目 · `Taobao-langgraph-price-comparison-agent`

用自然语言指定淘宝商品、型号、容量或预算，在本地对话工作台及终端里查看可核对的页面报价。第二轮可以继续问最低价、对应规格或店铺。项目也支持提供网页链接后围绕页面正文提问。

## 功能

- **淘宝查价与比对**：Playwright 读取搜索结果中的商品、规格和价格，按预算过滤并按需排序。结构化报价按商品规格和价格口径分组，报告可包含原商品链接、已确认的店铺和采集时间。价格是当次页面的展示值，可能随账号、地区、库存和促销变化。
- **多轮对话**：Agent 每次最多参考本会话最近四轮回答。对已确认报价的部分追问可以复用已有结果，更新价格的问题可以重新搜索。
- **本地浏览器与人工验证**：淘宝使用独立的持久化浏览器配置。登录、验证码和安全验证由用户在淘宝窗口中完成。工作台在 MCP 模式下提供重新打开窗口、继续和取消查询的操作。
- **双浏览器后端**：默认直接使用 Playwright。可选接入外置 JD-Taobao-MCP，由本项目负责搜索参数、报价整理及后续对话。兼容的 MCP 服务可提供商品卡截图，再由本机 Ollama `llava:7b` 辅助补齐缺失的店铺名。
- **网页问答**：先尝试 HTTP 获取正文，必要时回退到 Playwright，用 DOM 信息或带标号的截图辅助导航，再根据页面内容生成答案。

## 架构与工作流

```mermaid
flowchart LR
    Entry["终端 / 本地 Web"] --> P["planner · 识别任务与预算"]
    P -->|参考历史回答| A["answer · 网页问答或追问"]
    P -->|需要网页证据| B["browser_skill · Playwright / MCP"]
    P -->|可直接返回| E["输出"]
    B -->|网页问答| A
    B -->|商品搜索| X["extractor · 结构化商品"]
    B -->|受阻或 MCP 指定商品详情| R["responder · 汇总"]
    X --> C["comparator · 报价比对"]
    C --> R
    A --> E
    R --> E
```

[工作流](browser_agent/graph.py) 由 LangGraph `StateGraph` 编排。[BrowserState](browser_agent/state.py) 在节点间传递任务、网页信息、报价、历史和最终答案。节点返回状态增量，路由根据规划结果、取页状态和任务类别选择下一步。文本规划和网页问答使用 SiliconFlow。结构化淘宝报价优先由 Python 处理，正文商品提取和比较可使用文本模型。CLI 按节点显示执行进度，Web 在本机服务进程中管理会话。

## 安装与运行

需要 Python 3.11+、[uv](https://docs.astral.sh/uv/) 和可调用文本模型的 SiliconFlow 账号。以下 PowerShell 命令在包含 `main.py` 的目录执行。

```powershell
uv sync
uv run playwright install chromium
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

在新建的 `.env` 中配置以下字段。已有 `.env` 时直接编辑现有文件。

| 配置                     | 用途                                             |
| ------------------------ | ------------------------------------------------ |
| `SILICONFLOW_API_KEY`  | 填入自己的 API Key，模板留空                     |
| `SILICONFLOW_MODEL`    | 填入账号可用的完整文本模型 ID                    |
| `SILICONFLOW_BASE_URL` | 客户端要求使用 `https://api.siliconflow.cn/v1` |

如需本机视觉辅助，安装 [Ollama](https://ollama.com/)，运行 `ollama pull llava:7b` 后启动服务。桌面版已运行时可直接使用，其他环境可启动 `ollama serve`。

### 启动工作台

```powershell
uv run python main.py --web
```

打开 [本地对话工作台](http://127.0.0.1:4173/)。首次打开显示标有「示例」的演示报价。提交问题后开始查询。Enter 发送，Shift+Enter 换行。浏览器在当前标签页用 `sessionStorage` 保存展示记录。同一标签页刷新可以找回记录。停止服务会清除内存中的 Agent 上下文和待恢复任务。

### 启动终端

```powershell
uv run python main.py --chat
uv run python main.py "淘宝找 500 元以内的无线耳机，按价格从低到高比较"
```

`--chat` 直接进入对话，首次淘宝任务再检查登录。直接运行 `uv run python main.py` 时先打开淘宝登录检查，确认登录后进入对话。传入完整问题只运行一轮。输入 `exit` 或按 Ctrl+C 结束。若淘宝提示登录或验证，在当前浏览器窗口手动完成。

### 接入可选的 JD-Taobao-MCP

另行安装兼容的 [JD-Taobao-MCP](https://github.com/HaonanYu123/JD-Taobao-MCP) 服务及其依赖。把以下两个示意路径改为本机实际位置。若 MCP 与 Agent 共用 Python 环境，可省略 `TAOBAO_MCP_PYTHON`。未配置服务路径时，程序会尝试使用项目同级目录中已有的 `JD-Taobao-MCP-source-63a4e14/server.py`。

```powershell
uv sync --extra taobao-mcp
uv run --extra taobao-mcp playwright install chromium
$env:TAOBAO_MCP_SERVER = (Resolve-Path '..\JD-Taobao-MCP\server.py').Path
$env:TAOBAO_MCP_PYTHON = (Resolve-Path '..\JD-Taobao-MCP\.venv\Scripts\python.exe').Path
uv run --extra taobao-mcp python main.py --web --taobao-mcp
```

为避免两个入口争用同一浏览器会话，停止工作台后再使用 `uv run --extra taobao-mcp python main.py --taobao-mcp` 启动终端模式。Web 遇到登录或验证时，在淘宝窗口完成后点击「检查并继续」。终端模式可输入 `/resume`。支持移动端和电脑端搜索的服务可用 `TAOBAO_SEARCH_MODE` 设为 `mobile` 或 `pc`。截图店铺回填要求服务返回 `shop_card_capture` 并提供 `capture_taobao_shop_cards` 工具，同时需要本机 Ollama。外置服务版本会影响报价字段和截图能力。

## 使用示例

1. 「请在淘宝查询 iPhone 17 256GB，按价格从低到高整理。」
2. 「刚才最低价是哪家店？价格口径是什么？」
3. 「阅读 https://www.python.org/about/，概括 Python 的主要用途。」

## 项目结构

```text
main.py                        CLI 入口与节点进度
web_server.py                   本地 HTTP 工作台与会话接口
web_agent.py                    Web 会话、暂停和恢复
web/                            HTML、CSS、JavaScript
browser_agent/
  graph.py, state.py             LangGraph 编排与共享状态
  siliconflow.py                 文本模型客户端
  browser/                       浏览器级联、报价采集、MCP 客户端
  nodes/                         规划、取页、提取、比对和作答节点
  prompts/                       模型提示词模板
.env.example                     公开配置模板
pyproject.toml                   项目元数据与依赖
test_*.py                        单元测试与本地集成测试
```

## 离线验证

```powershell
uv run --extra taobao-mcp python -m unittest discover -v
```

默认离线测试使用 Mock 和本地夹具。部分 MCP 浏览器测试需要已安装的 Chrome 和上述工作区同级 MCP 源码，环境不齐时会跳过缺少源码的用例。单独运行 `uv run python test_siliconflow_api.py` 会对 SiliconFlow 发起一次真实请求。

## 运行数据

本地密钥放在 `.env`，浏览器登录数据保存在 `.browser-profile/`。应用的 Web 服务只监听本机回环地址。LangGraph 没有配置持久化 Checkpointer。文本模型调用可能发送任务、历史或用于作答的网页文本。视觉处理使用本机 Ollama。测试输出、浏览器数据和本地配置由 `.gitignore` 排除。

## MCP 与视觉模型

- JD-Taobao-MCP 是独立的可选服务，按其项目的 MIT 许可证分发。[项目](https://github.com/HaonanYu123/JD-Taobao-MCP) · [许可证](https://github.com/HaonanYu123/JD-Taobao-MCP/blob/main/LICENSE)
- 本项目通过 Ollama 调用 `llava:7b`。Ollama 的该标签列出 Apache License 2.0，项目目录不包含模型权重。[模型及许可信息](https://ollama.com/library/llava:7b)
