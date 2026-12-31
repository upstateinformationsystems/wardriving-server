# API keys: one key can span multiple nodes

Status: **confirmed** (analysis-only — no code change). Filed from kanban `t_6d7aae93`.

## The model
Auth (`_client_ok`, `app.py`) accepts the admin `WARD_SECRET` **or** any registered
`app_clients.secret` via `db.client_by_secret(provided)`. There is **no binding between
a key and a node number** anywhere in the schema (`app_clients`: `id`, `client_id`
UNIQUE, `secret`, `name`). So the SAME key pasted on N devices authenticates all N.

## What sharing a key affects (and doesn't)
- Leaderboard / identity is by `app_id` = the device's registered **NAME**
  (`reportAppId()` ← localStorage `wardriving-device-name` / node short name), **not**
  the key.
  - Two nodes sharing ONE key appear as **separate** leaderboard entries only if they
    use **different** device names; the same name merges them into **one** identity.
- The key itself is per-device (localStorage `wardriving-api-key`); each device keeps
  its own copy.

## Documented default (recommended)
Share **one key** across your devices = **ONE leaderboard identity** (matches current
behaviour with zero code). Register **per device** ("Get a key" on each) = **SEPARATE**
identities.

## Edge cases
- `client_id` is UNIQUE but `secret` is not; `client_by_secret` returns the first match.
  Sharing one key is fine (it is one client row). Do **not** mint duplicate
  `app_clients` rows with the same secret.
- Optional future nicety ONLY if per-node key tracking is ever wanted: a `node_num`
  column (or join table) on `app_clients`. Out of scope unless requested.
