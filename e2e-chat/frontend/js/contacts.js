// Talks to the /contacts REST endpoints.
// Uses authedFetch from auth.js so requests include the Authorization header
// and automatically retry once on 401 after refreshing the token.

import { apiBase, authedFetch } from "./auth.js";
import { normalizePhone, extractErrorMessage } from "./phone.js";

export async function fetchContacts() {
  const res = await authedFetch(`${apiBase()}/contacts/`);
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(extractErrorMessage(err, "Failed to load contacts"));
  }
  return res.json();
}

export async function addContact(phoneNumber) {
  const phone = normalizePhone(phoneNumber);
  const res = await authedFetch(`${apiBase()}/contacts/add`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ contact_phone_number: phone }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(extractErrorMessage(err, "Failed to send contact request"));
  }
  return res.json();
}

export async function fetchContactRequests() {
  const res = await authedFetch(`${apiBase()}/contacts/requests`);
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(extractErrorMessage(err, "Failed to load contact requests"));
  }
  return res.json();
}

export async function acceptContactRequest(phoneNumber) {
  const phone = normalizePhone(phoneNumber);
  const res = await authedFetch(`${apiBase()}/contacts/requests/${encodeURIComponent(phone)}/accept`, {
    method: "POST",
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(extractErrorMessage(err, "Failed to accept request"));
  }
  return res.json();
}

export async function declineContactRequest(phoneNumber) {
  const phone = normalizePhone(phoneNumber);
  const res = await authedFetch(`${apiBase()}/contacts/requests/${encodeURIComponent(phone)}/decline`, {
    method: "POST",
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(extractErrorMessage(err, "Failed to decline request"));
  }
  return res.json();
}

export async function removeContact(phoneNumber) {
  const phone = normalizePhone(phoneNumber);
  const res = await authedFetch(`${apiBase()}/contacts/${encodeURIComponent(phone)}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(extractErrorMessage(err, "Failed to remove contact"));
  }
  return res.json();
}
