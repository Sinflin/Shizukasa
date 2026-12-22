import { ChatSocket } from "./websocket.js";
import {
  requestOtp,
  verifyOtp,
  refreshAccessToken,
  getAccessToken,
  getStoredPhoneNumber,
  isLoggedIn,
  clearSession,
  logout,
} from "./auth.js";
import {
  fetchContacts,
  addContact,
  fetchContactRequests,
  acceptContactRequest,
  declineContactRequest,
  removeContact,
} from "./contacts.js";
import {
  generateIdentity,
  exportPublic,
  importPeerPublic,
  deriveSession,
  encryptMessage,
  decryptMessage,
  classifyDecryptError,
  fingerprint,
  safetyNumber,
} from "./crypto.js";
import {
  getIdentity,
  saveIdentity,
  getPeer,
  savePeer,
  getSession,
  saveSession,
  acceptPeerKeyReset,
  clearAllKeyStores,
} from "./keystore.js";
import { uploadPublicKey, fetchPeerKey, getMySettings, updateMySettings } from "./users.js";
import { normalizePhone } from "./phone.js";
import {
  renderMessage,
  updateMessageStatus,
  clearThread,
  setConnectionStatus,
  setPeerPresenceHeader,
  setContactOnline,
  clearAllPresenceDots,
  setActiveContactName,
  setE2eeHeader,
  showKeyChangeBanner,
  hideKeyChangeBanner,
  showStorageNotice,
  hideStorageNotice,
  setPresenceToggleLabel,
  openVerifyDialog,
  closeVerifyDialog,
  getActiveUserId,
  setActiveConversation,
  updateSidebarPreview,
  filterConversations,
  setSidebarVisibleMobile,
  currentTime,
  addConversationItem,
  removeConversationItem,
  clearConversationList,
  renderContactRequests,
  clearContactRequests,
  showToast,
} from "./ui.js";

const MAX_PLAINTEXT_BYTES = 4096;
const MAX_CIPHERTEXT_CHARS = 7500;
const TYPING_THROTTLE_MS = 3000;
const TYPING_CLEAR_MS = 5000;
const STORAGE_NOTICE_KEY = "shizukasa_key_notice_seen";

const messageStore = {}; // per-peer history, in memory only
const peerKeyCache = new Map();
const blockedPeers = new Map();
const retryToastPeers = new Set(); // peers already shown the "will retry" toast this outage
const presenceStore = {};
const typingTimers = {};
const peerLocks = new Map();

let identityCache = null;
let currentVisibility = "contacts";
let chat = null;
let pendingPhoneNumber = "";
let recoveringAuth = false;
let verifyTargetPhone = null;
let lastTypingState = { to: null, at: 0, active: false };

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
const presenceToggleBtn = document.getElementById("presence-toggle-btn");
const resetKeysBtn = document.getElementById("reset-keys-btn");
const verifyKeyBtn = document.getElementById("verify-key-btn");
const acceptNewKeyBtn = document.getElementById("accept-new-key-btn");
const cancelNewKeyBtn = document.getElementById("cancel-new-key-btn");
const markVerifiedBtn = document.getElementById("mark-verified-btn");
const closeVerifyBtn = document.getElementById("close-verify-btn");
const dismissStorageNoticeBtn = document.getElementById("dismiss-storage-notice");

function isSessionError(err) {
  return err.message.startsWith("Session expired") || err.message === "Not authenticated";
}

function withPeerLock(peer, fn) {
  const prev = peerLocks.get(peer) || Promise.resolve();
  const next = prev.then(fn, fn);
  const cleanup = next.catch(() => {});
  peerLocks.set(peer, cleanup);
  return next;
}

// ---------- Identity & E2EE sessions ----------
async function ensureIdentity() {
  const myPhone = getStoredPhoneNumber();
  if (!myPhone) throw new Error("Not authenticated");
  if (identityCache) return identityCache;

  let stored = await getIdentity(myPhone);
  if (!stored) {
    const kp = await generateIdentity();
    const pubB64 = await exportPublic(kp.publicKey);
    const uploaded = await uploadPublicKey(pubB64);
    stored = {
      publicKey: kp.publicKey,
      privateKey: kp.privateKey,
      publicB64: pubB64,
      keyVersion: uploaded.key_version,
    };
    await saveIdentity(myPhone, stored);
    if (!localStorage.getItem(STORAGE_NOTICE_KEY)) {
      showStorageNotice();
    }
  }
  identityCache = stored;
  return stored;
}

