// Pure DOM rendering. No WebSocket or network logic lives here —
// main.js calls these functions, this file only touches the DOM.

const SVG_NS = "http://www.w3.org/2000/svg";
const threadEl = document.getElementById("message-thread");
const emptyStateEl = document.getElementById("empty-state");
const connectionDot = document.getElementById("connection-dot");
const activeNameEl = document.getElementById("active-contact-name");
const activeStatusEl = document.getElementById("active-contact-status");
const sidebarEl = document.getElementById("sidebar");
const headerE2eeEl = document.getElementById("header-e2ee");
const verifyBtnEl = document.getElementById("verify-key-btn");
const keyBannerEl = document.getElementById("key-change-banner");
const keyBannerTextEl = document.getElementById("key-change-text");
const storageNoticeEl = document.getElementById("storage-notice");
const presenceToggleEl = document.getElementById("presence-toggle-btn");
const verifyDialogEl = document.getElementById("verify-dialog");
const verifyPeerEl = document.getElementById("verify-peer-phone");
const verifyStateEl = document.getElementById("verify-status-badge");
const verifyDigitsEl = document.getElementById("verify-safety-number");

const confirmDialogEl = document.getElementById("confirm-dialog");
const confirmTitleEl = document.getElementById("confirm-title");
const confirmTextEl = document.getElementById("confirm-text");
const confirmOkEl = document.getElementById("confirm-ok-btn");
const confirmCancelEl = document.getElementById("confirm-cancel-btn");

function createStatusEl(status) {
  if (status !== "failed") return createTickSvg(status);
  const el = document.createElement("span");
  el.className = "not-delivered";
  el.textContent = "Not delivered";
  return el;
}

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
    meta.appendChild(createStatusEl(status));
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
  meta.querySelector(".tick, .not-delivered")?.remove();
  meta.appendChild(createStatusEl(status));
}

export function clearThread() {
  if (!threadEl) return;
  const messages = threadEl.querySelectorAll(".message");
  messages.forEach((msg) => msg.remove());

  if (emptyStateEl) {
    emptyStateEl.style.display = "";
  }
}

// Our own connection, not the contact's presence. With a chat open the wording
// has to make that clear.
export function setConnectionStatus(status) {
  if (connectionDot) {
    connectionDot.classList.remove("hidden");
    connectionDot.classList.toggle("online", status === "online");
    connectionDot.classList.toggle("offline", status === "offline");
  }

  if (activeStatusEl) {
    if (status === "online") {
      activeStatusEl.textContent = "Online";
    } else if (status === "connecting") {
      activeStatusEl.textContent = "Connecting…";
    } else {
      activeStatusEl.textContent = getActiveUserId() ? "You're offline" : "Offline";
    }
  }
}

