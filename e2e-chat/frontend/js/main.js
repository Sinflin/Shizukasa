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
  isReplayError,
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
import { createAuthRecovery, createPeerLocks, prepareStoredSession } from "./session.js";
import { uploadPublicKey, fetchPeerKey, getMySettings, updateMySettings } from "./users.js";
import { normalizePhone } from "./phone.js";
import {
  renderMessage,
  updateMessageStatus,
  clearThread,
  confirmAction,
  closeConfirmDialog,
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
  getConversationIds,
  setActiveConversation,
  updateSidebarPreview,
  filterConversations,
  isThreadVisible,
  setUnreadCount,
  setTitleUnread,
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
// The socket is replaced whenever the access token expires; don't flash "offline" for that.
const OFFLINE_GRACE_MS = 1500;
const STORAGE_NOTICE_KEY = "shizukasa_history_notice_seen";
const RESEND_WAIT_SEC = 30;

const messageStore = {}; // per-peer history, in memory only
const drafts = new Map(); // unsent text per peer, in memory only
const unreadCounts = new Map();
const peerKeyCache = new Map();
const blockedPeers = new Map();
const retryToastPeers = new Set(); // peers already shown the "will retry" toast this outage
const presenceStore = {};
const typingTimers = {};
const { withPeerLock, runExclusive } = createPeerLocks();
const authRecovery = createAuthRecovery({
  refresh: refreshAccessToken,
  connect: () => {
    if (!isLoggedIn()) return;
    connectSocket();
    if (!contactsLoaded) loadContacts(); // the first load failed during the same outage
  },
  onSessionInvalid: () => {
    clearSession();
    showLogin();
  },
});

let identityEntry = null; // { phone, promise } — shared by concurrent callers
let currentVisibility = "contacts";
let chat = null;
let pendingPhoneNumber = "";
let contactsLoaded = false;
let contactsLoadId = 0; // only the newest contact list response is applied
let connectionStatus = "connecting"; // as shown in the UI
let latestConnectionStatus = "connecting";
let connectionTimer = null;
let resendTimer = null;
let verifyTarget = null; // { phone, fingerprint } of the key shown in the dialog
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
const otpSentTo = document.getElementById("otp-sent-to");
const otpResendBtn = document.getElementById("otp-resend-btn");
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
  return err.sessionInvalid === true;
}

// Ignores repeat submits while one is in flight, so a double click can't burn
// the OTP request quota or submit the same code twice.
function onSubmitOnce(formEl, handler) {
  const button = formEl.querySelector('button[type="submit"]');
  let busy = false;
  formEl.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (busy) return;
    busy = true;
    if (button) button.disabled = true;
    try {
      await handler();
    } finally {
      busy = false;
      if (button) button.disabled = false;
    }
  });
}

// ---------- Identity & E2EE sessions ----------
// Concurrent callers share one load: generating twice would publish one key while
// saving the private half of another. Keyed by phone so a load that outlives a
// logout is never handed to the next account.
function ensureIdentity() {
  const myPhone = getStoredPhoneNumber();
  if (!myPhone) return Promise.reject(new Error("Not authenticated"));
  if (identityEntry?.phone === myPhone) return identityEntry.promise;

  const entry = { phone: myPhone, promise: loadIdentity(myPhone) };
  identityEntry = entry;
  entry.promise.catch(() => {
    if (identityEntry === entry) identityEntry = null;
  });
  return entry.promise;
}

async function loadIdentity(myPhone) {
  let stored = await getIdentity(myPhone);
  if (!stored) {
    const kp = await generateIdentity();
    const pubB64 = await exportPublic(kp.publicKey);
    // The upload goes to whichever account is signed in right now.
    if (getStoredPhoneNumber() !== myPhone) throw new Error("Not authenticated");
    const uploaded = await uploadPublicKey(pubB64);
    stored = {
      publicKey: kp.publicKey,
      privateKey: kp.privateKey,
      publicB64: pubB64,
      keyVersion: uploaded.key_version,
    };
    await saveIdentity(myPhone, stored);
  }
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
      setE2eeHeader(true, false); // whatever was verified, it was not this key
      showKeyChangeBanner(peerPhone);
    }
    return null;
  } else {
    blockedPeers.delete(peerPhone);
  }

  const prepared = await prepareStoredSession(await getSession(myPhone, peerPhone));
  let session = prepared?.session;
  if (!session) {
    const peerPubKey = await importPeerPublic(keyInfo.public_key);
    session = await deriveSession(identity.privateKey, peerPubKey, myPhone, peerPhone);
  }
  if (!prepared || prepared.upgraded) {
    await saveSession(myPhone, { ...session, peer: peerPhone });
  }
  return { session, peer: storedPeer };
}

