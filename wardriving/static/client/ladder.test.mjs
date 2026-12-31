// Unit tests for the web ladder refresh policy (ladder.js).
// Run: node --test wardriving/static/client/ladder.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  LADDER_REFRESH_TTL_MS,
  createLadderRefresher,
  shouldRefetchLadder,
  validateLadderPayload,
} from "./ladder.js";

const GREEN_TOP = { name: "green_top", order: [0, 10, 3, 2, 6, 7, 5, 9, 8, 1], green_set: [1, 8] };
const TEAL_TOP = { name: "teal_top", order: [0, 10, 3, 2, 6, 7, 5, 9, 1, 8], green_set: [1, 8] };

function resp(payload, { ok = true, status = 200, raw } = {}) {
  const body = raw !== undefined ? raw : JSON.stringify(payload);
  return { ok, status, text: async () => body, json: async () => JSON.parse(body) };
}

function makeRefresher({ script, startMs = 0 }) {
  let clock = startMs;
  let idx = 0;
  const applied = [];
  const r = createLadderRefresher({
    fetchFn: async () => {
      const step = script[Math.min(idx, script.length - 1)];
      idx++;
      if (step instanceof Error) throw step;
      return typeof step === "function" ? step() : step;
    },
    apply: (order, greenSet, name) => applied.push({ order, greenSet, name }),
    now: () => clock,
  });
  return { r, applied, setClock: (ms) => { clock = ms; } };
}

// ── TTL / shouldRefetchLadder ────────────────────────────────────────────
test("TTL constant is 300 s", () => {
  assert.equal(LADDER_REFRESH_TTL_MS, 300_000);
});

test("shouldRefetch: no prior success -> fetch; 299 s -> no; 300 s -> yes", () => {
  assert.equal(shouldRefetchLadder({ lastSuccessfulFetchAtMs: null, nowMs: 0, force: false }), true);
  assert.equal(shouldRefetchLadder({ lastSuccessfulFetchAtMs: 0, nowMs: 299_000, force: false }), false);
  assert.equal(shouldRefetchLadder({ lastSuccessfulFetchAtMs: 0, nowMs: 300_000, force: false }), true);
  assert.equal(shouldRefetchLadder({ lastSuccessfulFetchAtMs: 0, nowMs: 1000, force: true }), true);
});

test("TTL expiry triggers refetch; inside TTL a non-forced call does not fetch", async () => {
  const { r, applied, setClock } = makeRefresher({ script: [resp(GREEN_TOP), resp(TEAL_TOP)] });
  assert.equal(await r.fetchLadder(true), true);
  assert.equal(r.lastSuccessfulFetchAtMs, 0);
  setClock(299_000);
  assert.equal(await r.fetchLadder(false), false);
  assert.equal(applied.length, 1);
  setClock(300_000);
  assert.equal(await r.fetchLadder(false), true);
  assert.equal(applied.length, 2);
  assert.deepEqual(applied[1].order, TEAL_TOP.order); // hot-switch reflected
  assert.equal(r.lastSuccessfulFetchAtMs, 300_000);
});

// ── Reconnect / visibility: force inside TTL ─────────────────────────────
test("forced refetch (reconnect/visibility) fires inside the TTL window", async () => {
  const { r, applied, setClock } = makeRefresher({ script: [resp(GREEN_TOP), resp(TEAL_TOP)] });
  assert.equal(await r.fetchLadder(true), true);
  setClock(1_000); // well inside TTL
  assert.equal(await r.fetchLadder(true), true);
  assert.equal(applied.length, 2);
});

