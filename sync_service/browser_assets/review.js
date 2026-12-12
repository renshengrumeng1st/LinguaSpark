"use strict";

const byId = (id) => document.getElementById(id);
const buttons = Array.from(document.querySelectorAll("[data-rating]"));
const sessionKey = "linguaspark.browser.session";
const pairLinkKey = "linguaspark.browser.pair-link";
const sessionTime = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "medium" });
let token = sessionStorage.getItem(sessionKey);
let current = null;
let revealed = false;
let retry = null;
let busy = false;
let total = null;
let pendingReplacement = null;

function notice(id, message = "") {
  const element = byId(id);
  element.textContent = message;
  element.hidden = !message;
}

function render() {
  byId("login").hidden = Boolean(token);
  byId("pair-link-notice").hidden = !sessionStorage.getItem(pairLinkKey);
  byId("toolbar").hidden = !token;
  if (!token) showPairing(false);
  byId("queue").hidden = !token;
  byId("total").textContent = total === null ? "待复习" : total + " 张待复习";
  byId("card").hidden = current === null;
  byId("empty").hidden = total !== 0;
  byId("mode").textContent = current ? (current.cloze ? "例句挖空" : "回忆词义") : "";
  byId("front").textContent = current?.front ?? "";
  byId("answer").textContent = current?.answer ?? "";
  byId("answer").hidden = !revealed;
  byId("ratings").hidden = !revealed;
  byId("reveal").hidden = revealed;
  byId("pair-code").disabled = busy;
  for (const button of document.querySelectorAll("button")) {
    button.disabled = busy || Boolean(button.dataset.rating && retry && button.dataset.rating !== retry);
  }
}

function showPairing(open) {
  byId("pairing").hidden = !open;
  byId("pair-toggle").setAttribute("aria-expanded", String(open));
}

function resetPairDetails() {
  pendingReplacement = null;
  byId("confirm-replace").hidden = true;
  byId("pair-verification").hidden = true;
  byId("verification-code").textContent = "";
}

function loadPairLink() {
  const incoming = /^#pair=([0-9a-f]{12})$/i.exec(location.hash);
  if (incoming) {
    sessionStorage.setItem(pairLinkKey, incoming[1].toLowerCase());
    history.replaceState(history.state, "", location.pathname + location.search);
  }
  const code = sessionStorage.getItem(pairLinkKey);
  if (/^[0-9a-f]{12}$/.test(code || "")) {
    resetPairDetails();
    byId("pair-code").value = code;
    if (token) showPairing(true);
  }
}

function showSessions(open) {
  byId("sessions").hidden = !open;
  byId("sessions-toggle").setAttribute("aria-expanded", String(open));
  if (!open) byId("session-list").replaceChildren();
}

function clearSession() {
  resetPairDetails();
  showSessions(false);
  byId("pair-code").value = "";
  notice("status");
  token = null;
  sessionStorage.removeItem(sessionKey);
  current = null;
  total = null;
  revealed = false;
  retry = null;
}

async function request(path, body, method = body === undefined ? "GET" : "POST") {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (token) headers.Authorization = "Bearer " + token;
  const response = await fetch("./v1/" + path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
    credentials: "omit",
  });
  if (response.status === 401 && token) {
    clearSession();
    throw new Error("会话已失效，请重新进入。");
  }
  if (response.status === 204) return null;
  const result = await response.json().catch(() => null);
  if (!response.ok || result === null) {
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

async function loadSessions() {
  const result = await request("sessions");
  const list = byId("session-list");
  list.replaceChildren();
  for (const session of result.sessions) {
    const row = document.createElement("li");
    const details = document.createElement("div");
    const title = document.createElement("strong");
    const time = document.createElement("p");
    const created = sessionTime.format(session.created_at * 1000);
    const expires = sessionTime.format(session.expires_at * 1000);
    title.textContent = session.current ? "当前会话" : "其他会话";
    time.textContent = `登录于 ${created} · ${expires} 到期`;
    details.append(title, time);
    row.append(details);
    if (!session.current) {
      const revoke = document.createElement("button");
      revoke.type = "button";
      revoke.className = "quiet";
      revoke.textContent = "撤销";
      revoke.setAttribute("aria-label", `撤销 ${created} 的登录会话`);
      revoke.addEventListener("click", async () => {
        await perform(async () => {
          await request("sessions/" + encodeURIComponent(session.id), undefined, "DELETE");
          row.remove();
          notice("status", "已撤销该会话。");
        });
        if (token && !row.isConnected) byId("sessions-toggle").focus();
      });
      row.append(revoke);
    }
    list.append(row);
  }
}

async function loadQueue() {
  const result = await request("due");
  current = result.cards[0] || null;
  total = result.total;
  revealed = false;
  retry = null;
}

async function claimPair(code, confirmReplace) {
  const claim = await request("pairs/claim", { code, confirm_replace: confirmReplace });
  if (!/^\d{6}$/.test(claim?.verification_code || "")) {
    throw new Error("同步服务未返回有效的核对码，请重试。");
  }
  resetPairDetails();
  sessionStorage.removeItem(pairLinkKey);
  byId("pair-code").value = "";
  byId("verification-code").textContent = claim.verification_code;
  byId("restore-pair").hidden = claim.mode !== "restore";
  byId("pair-verification").hidden = false;
}

byId("sync-address").textContent = new URL("./", location.href).href.replace(/\/$/, "");
byId("login").addEventListener("submit", (event) => {
  event.preventDefault();
  void perform(async () => {
    const key = byId("access");
    token = (await request("login", { code: key.value.trim() })).token;
    key.value = "";
    sessionStorage.setItem(sessionKey, token);
    loadPairLink();
    await loadQueue();
  });
});
byId("pair-toggle").addEventListener("click", () => {
  const open = byId("pairing").hidden;
  showPairing(open);
  if (open) byId("pair-code").focus();
});
byId("pair-code").addEventListener("input", () => {
  sessionStorage.removeItem(pairLinkKey);
  resetPairDetails();
});
byId("pair-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const code = byId("pair-code").value.trim().toLowerCase();
  if (!/^[0-9a-f]{12}$/.test(code)) return;
  void perform(async () => {
    notice("status");
    resetPairDetails();
    const intent = await request("pairs/inspect", { code });
    if (intent.replaces_desktop) {
      pendingReplacement = code;
      byId("confirm-replace").hidden = false;
    } else {
      await claimPair(code, false);
    }
  });
});
byId("approve-replace").addEventListener("click", () => {
  const code = pendingReplacement;
  if (code) void perform(() => claimPair(code, true));
});
byId("cancel-replace").addEventListener("click", () => {
  resetPairDetails();
  byId("pair-code").focus();
});
byId("sessions-toggle").addEventListener("click", () => {
  const open = byId("sessions").hidden;
  showSessions(open);
  if (open) void perform(loadSessions);
});
byId("signout").addEventListener("click", async () => {
  await perform(async () => {
    notice("status");
    try {
      await request("logout", undefined, "POST");
    } catch (error) {
      if (token) throw error;
    }
    sessionStorage.removeItem(pairLinkKey);
    clearSession();
    notice("status", "已退出。");
  });
  if (!token) byId("access").focus();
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
window.addEventListener("hashchange", () => {
  if (!busy) {
    loadPairLink();
    render();
  }
});
loadPairLink();
render();
if (token) void perform(loadQueue);