// Fetches the open contact's current key and shows the result in the header.
async function refreshActivePeerKey(peerPhone) {
  const ctx = await withPeerLock(peerPhone, () => ensurePeerSession(peerPhone, { forceRefreshKey: true }));
  if (ctx && getActiveUserId() === peerPhone) {
    hideKeyChangeBanner();
    setE2eeHeader(true, ctx.peer.verified);
  }
}

function handleKeyChanged(peerPhone) {
  peerKeyCache.delete(peerPhone);
  if (getActiveUserId() !== peerPhone) return; // checked when the chat is opened or used
  refreshActivePeerKey(peerPhone).catch((err) => console.warn("[main] key check failed:", err));
}

// ---------- Login flow ----------
function clearInMemoryState() {
  Object.keys(messageStore).forEach((k) => delete messageStore[k]);
  Object.keys(presenceStore).forEach((k) => delete presenceStore[k]);
  Object.values(typingTimers).forEach((t) => clearTimeout(t));
  Object.keys(typingTimers).forEach((k) => delete typingTimers[k]);
  drafts.clear();
  unreadCounts.clear();
  setTitleUnread(0);
  peerKeyCache.clear();
  blockedPeers.clear();
  retryToastPeers.clear();
  identityEntry = null;
  contactsLoaded = false;
  contactsLoadId += 1; // drop a list still loading for the old account
  verifyTarget = null;
  lastTypingState = { to: null, at: 0, active: false };
}

function showLogin() {
  authRecovery.cancel();
  if (chat) chat.disconnect();
  chat = null;
  clearInMemoryState();
  clearTimeout(connectionTimer);
  connectionTimer = null;
  connectionStatus = latestConnectionStatus = "connecting";
  clearConversationList();
  clearContactRequests();
  closeConversation();
  closeVerifyDialog();
  closeConfirmDialog();
  hideStorageNotice();
  loginOverlay.classList.remove("hidden");
  otpForm.classList.add("hidden");
  phoneForm.classList.remove("hidden");
  otpInput.value = "";
  otpError.textContent = "";
  otpDevHint.textContent = "";
}

// Codes cost money and are rate limited, so make people wait before asking again.
function startResendWait() {
  let left = RESEND_WAIT_SEC;
  clearInterval(resendTimer);
  const update = () => {
    otpResendBtn.disabled = left > 0;
    otpResendBtn.textContent = left > 0 ? `Resend code in ${left}s` : "Resend code";
    if (left <= 0) clearInterval(resendTimer);
    left -= 1;
  };
  update();
  resendTimer = setInterval(update, 1000);
}

function showCodeSent(otpDevOnly) {
  otpSentTo.textContent = `Sent to ${pendingPhoneNumber}`;
  otpDevHint.textContent = otpDevOnly ? `DEV ONLY — your code: ${otpDevOnly}` : "";
  startResendWait();
  otpInput.focus();
}

otpResendBtn.addEventListener("click", async () => {
  const phone = pendingPhoneNumber;
  otpError.textContent = "";
  otpResendBtn.disabled = true;
  try {
    const { otp_dev_only } = await requestOtp(phone);
    if (pendingPhoneNumber !== phone) return; // went back to change the number
    otpInput.value = "";
    showCodeSent(otp_dev_only);
  } catch (err) {
    if (pendingPhoneNumber !== phone) return;
    otpError.textContent = err.message;
    otpResendBtn.disabled = false;
  }
});