async function ensurePeerSession(peerPhone, { forceRefreshKey = false } = {}) {
  const myPhone = getStoredPhoneNumber();
  const identity = await ensureIdentity();

  let keyInfo = !forceRefreshKey ? peerKeyCache.get(peerPhone) : null;
  if (!keyInfo) {
    keyInfo = await fetchPeerKey(peerPhone);
    peerKeyCache.set(peerPhone, keyInfo);
  }

  const fp = await fingerprint(keyInfo.public_key);
  let storedPeer = await getPeer(myPhone, peerPhone);

  if (!storedPeer) {
    storedPeer = {
      phone: peerPhone,
      fingerprint: fp,
      publicB64: keyInfo.public_key,
      keyVersion: keyInfo.key_version,
      verified: false,
    };
    await savePeer(myPhone, storedPeer);
    blockedPeers.delete(peerPhone);
  } else if (storedPeer.fingerprint !== fp) {
    blockedPeers.set(peerPhone, {
      newPublicB64: keyInfo.public_key,
      newKeyVersion: keyInfo.key_version,
      newFingerprint: fp,
    });
    if (getActiveUserId() === peerPhone) {
      showKeyChangeBanner(peerPhone);
    }
    return null;
  } else {
    blockedPeers.delete(peerPhone);
  }

  let session = await getSession(myPhone, peerPhone);
  if (!session) {
    const peerPubKey = await importPeerPublic(keyInfo.public_key);
    session = await deriveSession(identity.privateKey, peerPubKey, myPhone, peerPhone);
    await saveSession(myPhone, { peer: peerPhone, ...session });
  }
  return { session, peer: storedPeer };
}

// ---------- Login flow ----------
function clearInMemoryState() {
  Object.keys(messageStore).forEach((k) => delete messageStore[k]);
  Object.keys(presenceStore).forEach((k) => delete presenceStore[k]);
  Object.values(typingTimers).forEach((t) => clearTimeout(t));
  Object.keys(typingTimers).forEach((k) => delete typingTimers[k]);
  peerKeyCache.clear();
  blockedPeers.clear();
  retryToastPeers.clear();
  peerLocks.clear();
  identityCache = null;
  lastTypingState = { to: null, at: 0, active: false };
}

