"use strict";

const byId = (id) => document.getElementById(id);
const buttons = Array.from(document.querySelectorAll("[data-rating]"));
const sessionKey = "linguaspark.browser.session";
let token = sessionStorage.getItem(sessionKey);
let current = null;
let revealed = false;
let retry = null;
let busy = false;
let total = null;

function notice(id, message = "") {
  const element = byId(id);
  element.textContent = message;
  element.hidden = !message;
}

function render() {
  byId("login").hidden = Boolean(token);
  byId("toolbar").hidden = !token;
  if (!token) showPairing(false);
  byId("queue").hidden = !token;
  byId("total").textContent = total === null ? "待复习" : total + " 张待复习";
  byId("card").hidden = current === null;
  byId("empty").hidden = total !== 0;
  if (current) {
    byId("mode").textContent = current.cloze ? "例句挖空" : "回忆词义";
    byId("front").textContent = current.front;
    byId("answer").textContent = current.answer;
  }
  byId("answer").hidden = !revealed;
  byId("ratings").hidden = !revealed;
  byId("reveal").hidden = revealed;
  for (const button of document.querySelectorAll("button")) {
    button.disabled = busy || Boolean(button.dataset.rating && retry && button.dataset.rating !== retry);
  }
}

function showPairing(open) {
  byId("pairing").hidden = !open;
  byId("pair-toggle").setAttribute("aria-expanded", String(open));
}

function clearSession() {
  token = null;
  sessionStorage.removeItem(sessionKey);
  current = null;
  total = null;
  revealed = false;
  retry = null;
}

async function request(path, body) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (token) headers.Authorization = "Bearer " + token;
  const response = await fetch("./v1/" + path, {
    method: body === undefined ? "GET" : "POST",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
    credentials: "omit",
  });
  const result = response.status === 204 ? null : await response.json();
  if (!response.ok) {
    if (response.status === 401 && token) {
      clearSession();
      throw new Error("会话已失效，请重新进入。");
    }
    throw new Error(typeof result?.detail === "string" ? result.detail : "请求未完成，请重试。");
  }
  return result;
}

async function perform(action) {
  if (busy) return;
  busy = true;
  notice("error");
  render();
  try {
    await action();
  } catch (error) {
    notice("error", error instanceof TypeError ? "暂时无法连接复习服务，请检查网络后重试。" : error.message);
  } finally {
    busy = false;
    render();
  }
}

async function loadQueue() {
  const result = await request("due");
  current = result.cards[0] || null;
  total = result.total;
  revealed = false;
  retry = null;
}

byId("sync-address").textContent = new URL("./", location.href).href.replace(/\/$/, "");
byId("login").addEventListener("submit", (event) => {
  event.preventDefault();
  void perform(async () => {
    const key = byId("access");
    token = (await request("login", { code: key.value.trim() })).token;
    key.value = "";
    sessionStorage.setItem(sessionKey, token);
    await loadQueue();
  });
});
byId("pair-toggle").addEventListener("click", () => {
  const open = byId("pairing").hidden;
  showPairing(open);
  if (open) byId("pair-code").focus();
});
byId("pair-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void perform(async () => {
    const field = byId("pair-code");
    await request("pairs/claim", { code: field.value.trim() });
    field.value = "";
    showPairing(false);
    notice("status", "配对已确认。请在电脑上点击「完成绑定」，同步后回到这里刷新。");
  });
});
byId("signout").addEventListener("click", () => {
  clearSession();
  notice("status");
  notice("error");
  render();
  byId("access").focus();
});
byId("refresh").addEventListener("click", () => {
  notice("status");
  void perform(loadQueue);
});
byId("reveal").addEventListener("click", () => {
  revealed = true;
  render();
  byId("answer").focus();
});
for (const button of buttons) {
  button.addEventListener("click", () => {
    if (!current || !revealed) return;
    const rating = button.dataset.rating;
    if (retry && retry !== rating) return;
    void perform(async () => {
      retry = rating;
      const result = await request("reviews", {
        instance_id: current.instance_id,
        round_id: current.round_id,
        rating,
      });
      const dueAt = result.state?.schedule?.due_at;
      const next = dueAt ? new Date(dueAt * 1000).toLocaleString("zh-CN") : "";
      notice("status", result.applied ? (next ? "下次复习 " + next : "复习已记录。") : "这张卡已在另一端更新。");
      current = null;
      total = null;
      retry = null;
      await loadQueue();
    });
  });
}
render();
if (token) void perform(loadQueue);