onSubmitOnce(phoneForm, async () => {
  phoneError.textContent = "";
  try {
    // Normalize early so request AND verify use the same canonical identity.
    pendingPhoneNumber = normalizePhone(phoneInput.value);
    const { otp_dev_only } = await requestOtp(pendingPhoneNumber);
    phoneForm.classList.add("hidden");
    otpForm.classList.remove("hidden");
    showCodeSent(otp_dev_only);
  } catch (err) {
    phoneError.textContent = err.message;
  }
});

onSubmitOnce(otpForm, async () => {
  otpError.textContent = "";

  try {
    await verifyOtp(pendingPhoneNumber, otpInput.value.trim());
    pendingPhoneNumber = ""; // a resend still in flight must not touch this form again
    clearInterval(resendTimer);
    loginOverlay.classList.add("hidden");
    startChat();
  } catch (err) {
    otpError.textContent = err.message;
  }
});

otpBackBtn.addEventListener("click", () => {
  pendingPhoneNumber = "";
  otpForm.classList.add("hidden");
  phoneForm.classList.remove("hidden");
  otpInput.value = "";
  otpError.textContent = "";
  otpDevHint.textContent = "";
});

if (logoutBtn) {
  logoutBtn.addEventListener("click", async () => {
    // logout() clears local tokens synchronously, so the UI needn't wait for the server.
    const revoked = logout();
    showLogin();
    await revoked;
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
    onFailed: handleFailed,
    onPresence: handlePresence,
    onTyping: handleTyping,
    onContactsChanged: loadContacts,
    onKeyChanged: handleKeyChanged,
    onStatusChange: handleConnectionStatus,
    onAuthFailure: handleAuthFailure,
    onError: (msg) => showToast(msg),
  });
  if (prevPending) {
    prevPending.forEach((v, k) => chat.pendingResend.set(k, v));
  }
  chat.connect();
}

// Routine: the server closes the socket whenever the access token expires. The old
// ChatSocket stays in `chat` until reconnect, so messages sent meanwhile land in
// its pendingResend buffer and connectSocket() carries them over.
function handleAuthFailure(authError) {
  console.warn("[main] socket needs re-authentication:", authError);
  authRecovery.recover();
}

function handleConnectionStatus(status) {
  latestConnectionStatus = status;
  if (status === "online") {
    clearTimeout(connectionTimer);
    connectionTimer = null;
    authRecovery.markOnline();
    applyConnectionStatus();
    // Live updates sent while we were away are gone, so catch up.
    peerKeyCache.clear();
    const active = getActiveUserId();
    if (active) handleKeyChanged(active);
    loadContacts();
  } else if (connectionStatus !== "online") {
    applyConnectionStatus();
  } else if (connectionTimer === null) {
    connectionTimer = setTimeout(() => {
      connectionTimer = null;
      applyConnectionStatus();
    }, OFFLINE_GRACE_MS);
  }
}

function applyConnectionStatus() {
  connectionStatus = latestConnectionStatus;
  // Nobody's presence is known while disconnected; a new snapshot follows "online".
  Object.keys(presenceStore).forEach((k) => delete presenceStore[k]);
  clearAllPresenceDots();
  renderHeaderStatus();
}

// Updates the list in place, so an open chat stays open.
async function loadContacts() {
  contactsLoadId += 1;
  const loadId = contactsLoadId;
  try {
    const [contacts, requests] = await Promise.all([fetchContacts(), fetchContactRequests()]);
    if (loadId !== contactsLoadId) return;
    contactsLoaded = true;
    const phones = contacts.map((c) => c.contact_phone_number);
    for (const phone of getConversationIds()) {
      if (phones.includes(phone)) continue;
      if (getActiveUserId() === phone) showToast(`${phone} is no longer in your contacts`);
      dropConversation(phone);
    }
    const added = phones.filter((phone) => addConversationItem(phone));
    added.forEach((phone) => setContactOnline(phone, presenceStore[phone]?.online));
    if (added.length && chat) chat.requestPresence();
    if (searchInput.value) filterConversations(searchInput.value);
    renderContactRequests(requests, handleAcceptRequest, handleDeclineRequest);
  } catch (err) {
    if (loadId !== contactsLoadId) return;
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
    await loadContacts();
    showToast(`Added ${contact.contact_phone_number}`);
  } catch (err) {
    showToast(err.message);
  }
}

