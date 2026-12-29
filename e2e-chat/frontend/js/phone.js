// Phone/OTP input normalization + readable API error extraction.
// Pure functions with no DOM/network access, so they are unit-testable
// in node:test without a browser environment.

const E164 = /^\+[1-9][0-9]{6,14}$/;
const EXAMPLE = "+91 98765 43210";

// Whitespace (incl. NBSP), hyphens/dashes, parentheses, dots, and the
// invisible direction marks that come along when copying from contact cards.
const SEPARATORS = /[\s\-\u2010-\u2015().\u200B-\u200F\u202A-\u202E\u2060-\u2069]/g;

// Every Unicode decimal digit set is a run of ten code points starting at its
// zero, so the distance to the start of the run gives the digit's value.
function toAsciiDigits(text) {
  return text.replace(/\p{Nd}/gu, (ch) => {
    let offset = 0;
    while (/\p{Nd}/u.test(String.fromCodePoint(ch.codePointAt(0) - offset - 1))) offset += 1;
    return String(offset % 10);
  });
}

function clean(raw) {
  return typeof raw === "string" ? toAsciiDigits(raw).replace(SEPARATORS, "") : "";
}

// Returns the canonical E.164 form ("+919876543210") that the backend uses as
// the account identity, or throws an Error whose message can be shown as is.
export function normalizePhone(raw) {
  const phone = clean(raw).replace(/^\uFF0B/, "+").replace(/^00/, "+");
  if (E164.test(phone)) return phone;
  if (/^[0-9]+$/.test(phone)) throw new Error(`Include your country code, e.g. ${EXAMPLE}`);
  throw new Error(`Enter a valid phone number with country code, e.g. ${EXAMPLE}`);
}

export function normalizeOtp(raw) {
  const otp = clean(raw);
  if (!/^[0-9]{6}$/.test(otp)) throw new Error("Enter the 6-digit code");
  return otp;
}

// Builds a readable message from a JSON error body. FastAPI 422 responses
// put an ARRAY of {type, loc, msg, input} in `detail`, which renders as
// "[object Object]" when passed to new Error() directly. Strings pass
// through; anything else falls back to the provided fallback message.
export function extractErrorMessage(err, fallback) {
  const detail = err && err.detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    const msgs = detail
      .map((d) => (d && typeof d === "object" && typeof d.msg === "string" ? d.msg : null))
      .filter(Boolean)
      .map((msg) => msg.replace(/^Value error, /, ""));
    if (msgs.length > 0) return msgs.join("; ");
  }
  return fallback;
}
