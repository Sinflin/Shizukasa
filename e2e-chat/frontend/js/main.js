import { ChatSocket } from "./websocket.js";
import {
  requestOtp,
  verifyOtp,
  refreshAccessToken,
  getAccessToken,
  isLoggedIn,
  clearSession,
  logout,
} from "./auth.js";
import { fetchContacts, addContact } from "./contacts.js";
import {
  renderMessage,
  updateMessageStatus,
  clearThread,
  setConnectionStatus,
  setActiveContactName,
  getActiveUserId,
  setActiveConversation,
  updateSidebarPreview,
  filterConversations,
  setSidebarVisibleMobile,
  currentTime,
  addConversationItem,
  clearConversationList,
  showToast,
} from "./ui.js";

const messageStore = {}; // per-peer history, in memory only
let chat = null;
let pendingPhoneNumber = "";
let recoveringAuth = false;

// ---------- DOM refs ----------
const loginOverlay = document.getElementById("login-overlay");
const phoneForm = document.getElementById("phone-form");
const phoneInput = document.getElementById("phone-input");
const phoneError = document.getElementById("phone-error");
const otpForm = document.getElementById("otp-form");
const otpInput = document.getElementById("otp-input");
const otpError = document.getElementById("otp-error");
const otpDevHint = document.getElementById("otp-dev-hint");
const otpBackBtn = document.getElementById("otp-back-btn");

const form = document.getElementById("message-form");
const input = document.getElementById("message-input");
const conversationList = document.getElementById("conversation-list");
const searchInput = document.getElementById("search-conversations");
const backBtn = document.getElementById("back-to-sidebar");
const addContactForm = document.getElementById("add-contact-form");
const addContactInput = document.getElementById("add-contact-input");
const addContactError = document.getElementById("add-contact-error");
const logoutBtn = document.getElementById("logout-btn");

function isSessionError(err) {
  return err.message.startsWith("Session expired") || err.message === "Not authenticated";
}

// ---------- Login flow ----------
function showLogin() {
  if (chat) chat.disconnect();
  chat = null;
  Object.keys(messageStore).forEach((k) => delete messageStore[k]);
  clearConversationList();
  clearThread();
  setActiveContactName("Select a conversation");
  loginOverlay.classList.remove("hidden");
  otpForm.classList.add("hidden");
  phoneForm.classList.remove("hidden");
  otpInput.value = "";
  otpError.textContent = "";
  otpDevHint.textContent = "";
}

phoneForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  phoneError.textContent = "";
  pendingPhoneNumber = phoneInput.value.trim();
  if (!pendingPhoneNumber) return;

  try {
    const { otp_dev_only } = await requestOtp(pendingPhoneNumber);
    phoneForm.classList.add("hidden");
    otpForm.classList.remove("hidden");
    otpDevHint.textContent = otp_dev_only ? `DEV ONLY — your code: ${otp_dev_only}` : "";
    otpInput.focus();
  } catch (err) {
    phoneError.textContent = err.message;
  }
});

otpForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  otpError.textContent = "";

  try {
    await verifyOtp(pendingPhoneNumber, otpInput.value.trim());
    loginOverlay.classList.add("hidden");
    startChat();
  } catch (err) {
    otpError.textContent = err.message;
  }
});

otpBackBtn.addEventListener("click", () => {
  otpForm.classList.add("hidden");
  phoneForm.classList.remove("hidden");
  otpInput.value = "";
  otpError.textContent = "";
  otpDevHint.textContent = "";
});

if (logoutBtn) {
  logoutBtn.addEventListener("click", async () => {
    await logout();
    showLogin();
  });
}

// ---------- Socket + contacts ----------
function connectSocket() {
  const prevPending = chat ? chat.pendingResend : null;
  if (chat) chat.disconnect();
  chat = new ChatSocket(getAccessToken, {
    onMessage: handleIncoming,
    onSent: handleSent,
    onDelivered: handleDelivered,
    onStatusChange: setConnectionStatus,
    onAuthFailure: handleAuthFailure,
    onError: (msg) => showToast(msg),
  });
  if (prevPending) {
    prevPending.forEach((v, k) => chat.pendingResend.set(k, v));
  }
  chat.connect();
}