async function handleDeclineRequest(phone) {
  try {
    await declineContactRequest(phone);
    await loadContacts();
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
  closeConversation();
  if (!localStorage.getItem(STORAGE_NOTICE_KEY)) showStorageNotice();
  try {
    await ensureIdentity();
  } catch (err) {
    showToast(err.message || "Key setup failed");
  }
  if (!isLoggedIn()) {
    showLogin(); // logged out, or the session expired, while keys were loading
    return;
  }
  connectSocket();
  loadContacts();
  loadSettings();
}

// ---------- Presence & Typing ----------
function renderHeaderStatus() {
  const active = getActiveUserId();
  if (!active || connectionStatus !== "online") {
    setConnectionStatus(connectionStatus);
    return;
  }
  setPeerPresenceHeader(presenceStore[active] || { online: false, lastSeen: null, typing: false });
}

function refreshActivePresenceHeader(userId) {
  if (getActiveUserId() === userId) renderHeaderStatus();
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
        renderHeaderStatus();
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
    try {
      await withPeerLock(peerPhone, async () => {
        // The key may have changed again, or been resolved, while waiting for the lock.
        const current = blockedPeers.get(peerPhone);
        if (!current) return;
        if (current.newFingerprint !== pending.newFingerprint) {
          showToast(`The key for ${peerPhone} changed again — review it before accepting`);
          return;
        }
        await acceptPeerKeyReset(myPhone, {
          phone: peerPhone,
          fingerprint: pending.newFingerprint,
          publicB64: pending.newPublicB64,
          keyVersion: pending.newKeyVersion,
          verified: false,
        });
        peerKeyCache.set(peerPhone, {
          public_key: pending.newPublicB64,
          key_version: pending.newKeyVersion,
        });
        blockedPeers.delete(peerPhone);
        if (getActiveUserId() === peerPhone) {
          hideKeyChangeBanner();
          setE2eeHeader(true, false);
        }
        showToast(`Accepted new security key for ${peerPhone}`);
      });
      // Messages held back by the old key are only sent again on a new connection.
      if (retryToastPeers.has(peerPhone) && !blockedPeers.has(peerPhone)) connectSocket();
    } catch (err) {
      showToast(err.message || "Failed to accept the new key");
    }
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
      const { identity, ctx } = await withPeerLock(peerPhone, async () => ({
        identity: await ensureIdentity(),
        ctx: await ensurePeerSession(peerPhone, { forceRefreshKey: true }),
      }));
      if (!ctx) {
        showToast("Accept or resolve the key change first");
        return;
      }
      const digits = await safetyNumber(myPhone, identity.publicB64, peerPhone, ctx.peer.publicB64);
      verifyTarget = { phone: peerPhone, fingerprint: ctx.peer.fingerprint };
      openVerifyDialog(peerPhone, digits, ctx.peer.verified);
    } catch (err) {
      showToast(err.message);
    }
  });
}

if (markVerifiedBtn) {
  markVerifiedBtn.addEventListener("click", async () => {
    if (!verifyTarget) return;
    const myPhone = getStoredPhoneNumber();
    const { phone: target, fingerprint: shownFingerprint } = verifyTarget;
    try {
      await withPeerLock(target, async () => {
        const peer = await getPeer(myPhone, target);
        closeVerifyDialog();
        // Only the key whose safety number was on screen may be marked verified.
        if (peer?.fingerprint !== shownFingerprint) {
          showToast("This contact's key changed — verify the new safety number");
          return;
        }
        await savePeer(myPhone, { ...peer, verified: true });
        if (getActiveUserId() === target) setE2eeHeader(true, true);
        showToast(`Marked ${target} as verified`);
      });
    } catch (err) {
      showToast(err.message || "Failed to save verification");
    }
  });
}

if (closeVerifyBtn) {
  closeVerifyBtn.addEventListener("click", () => closeVerifyDialog());
}