function showLogin() {
  if (chat) chat.disconnect();
  chat = null;
  clearInMemoryState();
  clearConversationList();
  clearContactRequests();
  clearThread();
  setE2eeHeader(false, false);
  hideKeyChangeBanner();
  hideStorageNotice();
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
  // Normalize early so request AND verify use the same canonical identity.
  pendingPhoneNumber = normalizePhone(phoneInput.value.trim());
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

// ---------- Socket + contacts + settings ----------
function connectSocket() {
  const prevPending = chat ? chat.pendingResend : null;
  if (chat) chat.disconnect();
  chat = new ChatSocket(getAccessToken, {
    onMessage: handleIncoming,
    onSent: handleSent,
    onDelivered: handleDelivered,
    onPresence: handlePresence,
    onTyping: handleTyping,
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
    const [contacts, requests] = await Promise.all([fetchContacts(), fetchContactRequests()]);
    contacts.forEach((c) => addConversationItem(c.contact_phone_number));
    renderContactRequests(requests, handleAcceptRequest, handleDeclineRequest);
  } catch (err) {
    console.error("[main] failed to load contacts:", err);
    if (isSessionError(err)) {
      clearSession();
      showLogin();
    }
  }
}

async function handleAcceptRequest(phone) {
  try {
    const contact = await acceptContactRequest(phone);
    addConversationItem(contact.contact_phone_number);
    const requests = await fetchContactRequests();
    renderContactRequests(requests, handleAcceptRequest, handleDeclineRequest);
    if (chat) chat.requestPresence();
    showToast(`Added ${contact.contact_phone_number}`);
  } catch (err) {
    showToast(err.message);
  }
}

async function handleDeclineRequest(phone) {
  try {
    await declineContactRequest(phone);
    const requests = await fetchContactRequests();
    renderContactRequests(requests, handleAcceptRequest, handleDeclineRequest);
    showToast("Contact request declined");
  } catch (err) {
    showToast(err.message);
  }
}

async function loadSettings() {
  try {
    const data = await getMySettings();
    currentVisibility = data.presence_visibility;
    setPresenceToggleLabel(currentVisibility);
  } catch (err) {
    console.error("[main] failed to load settings:", err);
  }
}

async function startChat() {
  setActiveContactName("Select a conversation");
  setE2eeHeader(false, false);
  hideKeyChangeBanner();
  try {
    await ensureIdentity();
  } catch (err) {
    showToast(err.message || "Key setup failed");
  }
  connectSocket();
  loadContacts();
  loadSettings();
}

// ---------- Presence & Typing ----------
function refreshActivePresenceHeader(userId) {
  if (getActiveUserId() !== userId) return;
  const state = presenceStore[userId] || { online: false, lastSeen: null, typing: false };
  setPeerPresenceHeader(state);
}

function handlePresence(data) {
  if (!data.user) return;
  const prev = presenceStore[data.user] || { online: false, lastSeen: null, typing: false };
  presenceStore[data.user] = {
    online: !!data.online,
    lastSeen: data.last_seen || (data.online ? null : prev.lastSeen),
    typing: data.online ? prev.typing : false,
  };
  setContactOnline(data.user, !!data.online);
  refreshActivePresenceHeader(data.user);
}

function handleTyping(data) {
  const from = data.from;
  if (!from) return;
  if (typingTimers[from]) {
    clearTimeout(typingTimers[from]);
    delete typingTimers[from];
  }
  const prev = presenceStore[from] || { online: true, lastSeen: null, typing: false };
  if (data.state === "start") {
    presenceStore[from] = { ...prev, typing: true };
    typingTimers[from] = setTimeout(() => {
      if (presenceStore[from]) presenceStore[from].typing = false;
      delete typingTimers[from];
      refreshActivePresenceHeader(from);
    }, TYPING_CLEAR_MS);
  } else {
    presenceStore[from] = { ...prev, typing: false };
  }
  refreshActivePresenceHeader(from);
}

function sendTypingStopIfActive() {
  if (chat && lastTypingState.active && lastTypingState.to) {
    chat.sendTyping(lastTypingState.to, "stop");
  }
  lastTypingState = { to: null, at: 0, active: false };
}

input.addEventListener("input", () => {
  const to = getActiveUserId();
  if (!to || !chat) return;
  const now = Date.now();
  if (lastTypingState.to !== to || !lastTypingState.active || now - lastTypingState.at >= TYPING_THROTTLE_MS) {
    chat.sendTyping(to, "start");
    lastTypingState = { to, at: now, active: true };
  }
});

input.addEventListener("blur", () => {
  sendTypingStopIfActive();
});

if (presenceToggleBtn) {
  presenceToggleBtn.addEventListener("click", async () => {
    const nextVis = currentVisibility === "contacts" ? "nobody" : "contacts";
    try {
      const updated = await updateMySettings(nextVis);
      currentVisibility = updated.presence_visibility;
      setPresenceToggleLabel(currentVisibility);
      if (currentVisibility === "nobody") {
        Object.keys(presenceStore).forEach((k) => delete presenceStore[k]);
        clearAllPresenceDots();
        const active = getActiveUserId();
        if (active) setPeerPresenceHeader({ online: false, lastSeen: null, typing: false });
      } else if (chat) {
        chat.requestPresence();
      }
    } catch (err) {
      showToast(err.message);
    }
  });
}

// ---------- Key management UI actions ----------
if (acceptNewKeyBtn) {
  acceptNewKeyBtn.addEventListener("click", async () => {
    const peerPhone = getActiveUserId();
    const pending = peerPhone ? blockedPeers.get(peerPhone) : null;
    if (!peerPhone || !pending) return;
    const myPhone = getStoredPhoneNumber();
    await withPeerLock(peerPhone, async () => {
      await acceptPeerKeyReset(myPhone, {
        phone: peerPhone,
        fingerprint: pending.newFingerprint,
        publicB64: pending.newPublicB64,
        keyVersion: pending.newKeyVersion,
        verified: false,
      });
      blockedPeers.delete(peerPhone);
      hideKeyChangeBanner();
      setE2eeHeader(true, false);
      showToast(`Accepted new security key for ${peerPhone}`);
    });
  });
}

if (cancelNewKeyBtn) {
  cancelNewKeyBtn.addEventListener("click", () => {
    hideKeyChangeBanner();
  });
}

if (verifyKeyBtn) {
  verifyKeyBtn.addEventListener("click", async () => {
    const peerPhone = getActiveUserId();
    if (!peerPhone) return;
    try {
      const myPhone = getStoredPhoneNumber();
      const identity = await ensureIdentity();
      const ctx = await withPeerLock(peerPhone, () => ensurePeerSession(peerPhone, { forceRefreshKey: true }));
      if (!ctx) {
        showToast("Accept or resolve the key change first");
        return;
      }
      const digits = await safetyNumber(myPhone, identity.publicB64, peerPhone, ctx.peer.publicB64);
      verifyTargetPhone = peerPhone;
      openVerifyDialog(peerPhone, digits, ctx.peer.verified);
    } catch (err) {
      showToast(err.message);
    }
  });
}

if (markVerifiedBtn) {
  markVerifiedBtn.addEventListener("click", async () => {
    if (!verifyTargetPhone) return;
    const myPhone = getStoredPhoneNumber();
    const target = verifyTargetPhone;
    await withPeerLock(target, async () => {
      const peer = await getPeer(myPhone, target);
      if (peer) {
        await savePeer(myPhone, { ...peer, verified: true });
      }
      if (getActiveUserId() === target) setE2eeHeader(true, true);
      closeVerifyDialog();
      showToast(`Marked ${target} as verified`);
    });
  });
}

if (closeVerifyBtn) {
  closeVerifyBtn.addEventListener("click", () => closeVerifyDialog());
}

if (resetKeysBtn) {
  resetKeysBtn.addEventListener("click", async () => {
    const myPhone = getStoredPhoneNumber();
    if (!myPhone) return;
    try {
      identityCache = null;
      peerKeyCache.clear();
      blockedPeers.clear();
      await clearAllKeyStores(myPhone);
      await ensureIdentity();
      const active = getActiveUserId();
      if (active) {
        await withPeerLock(active, () => ensurePeerSession(active, { forceRefreshKey: true }));
      }
      showToast("Device encryption keys reset");
    } catch (err) {
      showToast(err.message || "Failed to reset keys");
    }
  });
}

if (dismissStorageNoticeBtn) {
  dismissStorageNoticeBtn.addEventListener("click", () => {
    localStorage.setItem(STORAGE_NOTICE_KEY, "1");
    hideStorageNotice();
  });
}

// ---------- Add contact ----------
addContactForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  addContactError.textContent = "";
  const phone = normalizePhone(addContactInput.value.trim());
  if (!phone) return;

  try {
    const res = await addContact(phone);
    addContactInput.value = "";
    showToast(res.message || "If this number is registered, a contact request has been sent.");
    loadContacts();
  } catch (err) {
    addContactError.textContent = err.message;
    if (isSessionError(err)) {
      clearSession();
      showLogin();
    }
  }
});

