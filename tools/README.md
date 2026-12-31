# tools/ — maintainer QA helpers

These are **developer/QA utilities**, not part of the server or client. They drive a
running Chrome (via the DevTools Protocol on `127.0.0.1:9222`), poke the live API,
or exercise a connected radio — the kind of thing you script once and reuse while
debugging the web client.

They are **not** required to build, run, or contribute to the app. If you are just
using the server, ignore this directory.

## Assumptions

- Run them with the project virtualenv, e.g. `.venv/bin/python tools/qa_dom.py`.
  (They self-locate the venv's `site-packages` relative to the repo, so no absolute
  paths are baked in.)
- A Chrome started with `--remote-debugging-port=9222` is reachable on localhost.
- The client page is open at `http://127.0.0.1:8000/client/` where relevant.

## Scripts of note

- `cdpd*.py` — a minimal CDP driver (`nav`, `eval`, `shot`, `targets`).
- `qa_*.py` — one-shot checks against the live page (DOM, geometry, console, net).
- `check_radio.py`, `radio_detail.py`, `radio_release.py` — serial radio probes.
- `shot2.py`, `cdp_shot.py` — screenshots (written under `~/.hermes/screenshots/`).

`scripts/` holds database maintenance/bench utilities (also maintainer-facing).