function formatLastSeen(isoStr) {
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function setPeerPresenceHeader({ online, lastSeen, typing }) {
  if (!activeStatusEl || !connectionDot) return;
  if (typing) {
    connectionDot.classList.add("hidden");
    activeStatusEl.textContent = "typing…";
    return;
  }
  if (online) {
    connectionDot.classList.remove("hidden", "offline");
    connectionDot.classList.add("online");
    activeStatusEl.textContent = "Online";
    return;
  }
  if (lastSeen) {
    const formatted = formatLastSeen(lastSeen);
    connectionDot.classList.remove("hidden", "online");
    connectionDot.classList.add("offline");
    activeStatusEl.textContent = formatted ? `Last seen ${formatted}` : "";
    return;
  }
  connectionDot.classList.remove("online", "offline");
  connectionDot.classList.add("hidden");
  activeStatusEl.textContent = "";
}

export function setContactOnline(userId, online) {
  const item = findConversationItem(userId);
  if (!item) return;
  const dot = item.querySelector(".presence-dot");
  if (dot) dot.classList.toggle("online", !!online);
}

export function clearAllPresenceDots() {
  document.querySelectorAll(".presence-dot").forEach((dot) => dot.classList.remove("online"));
}

export function setActiveContactName(name) {
  if (activeNameEl) {
    activeNameEl.textContent = name;
  }
}

export function setE2eeHeader(visible, verified = false) {
  if (headerE2eeEl) {
    headerE2eeEl.classList.toggle("hidden", !visible);
  }
  if (verifyBtnEl) {
    verifyBtnEl.textContent = verified ? "Verified" : "Verify";
    verifyBtnEl.classList.toggle("verified", !!verified);
  }
}

export function showKeyChangeBanner(peerPhone) {
  if (!keyBannerEl || !keyBannerTextEl) return;
  keyBannerTextEl.textContent = `Security key for ${peerPhone} changed. Sending is paused until you accept the new key.`;
  keyBannerEl.classList.remove("hidden");
}

export function hideKeyChangeBanner() {
  if (keyBannerEl) keyBannerEl.classList.add("hidden");
}

export function showStorageNotice() {
  if (storageNoticeEl) storageNoticeEl.classList.remove("hidden");
}

export function hideStorageNotice() {
  if (storageNoticeEl) storageNoticeEl.classList.add("hidden");
}

export function setPresenceToggleLabel(visibility) {
  if (presenceToggleEl) {
    presenceToggleEl.textContent = visibility === "nobody" ? "Presence: Nobody" : "Presence: Contacts";
  }
}

export function openVerifyDialog(peerPhone, safetyDigits, verified) {
  if (!verifyDialogEl) return;
  if (verifyPeerEl) verifyPeerEl.textContent = `Contact: ${peerPhone}`;
  if (verifyStateEl) verifyStateEl.textContent = verified ? "Status: Verified" : "Status: Not yet verified";
  if (verifyDigitsEl) {
    verifyDigitsEl.textContent = safetyDigits.replace(/(.{5})/g, "$1 ").trim();
  }
  if (typeof verifyDialogEl.showModal === "function") {
    verifyDialogEl.showModal();
  } else {
    verifyDialogEl.setAttribute("open", "");
  }
}

export function closeVerifyDialog() {
  if (!verifyDialogEl) return;
  if (typeof verifyDialogEl.close === "function") {
    verifyDialogEl.close();
  } else {
    verifyDialogEl.removeAttribute("open");
  }
}

// Resolves to true only if the user presses the confirm button.
export function confirmAction({ title, message, confirmLabel }) {
  if (confirmDialogEl.open) return Promise.resolve(false);
  confirmTitleEl.textContent = title;
  confirmTextEl.textContent = message;
  confirmOkEl.textContent = confirmLabel;
  confirmDialogEl.returnValue = "";
  return new Promise((resolve) => {
    confirmDialogEl.addEventListener("close", () => resolve(confirmDialogEl.returnValue === "confirm"), {
      once: true,
    });
    confirmDialogEl.showModal();
  });
}

export function closeConfirmDialog() {
  if (confirmDialogEl.open) confirmDialogEl.close();
}

confirmOkEl.addEventListener("click", () => confirmDialogEl.close("confirm"));
confirmCancelEl.addEventListener("click", () => confirmDialogEl.close());

export function getActiveUserId() {
  const activeItem = document.querySelector(".conversation-item.active");
  return activeItem ? activeItem.dataset.userId : null;
}

export function setActiveConversation(userId) {
  document.querySelectorAll(".conversation-item").forEach((item) => {
    const active = item.dataset.userId === userId;
    item.classList.toggle("active", active);
    const openBtn = item.querySelector(".convo-open");
    if (active) openBtn.setAttribute("aria-current", "true");
    else openBtn.removeAttribute("aria-current");
  });
}

export function getConversationIds() {
  return Array.from(document.querySelectorAll(".conversation-item"), (item) => item.dataset.userId);
}

export function updateSidebarPreview(userId, text, time) {
  const item = findConversationItem(userId);
  if (!item) return;

  const previewEl = item.querySelector(".convo-preview");
  const timeEl = item.querySelector(".convo-time");

  if (previewEl) previewEl.textContent = text;
  if (timeEl) timeEl.textContent = time || currentTime();
}

// True when the user can actually see this chat: it is open, the tab is in front,
// and on small screens the contact list isn't covering it.
export function isThreadVisible(userId) {
  if (getActiveUserId() !== userId || document.visibilityState !== "visible") return false;
  return !window.matchMedia("(max-width: 760px)").matches || sidebarEl.classList.contains("hidden");
}

export function setUnreadCount(userId, count) {
  const badge = findConversationItem(userId)?.querySelector(".convo-unread");
  if (!badge) return;
  badge.hidden = count === 0;
  badge.textContent = count > 99 ? "99+" : String(count);
  badge.setAttribute("aria-label", `${count} unread`);
}

const baseTitle = document.title;
export function setTitleUnread(total) {
  document.title = total > 0 ? `(${total}) ${baseTitle}` : baseTitle;
}

export function filterConversations(query) {
  const q = query.trim().toLowerCase();
  let shown = 0;
  document.querySelectorAll(".conversation-item").forEach((item) => {
    const name = item.querySelector(".convo-name")?.textContent.toLowerCase() || "";
    const preview = item.querySelector(".convo-preview")?.textContent.toLowerCase() || "";
    const matches = name.includes(q) || preview.includes(q);
    item.style.display = matches ? "" : "none";
    if (matches) shown += 1;
  });
  searchEmptyEl.hidden = shown > 0 || contactListEl.children.length === 0;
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
const searchEmptyEl = document.getElementById("search-empty");
const requestsSectionEl = document.getElementById("requests-section");
const requestsListEl = document.getElementById("requests-list");

export function renderContactRequests(requests, onAccept, onDecline) {
  if (!requestsSectionEl || !requestsListEl) return;
  requestsListEl.replaceChildren();
  if (!requests || requests.length === 0) {
    requestsSectionEl.classList.add("hidden");
    return;
  }
  requestsSectionEl.classList.remove("hidden");
  for (const req of requests) {
    const li = document.createElement("li");
    li.className = "request-item";

    const phoneSpan = document.createElement("span");
    phoneSpan.textContent = req.from_phone_number;

    const actions = document.createElement("span");
    actions.className = "request-actions";

    const acceptBtn = document.createElement("button");
    acceptBtn.type = "button";
    acceptBtn.className = "request-btn accept";
    acceptBtn.textContent = "Accept";
    acceptBtn.addEventListener("click", () => onAccept(req.from_phone_number));

    const declineBtn = document.createElement("button");
    declineBtn.type = "button";
    declineBtn.className = "request-btn";
    declineBtn.textContent = "Decline";
    declineBtn.addEventListener("click", () => onDecline(req.from_phone_number));

    actions.append(acceptBtn, declineBtn);
    li.append(phoneSpan, actions);
    requestsListEl.appendChild(li);
  }
}

export function clearContactRequests() {
  if (requestsListEl) requestsListEl.replaceChildren();
  if (requestsSectionEl) requestsSectionEl.classList.add("hidden");
}

export function removeConversationItem(userId) {
  const item = findConversationItem(userId);
  if (item) item.remove();
  refreshContactsEmpty();
}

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

export function addConversationItem(userId) {
  if (findConversationItem(userId)) return false;

  const li = document.createElement("li");
  li.className = "conversation-item";
  li.dataset.userId = userId;

  // A real button, so contacts can be reached and opened from the keyboard.
  const openBtn = document.createElement("button");
  openBtn.type = "button";
  openBtn.className = "convo-open";

  const avatar = document.createElement("span");
  avatar.className = "avatar";
  avatar.setAttribute("aria-hidden", "true");

  const main = document.createElement("span");
  main.className = "convo-main";

  const top = document.createElement("span");
  top.className = "convo-top";

  const nameWrap = document.createElement("span");
  const name = document.createElement("span");
  name.className = "convo-name";
  name.textContent = userId; // textContent, never innerHTML
  const presenceDot = document.createElement("span");
  presenceDot.className = "presence-dot";
  presenceDot.setAttribute("aria-hidden", "true");
  nameWrap.append(name, presenceDot);

  const time = document.createElement("span");
  time.className = "convo-time";

  const removeBtn = document.createElement("button");
  removeBtn.type = "button";
  removeBtn.className = "convo-remove-btn";
  removeBtn.setAttribute("aria-label", `Remove ${userId}`);
  removeBtn.textContent = "×";
  removeBtn.dataset.removeUserId = userId;

  const preview = document.createElement("span");
  preview.className = "convo-preview";

  top.append(nameWrap, time);
  main.append(top, preview);
  const unread = document.createElement("span");
  unread.className = "convo-unread";
  unread.setAttribute("role", "img"); // so the aria-label is read out
  unread.hidden = true;
  openBtn.append(avatar, main, unread);
  li.append(openBtn, removeBtn);
  contactListEl.appendChild(li);
  refreshContactsEmpty();
  return true;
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