// ---------- Chat UI (listeners bound once, at load) ----------
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = input.value.trim();
  if (!text || !chat) return;

  const to = getActiveUserId();
  if (!to) {
    console.warn("[main] no active conversation selected — nothing to send to");
    return;
  }

  if (new TextEncoder().encode(text).length > MAX_PLAINTEXT_BYTES) {
    showToast("Message is too long (max 4096 bytes)");
    return;
  }

  sendTypingStopIfActive();

  try {
    await withPeerLock(to, async () => {
      if (blockedPeers.has(to)) {
        showKeyChangeBanner(to);
        showToast("Sending blocked — review key change warning");
        return;
      }

      const myPhone = getStoredPhoneNumber();
      const ctx = await ensurePeerSession(to, { forceRefreshKey: false });
      if (!ctx) {
        showToast("Sending blocked — peer security key changed");
        return;
      }

      const { ciphertext, nextSession } = await encryptMessage(ctx.session, text, myPhone, to);
      if (ciphertext.length > MAX_CIPHERTEXT_CHARS) {
        showToast("Encrypted payload exceeds server limit");
        return;
      }

      // Persist advanced send chain before putting frame on the wire so counter is never reused.
      await saveSession(myPhone, { peer: to, ...nextSession });

      const timeStr = currentTime();
      const msgId = chat.send(to, ciphertext);

      if (!messageStore[to]) messageStore[to] = [];
      const msgObj = { msg_id: msgId, text, direction: "outgoing", time: timeStr, status: "pending" };
      messageStore[to].push(msgObj);

      if (getActiveUserId() === to) renderMessage(msgObj);
      updateSidebarPreview(to, text, timeStr);
      input.value = "";
      input.focus();
    });
  } catch (err) {
    showToast(err.message || "Failed to encrypt message");
  }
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