// ── Failure keeps last-good ──────────────────────────────────────────────
test("failed fetch keeps last-good: error, non-2xx, empty body, bad JSON", async () => {
  const cases = [
    new Error("network down"),
    resp(GREEN_TOP, { ok: false, status: 503 }),
    resp(null, { raw: "" }),
    resp(null, { raw: "{not json" }),
  ];
  for (const bad of cases) {
    const { r, applied } = makeRefresher({ script: [resp(GREEN_TOP), bad] });
    assert.equal(await r.fetchLadder(true), true);
    assert.equal(await r.fetchLadder(true), false);
    assert.equal(applied.length, 1, "apply must not run on failure");
    assert.equal(r.lastSuccessfulFetchAtMs, 0, "timestamp must not advance on failure");
  }
});

test("failure after bootstrap (never succeeded) does not throw and keeps defaults", async () => {
  const { r, applied } = makeRefresher({ script: [new Error("down")] });
  assert.equal(await r.fetchLadder(true), false);
  assert.equal(applied.length, 0);
  assert.equal(r.lastSuccessfulFetchAtMs, null);
});

// ── Validation parity (§4) ───────────────────────────────────────────────
test("validation: missing/empty order, missing/non-array green_set rejected", () => {
  assert.equal(validateLadderPayload({ green_set: [1] }).ok, false);
  assert.equal(validateLadderPayload({ order: [], green_set: [1] }).ok, false);
  assert.equal(validateLadderPayload({ order: [0, 1] }).ok, false);
  assert.equal(validateLadderPayload({ order: [0, 1], green_set: 1 }).ok, false);
  assert.equal(validateLadderPayload(null).ok, false);
  assert.equal(validateLadderPayload("nope").ok, false);
});

test("validation: empty green_set accepted; unknown name accepted", () => {
  const v = validateLadderPayload({ name: "mystery", order: [0, 1], green_set: [] });
  assert.equal(v.ok, true);
  assert.deepEqual(v.greenSet, []);
  assert.equal(v.name, "mystery");
  const noName = validateLadderPayload({ order: [0, 1], green_set: [1] });
  assert.equal(noName.ok, true);
  assert.equal(noName.name, undefined);
});

test("validation: non-integer, out-of-range, duplicate order rejected; duplicate green_set accepted", () => {
  assert.equal(validateLadderPayload({ order: [0, 1.5], green_set: [] }).ok, false);
  assert.equal(validateLadderPayload({ order: [0, "1"], green_set: [] }).ok, false);
  assert.equal(validateLadderPayload({ order: [0, 11], green_set: [] }).ok, false);
  assert.equal(validateLadderPayload({ order: [-1, 1], green_set: [] }).ok, false);
  assert.equal(validateLadderPayload({ order: [0, 1, 1], green_set: [] }).ok, false);
  assert.equal(validateLadderPayload({ order: [0, 1], green_set: [99] }).ok, false);
  const dupGreen = validateLadderPayload({ order: [0, 1], green_set: [1, 1] });
  assert.equal(dupGreen.ok, true);
  assert.deepEqual(dupGreen.greenSet, [1]);
});

test("atomicity: valid order + invalid green_set applies neither field", async () => {
  const bad = resp({ order: [0, 1, 2], green_set: [42] });
  const { r, applied } = makeRefresher({ script: [resp(GREEN_TOP), bad] });
  assert.equal(await r.fetchLadder(true), true);
  assert.equal(await r.fetchLadder(true), false);
  assert.equal(applied.length, 1);
  assert.equal(r.lastSuccessfulFetchAtMs, 0);
});

// ── Coalescing ───────────────────────────────────────────────────────────
test("coalescing: second fetch while in flight is refused, incl. forced", async () => {
  let release;
  const gate = new Promise((res) => { release = res; });
  const { r, applied } = makeRefresher({
    script: [async () => { await gate; return resp(GREEN_TOP); }, resp(TEAL_TOP)],
  });
  const first = r.fetchLadder(true);
  assert.equal(await r.fetchLadder(true), false); // forced, but in flight
  release();
  assert.equal(await first, true);
  assert.equal(applied.length, 1);
  // completion re-arms: a later forced call fetches again
  assert.equal(await r.fetchLadder(true), true);
  assert.equal(applied.length, 2);
});
