"use strict";
const get = id => document.getElementById(id);
const input = get("prompt");
const example = {
  task: "帮我找 500 元以内的无线耳机，按价格从低到高比较。",
  answer: "示例数据：青禾 Air，169 元，入耳式基础款；青禾 Air Plus，239 元，半入耳式轻量款；青禾 Pro，329 元，入耳式，支持主动降噪。三款相差最多 160 元。",
  sample: true,
  items: [
    { name: "青禾 Air", specs: "入耳式 · 基础款", price: 169 },
    { name: "青禾 Air Plus", specs: "半入耳式 · 轻量", price: 239 },
    { name: "青禾 Pro", specs: "入耳式 · 主动降噪", price: 329 },
  ],
};
const firstChat = {id: crypto.randomUUID(), title: "无线耳机比价示例", turns: [example], draft: "", scroll: 0};
const chats = [firstChat];
let current = firstChat;
let running = false;
const prices = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const waiting = new Set(["login_required", "verification_required", "window_closed"]);
// 保留现有存储键，让升级前同一标签页的会话仍能恢复。
const storageKey = "xunye-conversations-v1";

try {
  const saved = JSON.parse(sessionStorage.getItem(storageKey));
  if (saved) {
    for (const chat of saved.chats) {
      for (const turn of chat.turns) {
        if (turn.pending && !waiting.has(turn.status)) turn.error = "上次请求未在此页面完成，请重试。";
        turn.pending = false;
      }
      chats.unshift(chat);
    }
    current = chats.find(chat => chat.id === saved.current) || firstChat;
  }
} catch { /* The page can still run without browser storage. */ }

function saveChats() {
  try {
    sessionStorage.setItem(storageKey, JSON.stringify({
      current: current.id, chats: chats.filter(chat => chat !== firstChat).reverse(),
    }));
  } catch { /* The page can still run without browser storage. */ }
}

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

function link(url, text) {
  try {
    const dest = new URL(url);
    if (!["http:", "https:"].includes(dest.protocol)) return null;
    const a = el("a", "", text);
    a.href = dest.href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  } catch { return null; }
}

function products(turn) {
  const box = el("div");
  box.append(el("h2", "", turn.sample ? "无线耳机比价示例" : "商品比价结果"));
  if (turn.sample) box.append(el("p", "summary", "三款都符合预算，最低价与最高价相差 160 元。"));
  const head = el("div", "product-head");
  head.append(el("span", "", "商品与规格"), el("span", "", turn.sample ? "示例价格" : "页面价格"));
  box.append(head);
  const min = Math.min(...turn.items.map(item => item.price).filter(Number.isFinite));
  for (const item of turn.items) {
    const row = el("div", "product");
    const info = el("div");
    const name = el("strong");
    name.append(link(item.url, item.name) || document.createTextNode(item.name));
    info.append(name);
    const details = [item.specs, item.shop, item.price_basis].filter(Boolean).join(" · ");
    if (details) info.append(el("div", "spec", details));
    let price = Number.isFinite(item.price) ? "¥ " + prices.format(item.price) : "未标价";
    if (Number.isFinite(item.price_max) && item.price_max !== item.price) price += "–" + prices.format(item.price_max);
    row.append(info, el("span", (turn.sample ? item.price === min : item.lowest) ? "price lowest" : "price", price));
    box.append(row);
  }
  return box;
}

function renderTurn(turn) {
  const section = el("article", "turn");
  section.append(el("p", "bubble", turn.task), el("div", "agent", "Agent"));
  if (turn.pending) {
    section.append(el("p", "notice", turn.stage || "正在处理问题…"));
  } else if (turn.error && !turn.status) {
    const retry = el("button", "retry", "重试");
    retry.disabled = running;
    retry.onclick = () => sendTurn(current, turn);
    section.append(el("p", "notice", turn.error), retry);
  } else {
    if (turn.items?.length) section.append(products(turn));
    if (turn.html) {
      const report = el("div", "report");
      // HTML is rendered by the local Markdown parser with raw HTML and images disabled.
      report.innerHTML = turn.html;
      for (const a of report.querySelectorAll("a")) {
        const clean = link(a.getAttribute("href"), a.textContent);
        a.replaceWith(clean || document.createTextNode(a.textContent));
      }
      if (turn.items?.length) {
        const details = el("details");
        details.append(el("summary", "", "完整比价报告"), report);
        section.append(details);
      } else section.append(report);
      const source = link(turn.url, "查看来源网页");
      if (source) section.append(source);
    }
    if (turn.message || turn.error) section.append(el("p", "notice", turn.error || turn.message));
    if (waiting.has(turn.status)) {
      const controls = el("div", "recovery");
      for (const [action, label] of [["reopen", "重新打开淘宝窗口"], ["continue", "检查并继续"], ["cancel", "取消查询"]]) {
        const button = el("button", "retry", label);
        button.disabled = running;
        button.onclick = () => sendTurn(current, turn, action);
        controls.append(button);
      }
      section.append(controls);
    } else if (turn.status === "taobao_busy" || turn.status === "failed") {
      const retry = el("button", "retry", "重试");
      retry.disabled = running;
      retry.onclick = () => sendTurn(current, turn);
      section.append(retry);
    }
  }
  return section;
}

