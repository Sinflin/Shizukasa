import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { apiBase, wsUrl } from "./api-base.js";

const loc = (href) => new URL(href);

test("loopback pages talk to port 8000 on the same loopback host", () => {
  assert.equal(apiBase(loc("http://localhost:3000/")), "http://localhost:8000");
  assert.equal(apiBase(loc("http://127.0.0.1:5500/index.html")), "http://127.0.0.1:8000");
  assert.equal(wsUrl(loc("http://localhost:3000/")), "ws://localhost:8000/ws");
  assert.equal(wsUrl(loc("http://127.0.0.1:5500/")), "ws://127.0.0.1:8000/ws");
});

test("file:// pages fall back to localhost", () => {
  assert.equal(apiBase(loc("file:///C:/app/index.html")), "http://localhost:8000");
  assert.equal(wsUrl(loc("file:///C:/app/index.html")), "ws://localhost:8000/ws");
});

test("deployed pages use their own origin, with wss on https", () => {
  assert.equal(apiBase(loc("https://chat.example.com/")), "https://chat.example.com");
  assert.equal(wsUrl(loc("https://chat.example.com/")), "wss://chat.example.com/ws");
  assert.equal(apiBase(loc("http://chat.example.com:8080/")), "http://chat.example.com:8080");
  assert.equal(wsUrl(loc("http://chat.example.com:8080/")), "ws://chat.example.com:8080/ws");
});

test("the CSP in index.html allows every loopback URL the app builds", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  const csp = html.match(/http-equiv="Content-Security-Policy" content="([^"]+)"/)[1];
  const connect = csp.split(";").map((d) => d.trim()).find((d) => d.startsWith("connect-src")).split(/\s+/);
  assert.ok(connect.includes("'self'"));
  for (const page of ["http://localhost:3000/", "http://127.0.0.1:3000/", "http://127.0.0.1:5500/"]) {
    assert.ok(connect.includes(apiBase(loc(page))), `${apiBase(loc(page))} missing from connect-src`);
    assert.ok(connect.includes(new URL(wsUrl(loc(page))).origin), `${wsUrl(loc(page))} missing from connect-src`);
  }
});
