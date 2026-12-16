import test from "node:test";
import assert from "node:assert/strict";

import { extractErrorMessage, normalizePhone } from "./phone.js";

test("normalizePhone strips spaces, dashes, and parentheses", () => {
  assert.equal(normalizePhone("+1 555 555 5555"), "+15555555555");
  assert.equal(normalizePhone("+1-555-555-5555"), "+15555555555");
  assert.equal(normalizePhone("+1 (555) 555 5555"), "+15555555555");
  assert.equal(normalizePhone("(555) 123-4567"), "5551234567");
  assert.equal(normalizePhone("  +1111111111  "), "+1111111111");
  assert.equal(normalizePhone("+919876543210"), "+919876543210");
  // Already-normalized input is unchanged (idempotent).
  assert.equal(normalizePhone("+15555555555"), "+15555555555");
  assert.equal(normalizePhone("5551234567"), "5551234567");
});

test("normalizePhone passes non-strings through untouched", () => {
  assert.equal(normalizePhone(undefined), undefined);
  assert.equal(normalizePhone(null), null);
});

test("extractErrorMessage passes string details through", () => {
  assert.equal(
    extractErrorMessage({ detail: "Invalid or expired OTP" }, "fallback"),
    "Invalid or expired OTP"
  );
});

test("extractErrorMessage joins FastAPI 422 detail arrays instead of [object Object]", () => {
  const err = {
    detail: [
      { type: "string_pattern_mismatch", loc: ["body", "phone_number"], msg: "String should match pattern '^\\+?\\d+$'" },
      { type: "value_error", loc: ["body", "phone_number"], msg: "Value error, phone_number must be 4-20 digits" },
    ],
  };
  const msg = extractErrorMessage(err, "fallback");
  assert.equal(
    msg,
    "String should match pattern '^\\+?\\d+$'; Value error, phone_number must be 4-20 digits"
  );
  assert.ok(!msg.includes("[object Object]"));
});

test("extractErrorMessage falls back when detail is missing, empty, or non-string", () => {
  assert.equal(extractErrorMessage({}, "fallback"), "fallback");
  assert.equal(extractErrorMessage({ detail: [] }, "fallback"), "fallback");
  assert.equal(extractErrorMessage({ detail: 42 }, "fallback"), "fallback");
  assert.equal(extractErrorMessage({ detail: "" }, "fallback"), "fallback");
});

test("extractErrorMessage tolerates malformed detail array entries", () => {
  const err = { detail: [{ nope: true }, null, { msg: "real message" }] };
  assert.equal(extractErrorMessage(err, "fallback"), "real message");
  const err2 = { detail: [{ nope: true }, null] };
  assert.equal(extractErrorMessage(err2, "fallback"), "fallback");
});