function draw() {
  const nav = get("chats");
  nav.replaceChildren();
  for (const chat of chats) {
    const button = el("button", "", chat.title);
    button.title = chat.title;
    button.setAttribute("aria-current", String(chat === current));
    button.onclick = () => select(chat);
    nav.append(button);
  }
  const area = get("messages");
  area.replaceChildren(...current.turns.map(renderTurn));
  if (!current.turns.length) {
    const empty = el("div", "empty");
    empty.append(el("h2", "", "开始新对话"), el("p", "", "告诉我你的商品和预算，或粘贴网页链接并提出问题。"));
    area.append(empty);
  }
  const pending = current.turns.some(turn => waiting.has(turn.status));
  input.placeholder = pending ? "请先继续或取消当前查询…" :
    current.turns.length && current !== firstChat ? "继续追问，或粘贴网页链接…" : "输入问题，或粘贴网页链接…";
  get("send").disabled = running || pending;
  input.disabled = pending;
  saveChats();
}

function sizeInput() {
  input.style.height = "auto";
  input.style.height = input.scrollHeight + "px";
}

function drawer(open) {
  get("sidebar").classList.toggle("open", open);
  get("overlay").hidden = !open;
  get("toggle").setAttribute("aria-expanded", String(open));
  if (open) get("new-chat").focus();
}

function select(chat) {
  current.draft = input.value;
  current.scroll = get("viewport").scrollTop;
  current = chat;
  input.value = chat.draft;
  drawer(false);
  draw();
  sizeInput();
  get("viewport").scrollTop = chat.scroll;
  input.focus();
}

function scrollToEnd() {
  const area = get("viewport");
  area.scrollTop = area.scrollHeight;
}

async function sendTurn(chat, turn, action) {
  if (running) return;
  running = true;
  turn.pending = true;
  delete turn.error;
  get("announce").textContent = "正在处理问题";
  draw();
  scrollToEnd();
  const stages = {planning: "正在理解问题…", browsing: "正在读取页面或查询商品…", extracting: "正在整理结果…"};
  const timer = setInterval(async () => {
    try {
      const response = await fetch("/api/chat/status/" + chat.id);
      const {stage} = await response.json();
      if (turn.pending && stages[stage] && turn.stage !== stages[stage]) {
        turn.stage = stages[stage];
        if (current === chat) {
          const notice = get("messages").children[chat.turns.indexOf(turn)]?.querySelector(".notice");
          if (notice) notice.textContent = turn.stage;
        }
      }
    } catch { /* The chat request reports connection errors. */ }
  }, 1000);
  try {
    const body = action ? {conversation_id: chat.id, action} : {conversation_id: chat.id, task: turn.task};
    const response = await fetch(action ? "/api/chat/resume" : "/api/chat", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "本轮执行失败，请重试。");
    Object.assign(turn, {message: "", html: "", items: [], url: ""}, data);
  } catch (error) {
    turn.error = error instanceof TypeError ? "连接失败，请确认本地服务已启动，再重试。" : error.message;
  } finally {
    clearInterval(timer);
    delete turn.stage;
    running = false;
    turn.pending = false;
    const visiting = current === chat;
    const area = get("viewport");
    const wasNearEnd = area.scrollHeight - area.clientHeight - area.scrollTop < 80;
    draw();
    if (visiting && wasNearEnd) get("messages").children[chat.turns.indexOf(turn)].scrollIntoView({block:"start"});
    get("announce").textContent = turn.error || turn.message || "已收到回答";
  }
}

get("composer").onsubmit = event => {
  event.preventDefault();
  const task = input.value.trim();
  if (!task || get("send").disabled) { input.focus(); return; }
  if (current === firstChat) {
    input.value = "";
    get("new-chat").click();
  }
  if (!current.turns.length) current.title = task;
  const turn = { task };
  current.turns.push(turn);
  current.draft = input.value = "";
  sizeInput();
  sendTurn(current, turn);
};
input.oninput = sizeInput;
input.onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    get("composer").requestSubmit();
  }
};
get("new-chat").onclick = () => {
  const blank = chats.find(chat => !chat.turns.length && !chat.draft && (chat !== current || !input.value.trim()));
  const chat = blank || {id: crypto.randomUUID(), title: "新对话", turns: [], draft: "", scroll: 0};
  if (!blank) chats.unshift(chat);
  select(chat);
};
get("toggle").onclick = () => drawer(true);
get("overlay").onclick = () => { drawer(false); get("toggle").focus(); };
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && !get("overlay").hidden) { drawer(false); get("toggle").focus(); }
});
matchMedia("(max-width: 680px)").addEventListener("change", () => drawer(false));
input.value = current.draft;
sizeInput();
draw();
