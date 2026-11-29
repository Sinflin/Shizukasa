// Pure DOM rendering. No WebSocket or network logic lives here —
// main.js calls these functions, this file only touches the DOM.

const SVG_NS = "http://www.w3.org/2000/svg";
const threadEl = document.getElementById("message-thread");
const emptyStateEl = document.getElementById("empty-state");
const connectionDot = document.getElementById("connection-dot");
const activeNameEl = document.getElementById("active-contact-name");
const activeStatusEl = document.getElementById("active-contact-status");
const sidebarEl = document.getElementById("sidebar");

function createTickSvg(status) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.classList.add("tick");

  if (status === "pending") {
    svg.classList.add("tick-pending");
    const circle = document.createElementNS(SVG_NS, "circle");
    circle.setAttribute("cx", "12");
    circle.setAttribute("cy", "12");
    circle.setAttribute("r", "9");
    const hand = document.createElementNS(SVG_NS, "polyline");
    hand.setAttribute("points", "12 7 12 12 15 14");
    svg.append(circle, hand);
  } else if (status === "delivered") {
    svg.classList.add("tick-double");
    const p1 = document.createElementNS(SVG_NS, "polyline");
    p1.setAttribute("points", "2 13 7 18 14 7");
    const p2 = document.createElementNS(SVG_NS, "polyline");
    p2.setAttribute("points", "9 13 14 18 22 7");
    svg.append(p1, p2);
  } else {
    const p = document.createElementNS(SVG_NS, "polyline");
    p.setAttribute("points", "4 13 9 18 20 7");
    svg.appendChild(p);
  }
  return svg;
}

// Appends one message bubble to the thread and scrolls to the bottom.
// direction must be "incoming" or "outgoing".
export function renderMessage({ msg_id, text, direction, time, status }) {
  if (emptyStateEl) emptyStateEl.style.display = "none";

  const wrapper = document.createElement("div");
  wrapper.className = `message ${direction}`;
  if (msg_id) wrapper.dataset.msgId = msg_id;

  const bubble = document.createElement("span");
  bubble.className = "bubble";
  bubble.textContent = text; // textContent, not innerHTML — don't let peer input render as HTML

  const meta = document.createElement("span");
  meta.className = "meta";
  meta.textContent = time || currentTime();

  if (direction === "outgoing" && status) {
    meta.appendChild(createTickSvg(status));
  }

  wrapper.appendChild(bubble);
  wrapper.appendChild(meta);
  threadEl.appendChild(wrapper);

  threadEl.scrollTop = threadEl.scrollHeight;
}

export function updateMessageStatus(msgId, status) {
  const el = threadEl.querySelector(`.message.outgoing[data-msg-id="${CSS.escape(msgId)}"]`);
  if (!el) return;
  const meta = el.querySelector(".meta");
  if (!meta) return;
  const old = meta.querySelector(".tick");
  if (old) old.remove();
  meta.appendChild(createTickSvg(status));
}

export function clearThread() {
  if (!threadEl) return;
  const messages = threadEl.querySelectorAll(".message");
  messages.forEach((msg) => msg.remove());

  if (emptyStateEl) {
    emptyStateEl.style.display = "";
  }
}

// Toggles the header dot + status text.
export function setConnectionStatus(status) {
  if (typeof status === "boolean") {
    status = status ? "online" : "offline";
  }

  if (connectionDot) {
    connectionDot.classList.toggle("online", status === "online");
    connectionDot.classList.toggle("offline", status === "offline");
  }

  if (activeStatusEl) {
    if (status === "online") {
      activeStatusEl.textContent = "Online";
    } else if (status === "connecting") {
      activeStatusEl.textContent = "Connecting…";
    } else {
      activeStatusEl.textContent = "Offline";
    }
  }
}

export function setActiveContactName(name) {
  if (activeNameEl) {
    activeNameEl.textContent = name;
  }
}

// Reads which sidebar conversation is currently marked .active and
// returns its data-user-id — this is who chat.send() will target.
export function getActiveUserId() {
  const activeItem = document.querySelector(".conversation-item.active");
  return activeItem ? activeItem.dataset.userId : null;
}

export function setActiveConversation(userId) {
  document.querySelectorAll(".conversation-item").forEach((item) => {
    item.classList.toggle("active", item.dataset.userId === userId);
  });
}

export function updateSidebarPreview(userId, text, time) {
  const item = findConversationItem(userId);
  if (!item) return;

  const previewEl = item.querySelector(".convo-preview");
  const timeEl = item.querySelector(".convo-time");

  if (previewEl) previewEl.textContent = text;
  if (timeEl) timeEl.textContent = time || currentTime();
}

export function filterConversations(query) {
  const q = query.trim().toLowerCase();
  document.querySelectorAll(".conversation-item").forEach((item) => {
    const name = item.querySelector(".convo-name")?.textContent.toLowerCase() || "";
    const preview = item.querySelector(".convo-preview")?.textContent.toLowerCase() || "";
    const matches = name.includes(q) || preview.includes(q);
    item.style.display = matches ? "" : "none";
  });
}

export function setSidebarVisibleMobile(visible) {
  if (sidebarEl) {
    sidebarEl.classList.toggle("hidden", !visible);
  }
}

export function currentTime() {
  return new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}
// ---------- Contact list rendering ----------
const contactListEl = document.getElementById("conversation-list");
const contactsEmptyEl = document.getElementById("contacts-empty");

function findConversationItem(userId) {
  return (
    Array.from(document.querySelectorAll(".conversation-item")).find(
      (item) => item.dataset.userId === userId
    ) || null
  );
}

function refreshContactsEmpty() {
  if (contactsEmptyEl) {
    contactsEmptyEl.style.display = contactListEl.children.length ? "none" : "";
  }
}

// Adds one sidebar entry (no-op if it exists). The phone number is both the
// display name and the data-user-id used as the send target.
export function addConversationItem(userId) {
  if (findConversationItem(userId)) return;

  const li = document.createElement("li");
  li.className = "conversation-item";
  li.dataset.userId = userId;

  const avatar = document.createElement("span");
  avatar.className = "avatar";
  avatar.setAttribute("aria-hidden", "true");

  const main = document.createElement("span");
  main.className = "convo-main";

  const top = document.createElement("span");
  top.className = "convo-top";

  const name = document.createElement("span");
  name.className = "convo-name";
  name.textContent = userId; // textContent, never innerHTML

  const time = document.createElement("span");
  time.className = "convo-time";

  const preview = document.createElement("span");
  preview.className = "convo-preview";

  top.append(name, time);
  main.append(top, preview);
  li.append(avatar, main);
  contactListEl.appendChild(li);
  refreshContactsEmpty();
}

export function clearConversationList() {
  contactListEl.replaceChildren();
  refreshContactsEmpty();
}

let toastTimer = null;
export function showToast(message, duration = 3500) {
  let el = document.getElementById("toast-banner");
  if (!el) {
    el = document.createElement("div");
    el.id = "toast-banner";
    el.className = "toast";
    el.setAttribute("role", "status");
    document.body.appendChild(el);
  }
  el.textContent = message; // textContent, never innerHTML
  el.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.classList.remove("visible");
  }, duration);
}
