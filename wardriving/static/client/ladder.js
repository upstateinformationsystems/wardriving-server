// Ladder refresh policy for the web client — server-authoritative, matching
// iOS Ladder.REFRESH_TTL semantics (LADDER_REFRESH_POLICY.md, t_0b8afe67).
// Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
// GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
//
// Pure, DOM-free, fetch-free: the caller injects fetchFn/apply/now so the
// policy is unit-testable in Node (ladder.test.mjs). The TTL constant lives
// here and nowhere else in the web tree — Android/iOS keep their own copies.
export const LADDER_REFRESH_TTL_MS = 300_000; // 300 s, matching iOS REFRESH_TTL
export const LADDER_STATUS_MIN = 0;
export const LADDER_STATUS_MAX = 10;

function isStatusEntry(v) {
  return typeof v === "number" && Number.isInteger(v)
    && v >= LADDER_STATUS_MIN && v <= LADDER_STATUS_MAX;
}

// Validate a /api/ladder payload per LADDER_REFRESH_POLICY.md §4 (parity with
// iOS Ladder.parse, plus the flagged range/duplicate strengthening).
// Returns { ok:true, order, greenSet, name } or { ok:false, reason }.
// name is advisory only — never a validity gate.
export function validateLadderPayload(p) {
  if (!p || typeof p !== "object" || Array.isArray(p)) {
    return { ok: false, reason: "payload-not-object" };
  }
  if (!Array.isArray(p.order) || p.order.length === 0) {
    return { ok: false, reason: "order-missing-or-empty" };
  }
  if (!Array.isArray(p.green_set)) {
    return { ok: false, reason: "green_set-missing-or-not-array" };
  }
  for (const s of p.order) {
    if (!isStatusEntry(s)) return { ok: false, reason: "order-entry-invalid" };
  }
  for (const s of p.green_set) {
    if (!isStatusEntry(s)) return { ok: false, reason: "green_set-entry-invalid" };
  }
  if (new Set(p.order).size !== p.order.length) {
    return { ok: false, reason: "order-duplicate" };
  }
  return {
    ok: true,
    order: [...p.order],
    greenSet: [...new Set(p.green_set)],
    name: typeof p.name === "string" ? p.name : undefined,
  };
}

// Fetch iff forced, never succeeded, or the last SUCCESSFUL fetch is at/after
// TTL. Boundary is inclusive (299 s -> no, 300 s -> yes, as on iOS).
export function shouldRefetchLadder({ lastSuccessfulFetchAtMs, nowMs, force, ttlMs }) {
  if (force) return true;
  if (lastSuccessfulFetchAtMs == null) return true;
  return nowMs - lastSuccessfulFetchAtMs >= (ttlMs ?? LADDER_REFRESH_TTL_MS);
}

// State machine: at most one fetch in flight (coalescing, incl. forced calls);
// a fetch that fails, is non-2xx, has an empty/undecodable body, or fails
// validation changes nothing — the last-good ladder and the
// lastSuccessfulFetchAtMs timestamp are left untouched, so a failure can
// never starve the next retry. A valid payload is applied atomically via
// `apply(order, greenSet, name)` and only then advances the timestamp.
export function createLadderRefresher({ fetchFn, apply, now, ttlMs }) {
  const nowFn = now || (() => Date.now());
  let lastSuccessfulFetchAtMs = null;
  let inFlight = false;

  async function fetchLadder(force = false) {
    if (inFlight) return false; // coalesce: a forced call while in flight is refused
    if (!shouldRefetchLadder({
      lastSuccessfulFetchAtMs, nowMs: nowFn(), force, ttlMs,
    })) return false;
    inFlight = true;
    try {
      const res = await fetchFn();
      if (!res || res.ok === false) return false; // transport error / non-2xx
      let payload;
      if (typeof res.text === "function") {
        const text = await res.text();
        if (!text) return false; // empty body
        try { payload = JSON.parse(text); } catch { return false; }
      } else if (typeof res.json === "function") {
        try { payload = await res.json(); } catch { return false; }
      } else {
        return false;
      }
      const v = validateLadderPayload(payload);
      if (!v.ok) return false; // rejected: keep last-good, touch nothing
      apply(v.order, v.greenSet, v.name);
      lastSuccessfulFetchAtMs = nowFn(); // advance only on a valid apply
      return true;
    } catch {
      return false; // any throw (fetchFn, res.text, apply): keep last-good
    } finally {
      inFlight = false;
    }
  }

  return {
    fetchLadder,
    get lastSuccessfulFetchAtMs() { return lastSuccessfulFetchAtMs; },
    get inFlight() { return inFlight; },
  };
}
