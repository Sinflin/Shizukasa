import test from "node:test";
import assert from "node:assert/strict";

import { extractErrorMessage, normalizeOtp, normalizePhone } from "./phone.js";

test("normalizePhone strips separators and is idempotent", () => {
  for (const raw of ["+1 555 555 5555", "+1-555-555-5555", "+1 (555) 555 5555", "+1.555.555.5555", "+15555555555"]) {
    assert.equal(normalizePhone(raw), "+15555555555");
  }
  assert.equal(normalizePhone("  +1111111111  "), "+1111111111");
});

test("normalizePhone accepts numbers from around the world", () => {
  assert.equal(normalizePhone("+91 98765 43210"), "+919876543210");
  assert.equal(normalizePhone("0044 20 7946 0958"), "+442079460958");
  assert.equal(normalizePhone("+290 22158"), "+29022158"); // short (St Helena)
  assert.equal(normalizePhone("+123456789012345"), "+123456789012345"); // E.164 maximum, 15 digits
});

test("normalizePhone handles non-ASCII digits, NBSP, bidi marks and full-width plus", () => {
  assert.equal(normalizePhone("+٩١ ٩٨٧٦٥ ٤٣٢١٠"), "+919876543210"); // Arabic-Indic
  assert.equal(normalizePhone("+९१ ९८७६५ ४३२१०"), "+919876543210"); // Devanagari
  assert.equal(normalizePhone("＋８１ ９０ １２３４ ５６７８"), "+819012345678"); // full-width
  assert.equal(normalizePhone("\u202A+91\u00A098765\u00A043210\u202C"), "+919876543210"); // copied from a contact card
});

test("normalizePhone asks for the country code when it is missing", () => {
  for (const raw of ["9876543210", "(555) 123-4567", "09876543210"]) {
    assert.throws(() => normalizePhone(raw), { message: "Include your country code, e.g. +91 98765 43210" });
  }
});

test("normalizePhone rejects malformed numbers and non-strings", () => {
  for (const raw of ["", "   ", "+", "abc", "++15555555555", "+0123456789", "+123456", "+1234567890123456", "+1555abc5555", undefined, null, 1234]) {
    assert.throws(() => normalizePhone(raw), Error, `expected ${String(raw)} to be rejected`);
  }
});

test("normalizeOtp cleans pasted codes and non-ASCII digits", () => {
  assert.equal(normalizeOtp(" 123 456 "), "123456");
  assert.equal(normalizeOtp("123-456"), "123456");
  assert.equal(normalizeOtp("١٢٣٤٥٦"), "123456");
  assert.equal(normalizeOtp("012345"), "012345");
  for (const raw of ["", "12345", "1234567", "12345a", undefined]) {
    assert.throws(() => normalizeOtp(raw), { message: "Enter the 6-digit code" });
  }
});

test("extractErrorMessage passes string details through", () => {
  assert.equal(
    extractErrorMessage({ detail: "Invalid or expired OTP" }, "fallback"),
    "Invalid or expired OTP"
  );
});

test("extractErrorMessage joins FastAPI 422 details and drops pydantic's prefix", () => {
  const err = {
    detail: [
      { type: "string_pattern_mismatch", loc: ["body", "phone_number"], msg: "String should match pattern '^\\+?\\d+$'" },
      { type: "value_error", loc: ["body", "phone_number"], msg: "Value error, Include your country code" },
    ],
  };
  const msg = extractErrorMessage(err, "fallback");
  assert.equal(msg, "String should match pattern '^\\+?\\d+$'; Include your country code");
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
