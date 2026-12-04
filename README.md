# Taobao-langgraph-price-comparison-agent

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB) ![LangGraph](https://img.shields.io/badge/LangGraph-StateGraph-21554B) ![MCP Stdio](https://img.shields.io/badge/MCP-stdio-334155) ![Playwright](https://img.shields.io/badge/Playwright-Chromium-2E7541)

基于 LangGraph 与 MCP 的淘宝商品智能比价 Agent。输入“淘宝找 iPhone 17 256GB，预算 6000 元，哪家便宜”，Agent 会将需求拆成检索关键词、容量、预算和排序条件，从淘宝 H5 商品卡读取报价，再按商品、规格和价格口径给出可回查的比较结果。

每个报价都关联商品链接。你可以在同一会话里追问某个容量的价格、核对最低报价对应的店铺，也可以粘贴普通网页链接，基于页面正文提问。

## 运行效果

**从自然语言发起比价。** 工作台保留当前对话，并在检索期间显示执行状态。

![Web 工作台收到“告诉我哪家苹果17的256G便宜”，正在查询商品](docs/images/shopping-query.png)

**从报价回到商品。** 结果列出商品链接、页面价格，以及已识别的规格和店铺；展开完整报告可查看分组比较。下图是一次查询的页面记录，实际价格、优惠和库存以访问时的商品页为准。

![iPhone 17 查询结果，显示 256GB、规格未确认、店铺名称和各商品的页面标价](docs/images/price-comparison.png)

## 核心功能

| 场景 | Agent 如何处理 |
| --- | --- |
| 用自然语言选商品 | 从当前需求与最近对话提取搜索词、价格上下界与排序方向；收到淘宝或天猫商品链接时保留商品身份，直接读取详情。 |
| 比较不同商家的报价 | 校验 H5 落地页及搜索词，过滤预算和可识别的容量规格，区分页面标价、券后价等口径，列出组内最低价及并列报价。 |
| 核对店铺 | 优先读取商品卡店名，必要时通过商品卡截图或对应详情补充。多款商品并列最低时，可指定链接进一步核对。 |
| 多轮追问与人工接续 | 按会话复用最近四轮上下文与已取得的报价。遇到登录或验证，可在淘宝窗口完成操作后继续当前查询。 |
| 阅读普通网页 | 优先提取网页正文，需要页面交互时使用 Playwright。回答结合问题、访问地址与读取到的内容。 |
| Web 与 CLI | Web 提供会话列表、进度提示、商品链接和完整报告；CLI 支持连续对话、单次任务与恢复命令。 |

## 技术架构

```mermaid
flowchart TB
    Entry["Web 工作台 · CLI"] --> Graph["LangGraph StateGraph · BrowserState"]
    Graph --> Plan["任务规划与文本问答"]
    Plan <--> Cloud["HTTPX · SiliconFlow 文本模型"]
    Graph --> Skill["Browser Skill · 取页与工具选择"]
    Skill --> Client["ShoppingMcpClient · asyncio 请求队列"]
    Client <-->|stdio| Server["JD-Taobao-MCP 子进程"]
    Server --> H5["Playwright · 淘宝 H5 搜索与详情"]
    Skill --> Page["普通网页 · HTTP 正文或 Playwright"]
    Skill -. 商品卡截图 .-> Vision["LangChain ChatOllama · 本地视觉识别"]
    Page -. 视觉取页 .-> Vision
    Skill --> Data["结构化报价或页面正文"]
    Data --> Result["分组比价报告或网页回答"]
    Result --> Entry
```

### Agent 工作流程

```mermaid
flowchart TD
    Input["用户输入与本会话最近四轮上下文"] --> P["Planner"]
    P -->|已有容量报价或规划结束| Done(["返回本轮结果"])
    P -->|对话追问| A["Answer"]
    P -->|需要页面证据| B["Browser Skill"]
    B -->|购物| M["MCP Server · 读取淘宝 H5"]
    M -->|搜索报价核验通过| X["Extractor · 接收结构化报价"]
    X --> C["Comparator · 按组比较"]
    C --> R["Responder"]
    M -->|详情或取页受阻| R
    M -. 需要登录或人工验证 .-> Wait["入口保存待处理任务"]
    Wait -. 完成验证后继续查询 .-> B
    Wait -. 恢复指定详情或取消 .-> Done
    B -->|普通网页| W["提取正文或驱动页面"]
    W -->|已取得内容| A
    W -->|受阻| R
    R --> Done
    A --> Done
```

图中六个 LangGraph 节点为 Planner、Browser Skill、Answer、Extractor、Comparator 和 Responder。MCP 服务、网页读取器是 Browser Skill 调用的工具。虚线恢复路径由 Web 或 CLI 入口协调，重试搜索时沿用原规划的关键词、预算和排序条件。[查看图定义](browser_agent/graph.py) · [查看恢复状态](browser_agent/state.py)

## 工程实现

- **状态驱动路由。** 各节点按需更新同一份 `BrowserState`。Planner 用 Pydantic 校验模型输出，再按任务类型与浏览结果分流；命中已确认容量的历史报价时，可直接返回对应记录。
- **跨进程工具调用。** 一个长期运行的 asyncio 任务持有 MCP `ClientSession`，通过队列和 Future 将工具响应交回调用方。搜索与普通工具分别设置超时，连接中断后，下次调用会新建工作任务并重新确认浏览器状态。[MCP 客户端](browser_agent/browser/mcp_stdio.py)
- **可核对的价格比较。** 后端检查商品 ID、链接和价格证据，排除定金、月供、区间价等歧义金额。容量明确时可按 GB/TB 过滤；可识别的 iPhone 17 系列型号可归并，其他商品以名称、规格和价格口径分组。报告区分“搜索页最低报价”和“已识别店铺中的最低报价”。[报价解析与比较](browser_agent/browser/taobao_offers.py)
- **文本与视觉分工。** SiliconFlow 负责理解需求和组织文字回答。商品卡缺少店名时，Agent 可用本机 Ollama 读取截图中可见的完整店名，并标注识别来源；证据不足时保留“店铺未确认”。[淘宝工具适配](browser_agent/browser/taobao_mcp.py)
- **会话隔离与任务恢复。** Web 以会话 ID 隔离对话与报价，同一时刻由一个任务使用共享淘宝浏览器。待恢复任务记录所属会话和原查询状态，支持重新打开窗口、检查并继续或取消。任务状态保存在当前服务进程内，淘宝登录资料可在本机跨次启动复用。[会话协调](web_agent.py)

### 技术栈

| 技术 | 模块 | 职责 |
| --- | --- | --- |
| Python 3.11+、asyncio | 运行时 | 驱动异步工具调用、模型请求和工作流执行 |
| LangGraph、Pydantic | 规划与编排 | 定义状态图、条件边和结构化计划 |
| HTTPX、SiliconFlow | 文本模型 | 生成任务计划、网页回答与对话回复 |
| MCP Python SDK、Playwright | 淘宝工具层 | 通过标准输入输出连接子进程，操作可见 Chromium 浏览器 |
| LangChain Core、ChatOllama | 本地视觉 | 组织多模态消息，调用 `llava:7b` 读取截图 |
| HTTPX、Trafilatura | 普通网页 | 获取 HTML 并提取正文，按需转入浏览器交互 |
| Python HTTP Server、原生 JavaScript、Rich | 交互层 | 提供本地 Web 工作台与终端报告 |

## 项目结构

```text
main.py                         CLI 与 Web 启动入口
web_server.py                   本机 HTTP 服务与前端静态资源
web_agent.py                    Web 会话、执行进度与任务恢复
web/                            工作台界面与交互
browser_agent/
├── graph.py                    节点注册与条件路由
├── state.py                    工作流状态、对话记录与重试状态
├── siliconflow.py              云端文本模型客户端
├── nodes/                      任务规划、取页、问答、提取、比较与报告
├── browser/                    MCP 通信、淘宝报价解析和普通网页驱动
└── prompts/                    任务规划与问答模板
patches/                        淘宝 H5 配套补丁与第三方许可
.env.example                    环境配置模板
pyproject.toml                  Python 版本与运行依赖
```

## 快速开始

准备 Python 3.11 或更高版本、Git、uv、可用的 SiliconFlow 文本模型，以及可打开浏览器窗口的桌面环境。以下 PowerShell 命令从本项目根目录执行。[uv 安装说明](https://docs.astral.sh/uv/getting-started/installation/)

### 1. 安装 Agent 并配置文本模型

```powershell
uv sync
uv run playwright install chromium
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

编辑本地 `.env`，将尖括号中的值替换为自己的配置。

```dotenv
SILICONFLOW_API_KEY=<你的 API Key>
SILICONFLOW_MODEL=<账号可用且支持 JSON 输出的文本模型 ID>
SILICONFLOW_BASE_URL=https://api.siliconflow.cn/v1
```

文本模型会收到当前任务、相关对话或用于作答的网页正文。密钥放在本地 `.env`，浏览器登录资料由本机独立资料目录保存。

### 2. 配置淘宝 H5 工具服务

Agent 按需启动外置 JD-Taobao-MCP 子进程。淘宝查询需要配套服务提供 H5 搜索、商品详情和商品卡截图工具。已部署该服务时，将以下配置写入 Agent 的 `.env`，路径可相对于 Agent 根目录。

```dotenv
TAOBAO_MCP_SERVER=../JD-Taobao-MCP-source-63a4e14/server.py
```

默认使用 Agent 的 Python 环境。如果服务使用独立虚拟环境，再设置 `TAOBAO_MCP_PYTHON`，指向已安装 MCP、Playwright 和 python-dotenv 的解释器。启动时 Agent 会为子进程启用移动 H5 模式和只读配置。

**配套源码要求。** 仓库中的 H5 补丁适用于已包含 `capture_taobao_shop_cards` 及商品卡价格提取扩展的服务源码。公开上游提交 `63a4e14` 缺少这部分扩展，直接克隆该提交无法完成淘宝功能的全新安装。持有配套基线源码时，可先检查补丁是否已应用，再按需安装；已部署的服务可直接跳过此步。[上游源码](https://github.com/HaonanYu123/JD-Taobao-MCP/tree/63a4e143ad54d1d7ea9d7fa85615283beaaf3f1d) · [配套补丁](patches/jd-taobao-mcp-h5.patch)

```powershell
$mcpDir = '..\JD-Taobao-MCP-source-63a4e14'
$mcpPatch = (Resolve-Path 'patches/jd-taobao-mcp-h5.patch').Path
git -C $mcpDir apply --reverse --check $mcpPatch 2>$null
if ($LASTEXITCODE -ne 0) {
    git -C $mcpDir apply --check $mcpPatch
    if ($LASTEXITCODE -ne 0) { throw '需要匹配的配套 MCP 源码' }
    git -C $mcpDir apply $mcpPatch
    if ($LASTEXITCODE -ne 0) { throw '应用 H5 补丁失败' }
}
```

**可选视觉识别。** 安装并启动本机 Ollama 后，运行 `ollama pull llava:7b` 下载视觉模型。它用于商品卡店名识别与普通网页的截图驱动；基础的商品卡文本解析和价格比较可独立运行。[Ollama 模型说明](https://ollama.com/library/llava:7b)

### 3. 选择交互入口

**Web 工作台**

```powershell
uv run python main.py --web
```

打开 [本地工作台](http://127.0.0.1:4173/)。同一 Python 服务提供页面和 API。首次淘宝任务按窗口提示手动登录；如遇验证，完成后在工作台点击“检查并继续”。

**CLI**

```powershell
# 连续对话，首次淘宝任务时再检查登录
uv run python main.py --chat

# 单次比价
uv run python main.py "淘宝找 500 元以内的无线耳机，按价格从低到高比较"
```

无参数运行 `uv run python main.py` 会先检查淘宝登录再进入对话。终端暂停时可输入 `/reopen`、`/resume` 或 `/cancel`，输入 `exit` 退出。Web 与 CLI 共用本机淘宝浏览器资料目录，请一次选择一个入口运行淘宝任务。

## 使用示例

| 意图 | 可以这样提问 |
| --- | --- |
| 商品检索与预算 | 淘宝找 300 到 500 元的无线耳机，按价格从低到高列出。 |
| 指定容量与排序 | 查淘宝 iPhone 17 256GB，预算不超过 6000 元，按价格从高到低比较。 |
| 复用上一轮报价 | 那 256GB 的多少钱？ |
| 核实店铺 | 上一轮最低价是哪家店？ |
| 普通网页问答 | 阅读 https://docs.python.org/zh-cn/3/library/asyncio.html ，说明 asyncio 适合处理什么任务。 |

## 开源许可与来源

JD-Taobao-MCP 采用 MIT 许可，配套补丁随仓库保留上游版权与许可声明。可选视觉模型按模型发布方列出的条款使用。[上游 MIT 许可](patches/JD-Taobao-MCP.LICENSE) · [LLaVA 模型与许可](https://ollama.com/library/llava:7b)