async function handleAuthFailure(authError) {
  console.error("[main] socket auth failed:", authError);
  if (recoveringAuth) return;
  recoveringAuth = true;
  try {
    await refreshAccessToken();
    connectSocket();
  } catch {
    clearSession();
    showLogin();
  } finally {
    recoveringAuth = false;
  }
}

async function loadContacts() {
  clearConversationList();
  try {
    const contacts = await fetchContacts();
    contacts.forEach((c) => addConversationItem(c.contact_phone_number));
  } catch (err) {
    console.error("[main] failed to load contacts:", err);
    if (isSessionError(err)) {
      clearSession();
      showLogin();
    }
  }
}

function startChat() {
  setActiveContactName("Select a conversation");
  connectSocket();
  loadContacts();
}

// ---------- Add contact ----------
addContactForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  addContactError.textContent = "";
  const phone = addContactInput.value.trim();
  if (!phone) return;

  try {
    const contact = await addContact(phone);
    addConversationItem(contact.contact_phone_number);
    addContactInput.value = "";
  } catch (err) {
    addContactError.textContent = err.message;
    if (isSessionError(err)) {
      clearSession();
      showLogin();
    }
  }
});

// ---------- Chat UI (listeners bound once, at load) ----------
form.addEventListener("submit", (e) => {
  e.preventDefault();
  const text = input.value.trim();
  if (!text || !chat) return;

  const to = getActiveUserId();
  if (!to) {
    console.warn("[main] no active conversation selected — nothing to send to");
    return;
  }

  const timeStr = currentTime();
  const msgId = chat.send(to, text);

  if (!messageStore[to]) messageStore[to] = [];
  const msgObj = { msg_id: msgId, text, direction: "outgoing", time: timeStr, status: "pending" };
  messageStore[to].push(msgObj);

  if (getActiveUserId() === to) renderMessage(msgObj);
  updateSidebarPreview(to, text, timeStr);
  input.value = "";
  input.focus();
});

function handleSent(msgId) {
  for (const msgs of Object.values(messageStore)) {
    const entry = msgs.find((m) => m.msg_id === msgId);
    if (entry) {
      entry.status = "sent";
      updateMessageStatus(msgId, "sent");
      return;
    }
  }
}

function handleDelivered(msgId) {
  for (const msgs of Object.values(messageStore)) {
    const entry = msgs.find((m) => m.msg_id === msgId);
    if (entry) {
      entry.status = "delivered";
      updateMessageStatus(msgId, "delivered");
      return;
    }
  }
}

function formatTimestamp(ts) {
  if (!ts) return currentTime();
  const d = new Date(ts);
  return Number.isNaN(d.getTime())
    ? currentTime()
    : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function handleIncoming(data) {
  const senderId = data.from;
  const messageText = data.ciphertext;
  const timeStr = formatTimestamp(data.ts);
  if (!senderId || !messageText) return;

  addConversationItem(senderId);

  if (!messageStore[senderId]) messageStore[senderId] = [];
  const msgObj = { msg_id: data.msg_id, text: messageText, direction: "incoming", time: timeStr };
  messageStore[senderId].push(msgObj);

  if (getActiveUserId() === senderId) renderMessage(msgObj);
  updateSidebarPreview(senderId, messageText, timeStr);
}

conversationList.addEventListener("click", (e) => {
  const item = e.target.closest(".conversation-item");
  if (!item) return;

  const userId = item.dataset.userId;
  const name = item.querySelector(".convo-name")?.textContent || userId;

  setActiveConversation(userId);
  setActiveContactName(name);
  loadConversationThread(userId);
  setSidebarVisibleMobile(false);
});

if (searchInput) {
  searchInput.addEventListener("input", (e) => filterConversations(e.target.value));
}

if (backBtn) {
  backBtn.addEventListener("click", () => setSidebarVisibleMobile(true));
}

function loadConversationThread(userId) {
  clearThread();
  (messageStore[userId] || []).forEach((msg) => renderMessage(msg));
}

// ---------- Boot ----------
setActiveContactName("Select a conversation");
if (isLoggedIn()) {
  loginOverlay.classList.add("hidden");
  startChat();
}
