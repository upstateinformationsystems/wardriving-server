# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
p = 'wardriving/app.py'
s = open(p).read()

anchor = '''    @app.get("/api/sessions")
    def session_list():
        """Currently-active wardriving sessions + slot capacity."""
        return jsonify({"ok": True, "active": sessions.list_active(),
                        "max_slots": sessions.max_slots})
'''
assert anchor in s, 'anchor'

addition = anchor + '''
    # ---- client dot archive (2026-11-25 dot-sync design D1/D6) ----------------
    # Additive API: clients push every painted session dot (positions, ACKs,
    # and foreign "Intercept" hears the RF ear never catches — the server only
    # paints purple cells because clients report them). Idempotent per
    # (client_id, dot_id); the per-dot acks are what clients trim their local
    # offline spools on. Legacy clients never call it; nothing here changes
    # api/report, api/grid, api/nodes or sessions.
    from .dots import DotArchive
    dots_archive = DotArchive(db)

    @app.post("/api/dots")
    def dots_ingest():
        """Batch ingest client session dots. Body {session?, dots:[...]};
        per-dot acks in the response. Rate-limited with other writes."""
        resp = _require_write()
        if resp:
            return resp
        data = request.get_json(force=True, silent=True) or {}
        cid = request.headers.get("X-Client-Id") or data.get("client_id") or "anonymous"
        raw = data.get("dots")
        if not isinstance(raw, list) or not raw:
            return jsonify({"ok": False, "error": "dots[] required"}), 400
        if len(raw) > 1000:
            return jsonify({"ok": False, "error": "batch max 1000"}), 400
        session = str(data.get("session") or "")[:64] or None
        for d in raw:
            if isinstance(d, dict) and session and not d.get("session"):
                d["session"] = session
        result = dots_archive.upsert(str(cid), raw)
        return jsonify(result)

    @app.get("/api/dots/have")
    def dots_have():
        """Ack-by-id check: ?ids=a,b,c (max 500/batch) -> {ok, have:[...]}.
        The client's trim frontier and honest pending counts come from here."""
        resp = _require_client()
        if resp:
            return resp
        cid = request.headers.get("X-Client-Id") or request.args.get("client_id") or "anonymous"
        ids = [x for x in (request.args.get("ids") or "").split(",") if x][:500]
        return jsonify({"ok": True, "have": dots_archive.have(str(cid), ids)})
'''
s = s.replace(anchor, addition)
open(p, 'w').write(s)
print('endpoints wired')
