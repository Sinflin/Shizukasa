// Shared phone normalization + readable API error extraction.
// Pure functions with no DOM/network access, so they are unit-testable
// in node:test without a browser environment.

// Strips spaces, dashes and parentheses so "+1 555 555-5555" and
// "+1(555)555 5555" become "+15555555555" — matching the backend's
// normalized E.164-ish identity. Non-strings are returned untouched.
export function normalizePhone(raw) {
  if (typeof raw !== "string") return raw;
  return raw.replace(/[\s\-()]/g, "");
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
      .filter(Boolean);
    if (msgs.length > 0) return msgs.join("; ");
  }
  return fallback;
}