if (resetKeysBtn) {
  resetKeysBtn.addEventListener("click", async () => {
    const myPhone = getStoredPhoneNumber();
    if (!myPhone) return;
    const confirmed = await confirmAction({
      title: "Reset encryption keys?",
      message:
        "Every contact will have to accept your new key, and messages already on their way to you can't be read. This can't be undone.",
      confirmLabel: "Reset keys",
    });
    if (!confirmed || getStoredPhoneNumber() !== myPhone) return;
    resetKeysBtn.disabled = true;
    try {
      // Exclusive: a message being encrypted or decrypted during the reset would
      // otherwise save its old-identity session back into the new key store.
      await runExclusive(async () => {
        await identityEntry?.promise.catch(() => {});
        if (getStoredPhoneNumber() !== myPhone) throw new Error("Not authenticated");
        identityEntry = null;
        verifyTarget = null;
        peerKeyCache.clear();
        blockedPeers.clear();
        await clearAllKeyStores(myPhone);
        await ensureIdentity();
      });
      const active = getActiveUserId();
      if (active) {
        await withPeerLock(active, () => ensurePeerSession(active, { forceRefreshKey: true }));
      }
      showToast("Device encryption keys reset");
    } catch (err) {
      showToast(err.message || "Failed to reset keys");
    } finally {
      resetKeysBtn.disabled = false;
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
onSubmitOnce(addContactForm, async () => {
  addContactError.textContent = "";
  if (!addContactInput.value.trim()) return;

  try {
    const res = await addContact(normalizePhone(addContactInput.value));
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
    showToast("Choose a contact first");
    return;
  }

  if (new TextEncoder().encode(text).length > MAX_PLAINTEXT_BYTES) {
    showToast("Message is too long (max 4096 bytes)");
    return;
  }

  sendTypingStopIfActive();

  // Cleared before encrypting, not after: by then the box may belong to another chat.
  const myPhone = getStoredPhoneNumber();
  input.value = "";
  let sent = false;

  try {
    await withPeerLock(to, async () => {
      if (blockedPeers.has(to)) {
        if (getActiveUserId() === to) showKeyChangeBanner(to);
        showToast("Sending blocked — review key change warning");
        return;
      }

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

      if (getStoredPhoneNumber() !== myPhone || !chat) return; // logged out meanwhile
      const timeStr = currentTime();
      const msgId = chat.send(to, ciphertext);
      sent = true;

      if (!messageStore[to]) messageStore[to] = [];
      const msgObj = { msg_id: msgId, text, direction: "outgoing", time: timeStr, status: "pending" };
      messageStore[to].push(msgObj);

      if (getActiveUserId() === to) renderMessage(msgObj);
      updateSidebarPreview(to, text, timeStr);
      if (getActiveUserId() === to) input.focus();
    });
  } catch (err) {
    showToast(err.message || "Failed to encrypt message");
  }

  // Give unsent text back to the chat it was written in, unless something newer is there.
  if (!sent && getStoredPhoneNumber() === myPhone) {
    if (getActiveUserId() === to) {
      if (!input.value) input.value = text;
    } else if (!drafts.has(to) && getConversationIds().includes(to)) {
      drafts.set(to, text);
    }
  }
});

function setMessageStatus(msgId, status) {
  for (const msgs of Object.values(messageStore)) {
    const entry = msgs.find((m) => m.msg_id === msgId);
    if (entry) {
      entry.status = status;
      updateMessageStatus(msgId, status);
      return;
    }
  }
}

function handleSent(msgId) {
  setMessageStatus(msgId, "sent");
}

function handleDelivered(msgId) {
  setMessageStatus(msgId, "delivered");
}

// peerPhone is set when the recipient could not decrypt the message, which usually
// means their key changed; it is null when the server rejected the message.
function handleFailed(msgId, peerPhone) {
  setMessageStatus(msgId, "failed");
  if (!peerPhone) return;
  showToast(`${peerPhone} couldn't read your message — please send it again`);
  handleKeyChanged(peerPhone);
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
    const myPhone = getStoredPhoneNumber();
    try {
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
        // A replay was read the first time, so don't report it to the sender as failed.
        outcome = isReplayError(err) ? "ok" : "permanent_fail";
      } else {
        // Transient failure (IndexedDB, network, ...) — keep the row queued.
        notifyRetryOncePerPeer(senderId);
        return "retry";
      }
    }

    // Logged out or switched account meanwhile: don't show this in the new session.
    if (getStoredPhoneNumber() !== myPhone) return "retry";

    if (outcome === "ok") retryToastPeers.delete(senderId);

    // Belt and braces on top of the socket's seenIds/inFlight dedup: render
    // each msg_id exactly once, but still report the decrypt outcome above.
    if (!messageStore[senderId]) messageStore[senderId] = [];
    if (!messageStore[senderId].some((m) => m.msg_id === data.msg_id)) {
      const msgObj = { msg_id: data.msg_id, text: displayText, direction: "incoming", time: timeStr };
      messageStore[senderId].push(msgObj);

      if (getActiveUserId() === senderId) renderMessage(msgObj);
      if (!isThreadVisible(senderId)) setUnread(senderId, (unreadCounts.get(senderId) || 0) + 1);
      updateSidebarPreview(senderId, displayText, timeStr);
    }
    return outcome;
  });
}

function setUnread(peerPhone, count) {
  if (count > 0) unreadCounts.set(peerPhone, count);
  else unreadCounts.delete(peerPhone);
  setUnreadCount(peerPhone, count);
  setTitleUnread([...unreadCounts.values()].reduce((sum, n) => sum + n, 0));
}

document.addEventListener("visibilitychange", () => {
  const active = getActiveUserId();
  if (active && isThreadVisible(active)) setUnread(active, 0);
});

// Forgets everything held in memory about a contact who is no longer listed.
function dropConversation(peerPhone) {
  const wasActive = getActiveUserId() === peerPhone; // read before the item goes away
  removeConversationItem(peerPhone);
  delete messageStore[peerPhone];
  delete presenceStore[peerPhone];
  drafts.delete(peerPhone);
  setUnread(peerPhone, 0);
  peerKeyCache.delete(peerPhone);
  blockedPeers.delete(peerPhone);
  if (wasActive) closeConversation();
}

function closeConversation() {
  setActiveConversation(null);
  clearThread();
  input.value = "";
  setActiveContactName("Select a conversation");
  setE2eeHeader(false, false);
  hideKeyChangeBanner();
  setSidebarVisibleMobile(true);
  renderHeaderStatus();
}

// Each chat keeps its own unsent text, so it can't be sent to someone else.
function switchDraft(fromPhone, toPhone) {
  if (fromPhone === toPhone) return;
  if (fromPhone) {
    if (input.value.trim()) drafts.set(fromPhone, input.value);
    else drafts.delete(fromPhone);
    input.value = "";
  }
  if (drafts.has(toPhone)) input.value = drafts.get(toPhone);
  drafts.delete(toPhone);
}

conversationList.addEventListener("click", async (e) => {
  const removeBtn = e.target.closest(".convo-remove-btn");
  if (removeBtn) {
    e.stopPropagation();
    const targetPhone = removeBtn.dataset.removeUserId;
    if (!targetPhone) return;
    const myPhone = getStoredPhoneNumber();
    const confirmed = await confirmAction({
      title: "Remove contact?",
      message: `${targetPhone} will be removed for both of you, along with this chat and any undelivered messages.`,
      confirmLabel: "Remove",
    });
    if (!confirmed || getStoredPhoneNumber() !== myPhone) return;
    try {
      await removeContact(targetPhone);
      dropConversation(targetPhone);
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

  switchDraft(getActiveUserId(), userId);
  setActiveConversation(userId);
  setActiveContactName(name);
  loadConversationThread(userId);
  setUnread(userId, 0);
  setSidebarVisibleMobile(false);
  refreshActivePresenceHeader(userId);
  hideKeyChangeBanner();
  setE2eeHeader(true, false);

  try {
    await refreshActivePeerKey(userId);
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
