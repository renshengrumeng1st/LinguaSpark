"use strict";

const byId = (id) => document.getElementById(id);
const buttons = Array.from(document.querySelectorAll("[data-rating]"));
let scanSession = null;
let pendingScan = null;
let opening = true;
let refreshTimer;
let waitingForSync = false;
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
  byId("pairing").hidden = opening || Boolean(scanSession);
  byId("toolbar").hidden = !scanSession;
  byId("queue").hidden = !scanSession;
  byId("total").textContent = total === null ? "正在加载" : total + " 张待复习";
  byId("card").hidden = current === null;
  byId("empty").hidden = total !== 0;
  byId("empty-title").textContent = waitingForSync ? "正在等待电脑同步" : "当前没有到期词卡";
  byId("empty-hint").textContent = waitingForSync
    ? "请保持电脑端运行，词卡同步后会自动显示。"
    : "如果电脑还有待复习的词卡，请在电脑上点「立即同步」，再刷新这里。";
  byId("mode").textContent = current ? (current.cloze ? "例句挖空" : "回忆词义") : "";
  byId("front").textContent = current?.front ?? "";
  byId("answer").textContent = current?.answer ?? "";
  byId("answer").hidden = !revealed;
  byId("ratings").hidden = !revealed;
  byId("reveal").hidden = revealed;
  for (const button of document.querySelectorAll("button")) {
    button.disabled = busy || Boolean(button.dataset.rating && retry && button.dataset.rating !== retry);
  }
}

function clearSession() {
  clearTimeout(refreshTimer);
  waitingForSync = false;
  scanSession = null;
  current = null;
  total = null;
  revealed = false;
  retry = null;
  notice("status");
}

async function request(path, body) {
  const headers = {"X-LinguaSpark": "web"};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (scanSession) headers["X-LinguaSpark-Session"] = scanSession;
  const response = await fetch("./v1/" + path, {
    method: body === undefined ? "GET" : "POST",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
    credentials: "same-origin",
    redirect: "error",
  });
  if (response.status === 401) {
    clearSession();
    throw new Error("手机授权已失效或浏览器未保存授权，请重新扫码。");
  }
  if (response.status === 204) return null;
  const result = await response.json().catch(() => null);
  if (!response.ok || result === null) {
    if (path === "web-scan" && response.status === 410) pendingScan = null;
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
  if (total) waitingForSync = false;
  revealed = false;
  retry = null;
}

byId("sync-address").textContent = new URL("./", location.href).href.replace(/\/$/, "");
byId("signout").addEventListener("click", () => {
  void perform(async () => {
    await request("web-logout", {});
    clearSession();
    notice("status", "已退出。");
  });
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

function waitForFirstSync(remaining) {
  clearTimeout(refreshTimer);
  if (!waitingForSync || !remaining || !scanSession || total !== 0 || byId("error").textContent) {
    waitingForSync = false;
    render();
    return;
  }
  refreshTimer = setTimeout(async () => {
    await perform(loadQueue);
    waitForFirstSync(remaining - 1);
  }, 2000);
}

async function openDeck() {
  if (busy) {
    if (location.hash) setTimeout(openDeck, 250);
    return;
  }
  // Only the non-secret marker travels in the request URL. The ticket stays in the fragment.
  const url = new URL(location.href);
  const link = /^#scan=([A-Za-z0-9_-]{43})(?:[?&].*)?$/.exec(url.hash);
  const legacy = /^#pair=/i.test(url.hash);
  const scanning = legacy || url.searchParams.get("open") === "scan" || /^#scan=/.test(url.hash);
  if (link || scanning) {
    history.replaceState(history.state, "", url.pathname);
    clearSession();
    pendingScan = link ? link[1] : null;
  }
  opening = true;
  byId("retry-session").hidden = true;
  notice("status", "正在打开词库…");
  await perform(async () => {
    if (legacy) throw new Error("这是旧版配对码。请退出旧版电脑端，用新版重新生成二维码。");
    if (scanning && !link) throw new Error("扫码链接不完整，请用手机相机重新扫描电脑上的新二维码。");
    if (pendingScan) {
      const result = await request("web-scan", {ticket: pendingScan});
      pendingScan = null;
      scanSession = result.session_id;
      waitingForSync = true;
    } else {
      scanSession = (await request("web-session")).session_id;
    }
    if (scanSession) await loadQueue();
  });
  opening = false;
  notice("status");
  byId("retry-session").hidden = !pendingScan && (scanning || Boolean(scanSession) || !byId("error").textContent);
  waitForFirstSync(10);
  render();
}
byId("retry-session").addEventListener("click", openDeck);
window.addEventListener("hashchange", openDeck);
window.addEventListener("pageshow", (event) => {
  if (event.persisted) location.reload();
});
async function checkAccess() {
  if (document.hidden || !scanSession || busy) return;
  const active = scanSession;
  try {
    const state = await request("web-session");
    if (!busy && active === scanSession && state.session_id !== active) {
      clearSession();
      notice("error", "手机授权已失效，请重新扫码。");
      render();
    }
  } catch {
    // A network interruption does not revoke a session.
  }
}
window.setInterval(checkAccess, 30000);
document.addEventListener("visibilitychange", checkAccess);
void openDeck();
