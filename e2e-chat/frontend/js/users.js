import { apiBase, authedFetch } from "./auth.js";
import { extractErrorMessage } from "./phone.js";

export async function uploadPublicKey(publicKeyB64) {
  const res = await authedFetch(`${apiBase()}/users/me/key`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ public_key: publicKeyB64 }),
  });
  if (res.status === 429) {
    throw new Error("Key update rate limit reached — try again later");
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(extractErrorMessage(err, "Failed to upload public key"));
  }
  return res.json();
}

export async function fetchPeerKey(phoneNumber) {
  const res = await authedFetch(`${apiBase()}/users/${encodeURIComponent(phoneNumber)}/key`);
  if (res.status === 404) {
    throw new Error("Peer has not published an encryption key yet");
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(extractErrorMessage(err, "Failed to fetch peer key"));
  }
  return res.json();
}

export async function getMySettings() {
  const res = await authedFetch(`${apiBase()}/users/me/settings`);
  if (!res.ok) {
    throw new Error("Failed to load user settings");
  }
  return res.json();
}

export async function updateMySettings(presenceVisibility) {
  const res = await authedFetch(`${apiBase()}/users/me/settings`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ presence_visibility: presenceVisibility }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(extractErrorMessage(err, "Failed to update presence setting"));
  }
  return res.json();
}