// A redelivery-triggering failure (storage/network/TOFU block) should not nag
// the user once per message; one toast per peer per outage is enough. Cleared
// again when a later message from that peer decrypts fine.
function notifyRetryOncePerPeer(peerPhone) {
  if (retryToastPeers.has(peerPhone)) return;
  retryToastPeers.add(peerPhone);
  showToast(`Couldn't process a message from ${peerPhone} — it will retry`);
}

async function handleIncoming(data) {
  const senderId = data.from;
  const payload = data.ciphertext;
  const timeStr = formatTimestamp(data.ts);
  if (!senderId || !payload) return "permanent_fail";

  addConversationItem(senderId);

  // The returned outcome controls whether the socket acks the server's queued
  // row ("ok"/"permanent_fail") or leaves it for redelivery ("retry").
  return withPeerLock(senderId, async () => {
    let displayText;
    let outcome;
    try {
      const myPhone = getStoredPhoneNumber();
      const ctx = await ensurePeerSession(senderId, { forceRefreshKey: true });
      if (!ctx) {
        // Peer key changed (TOFU block): the message is redelivered after the
        // user accepts the new key, so render nothing and do not ack.
        notifyRetryOncePerPeer(senderId);
        return "retry";
      }
      const { plaintext, nextSession } = await decryptMessage(ctx.session, payload, senderId, myPhone);
      // Persist the advanced receive chain BEFORE reporting success so the
      // ack is only sent once the state survives a tab close.
      await saveSession(myPhone, { peer: senderId, ...nextSession });
      displayText = plaintext;
      outcome = "ok";
    } catch (err) {
      if (classifyDecryptError(err) === "permanent_fail") {
        displayText = "Could not decrypt this message";
        outcome = "permanent_fail";
      } else {
        // Transient failure (IndexedDB, network, ...) — keep the row queued.
        notifyRetryOncePerPeer(senderId);
        return "retry";
      }
    }

    if (outcome === "ok") retryToastPeers.delete(senderId);

    // Belt and braces on top of the socket's seenIds/inFlight dedup: render
    // each msg_id exactly once, but still report the decrypt outcome above.
    if (!messageStore[senderId]) messageStore[senderId] = [];
    if (!messageStore[senderId].some((m) => m.msg_id === data.msg_id)) {
      const msgObj = { msg_id: data.msg_id, text: displayText, direction: "incoming", time: timeStr };
      messageStore[senderId].push(msgObj);

      if (getActiveUserId() === senderId) renderMessage(msgObj);
      updateSidebarPreview(senderId, displayText, timeStr);
    }
    return outcome;
  });
}

conversationList.addEventListener("click", async (e) => {
  const removeBtn = e.target.closest(".convo-remove-btn");
  if (removeBtn) {
    e.stopPropagation();
    const targetPhone = removeBtn.dataset.removeUserId;
    if (!targetPhone) return;
    try {
      await removeContact(targetPhone);
      removeConversationItem(targetPhone);
      delete messageStore[targetPhone];
      delete presenceStore[targetPhone];
      peerKeyCache.delete(targetPhone);
      blockedPeers.delete(targetPhone);
      if (getActiveUserId() === targetPhone) {
        clearThread();
        setActiveContactName("Select a conversation");
        setE2eeHeader(false, false);
        hideKeyChangeBanner();
      }
      showToast(`Removed ${targetPhone}`);
    } catch (err) {
      showToast(err.message);
    }
    return;
  }

  const item = e.target.closest(".conversation-item");
  if (!item) return;

  sendTypingStopIfActive();

  const userId = item.dataset.userId;
  const name = item.querySelector(".convo-name")?.textContent || userId;

  setActiveConversation(userId);
  setActiveContactName(name);
  loadConversationThread(userId);
  setSidebarVisibleMobile(false);
  refreshActivePresenceHeader(userId);
  hideKeyChangeBanner();
  setE2eeHeader(true, false);

  try {
    const ctx = await withPeerLock(userId, () => ensurePeerSession(userId, { forceRefreshKey: true }));
    if (getActiveUserId() === userId && ctx) {
      setE2eeHeader(true, ctx.peer.verified);
    }
  } catch (err) {
    if (getActiveUserId() === userId) {
      showToast(err.message);
    }
  }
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
