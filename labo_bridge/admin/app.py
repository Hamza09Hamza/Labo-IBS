"""
Local admin web UI for labo_bridge - view/edit machine <-> labo_param
mappings, browse captured samples, and see live match/pending stats.

Run with: python -m labo_bridge.admin
Binds to 127.0.0.1 only - this is a single-operator local tool, not exposed
to the network. It edits labo_bridge/mappings.py directly (see
mappings_editor.py) and reads/writes the clinic Postgres DB
(labo_bridge.samples / labo_bridge_results / pending_params), which is the
ONLY persistence layer for this project (local SQLite was retired).
"""

import importlib
import logging
import os
import re
import subprocess
import sys
import urllib.parse

from flask import Flask, jsonify, request, send_from_directory

# Werkzeug (Flask's dev server) logs every request by default - with the
# admin UI's live 2-3s polling (machines/mappings/pending/samples/status),
# that's a wall of "GET ... 200 -" lines drowning out anything useful in
# the terminal. Only warnings/errors (failed requests, tracebacks) print now;
# routine 200s from polling are silenced.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir)))

from labo_bridge import mapping_store, server as server_module
from labo_bridge import runtime_ports, live_status, pg
from labo_bridge.admin import mappings_editor as me
from labo_bridge.admin import config_editor as ce
from labo_bridge.admin import machines_editor as mce
from labo_bridge.admin import photo_processing

try:
    import psycopg2
    from labo_bridge import pg as pg_module
except Exception:
    psycopg2 = None
    pg_module = None

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

app = Flask(__name__, static_folder=None)


def _reload_mappings():
    """Drop the cached mappings so the next read comes from the database."""
    mapping_store.invalidate()


def _pg():
    """
    Return a live Postgres connection, or None if unreachable. Callers must
    handle None gracefully (empty result, 503, etc.) - Postgres being down
    should degrade individual endpoints, never crash the whole admin UI.
    """
    if pg_module is None:
        return None
    return pg_module._get_conn()


def _pg_query(sql, params=()):
    """Run a SELECT and return (columns, rows), or (None, None) if PG is down."""
    conn = _pg()
    if conn is None:
        return None, None
    with conn.cursor() as cur:
        cur.execute(sql, params)
        cols = [c.name for c in cur.description]
        rows = cur.fetchall()
    return cols, rows


def _pg_rows_as_dicts(sql, params=()):
    cols, rows = _pg_query(sql, params)
    if cols is None:
        return []
    return [dict(zip(cols, row)) for row in rows]


# ---------------------------------------------------------------------------
# Static frontend
# ---------------------------------------------------------------------------

def _no_cache(resp):
    """
    Force the browser to always re-fetch static files (never serve a stale
    cached app.js/style.css/index.html). Without this, the dev server answers
    conditional requests with 304 Not Modified and the browser keeps running
    an OLD cached copy of the JS even after the file on disk changed - which
    caused a whole class of "the fix isn't taking effect" confusion, including
    a stale app.js re-registering the poll loop many times over and flooding
    the server with requests.
    """
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/")
def index():
    return _no_cache(send_from_directory(STATIC_DIR, "index.html"))


@app.route("/<path:filename>")
def static_files(filename):
    return _no_cache(send_from_directory(STATIC_DIR, filename))


# ---------------------------------------------------------------------------
# Machines overview
# ---------------------------------------------------------------------------

# Per-machine display/API settings (label, kind, protocol, port, color,
# photo, machine_id) now live in labo_bridge.machine_config (see pg.py's
# module docstring for why: rewriting this file's source on every settings
# change was fragile - a save could hang waiting on the OS/antivirus to
# release the file handle, or a botched edit could leave invalid Python and
# crash the whole admin server on next reload; both happened in practice).
# This function replaces the old hardcoded MACHINE_META dict - call it
# fresh wherever the old dict used to be read directly, since Postgres is
# now the actual source of truth, not module-level state.
def _machine_meta():
    return pg_module.get_all_machine_configs() if pg_module else {}


# machine key -> which existing machine's decoder it reuses + what protocol
# that decoder speaks. Mirrors machines_editor.DECODER_MODULES - the admin UI
# only ever offers picking one of these, never freehand decoder code, since
# writing a new decoder is a real engineering task (see decoders/ - each one
# encodes hard-won knowledge about that exact analyzer's wire format), not
# something to generate blind from a web form.
DECODER_CHOICES = {
    "xn330": "astm", "ismart": "astm", "selectra": "astm", "cyanvision": "hl7",
    "xs500i": "astm",
}

MACHINES_DIR = os.path.join(STATIC_DIR, "machines")
ALLOWED_PHOTO_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".svg"}


@app.route("/api/decoders")
def api_decoders():
    """List existing machines whose decoder can be reused for a new analyzer."""
    meta = _machine_meta()
    return jsonify([
        {"machine": m, "label": meta.get(m, {}).get("label", m), "protocol": p}
        for m, p in DECODER_CHOICES.items()
    ])


@app.route("/api/machines", methods=["POST"])
def api_add_machine():
    """
    Add a brand-new analyzer: writes labo_bridge.machine_config (Postgres),
    MACHINES (server.py), and an empty curated map (mappings.py), saves an
    optional photo upload, then starts its listener thread live via
    server_module.register_machine() - no process restart needed, same
    principle as the live port-rebind mechanism.
    """
    machine = (request.form.get("machine") or "").strip().lower()
    label = (request.form.get("label") or "").strip()
    kind = (request.form.get("kind") or "").strip()
    reuse_decoder_from = (request.form.get("reuse_decoder_from") or "").strip()
    port_raw = (request.form.get("port") or "").strip()
    color = (request.form.get("color") or "#0C8599").strip()
    machine_id_raw = (request.form.get("machine_id") or "").strip()

    if not re.match(r"^[a-z][a-z0-9_]*$", machine):
        return jsonify({"error": "machine key must be lowercase letters/numbers/underscore, "
                                  "starting with a letter (e.g. 'cobas_c111')"}), 400
    if machine in server_module.MACHINES:
        return jsonify({"error": f"machine {machine!r} already exists"}), 400
    if not label:
        return jsonify({"error": "display name is required"}), 400
    if reuse_decoder_from not in DECODER_CHOICES:
        return jsonify({"error": f"pick a decoder to reuse from: {sorted(DECODER_CHOICES)}"}), 400

    try:
        port = int(port_raw)
    except ValueError:
        return jsonify({"error": "port must be a number"}), 400
    if not (1024 <= port <= 65535):
        return jsonify({"error": "port must be between 1024 and 65535"}), 400
    machine_id = None
    if machine_id_raw:
        try:
            machine_id = int(machine_id_raw)
        except ValueError:
            return jsonify({"error": "machine_id must be a number"}), 400
    in_use = [m for m, cfg in server_module.MACHINES.items()
             if runtime_ports.get_port_for(m, cfg["port"]) == port]
    if in_use:
        return jsonify({"error": f"port {port} is already used by {in_use[0]}"}), 400

    protocol = DECODER_CHOICES[reuse_decoder_from]

    photo_rel = None
    photo_file = request.files.get("photo")
    if photo_file and photo_file.filename:
        ext = os.path.splitext(photo_file.filename)[1].lower()
        if ext not in ALLOWED_PHOTO_EXTS:
            return jsonify({"error": f"photo must be one of: {sorted(ALLOWED_PHOTO_EXTS)}"}), 400
        os.makedirs(MACHINES_DIR, exist_ok=True)
        # Background-removed automatically before saving (see
        # photo_processing.py) so every uploaded photo matches the clean,
        # transparent look of the existing machine cards, whatever format/
        # background it came in with - always saved as .png since that's
        # the only format that can actually hold the new alpha channel.
        processed = photo_processing.remove_background(photo_file.read())
        with open(os.path.join(MACHINES_DIR, f"{machine}.png"), "wb") as f:
            f.write(processed)
        photo_rel = f"machines/{machine}.png"

    try:
        mce.add_machine(machine, protocol, reuse_decoder_from, port)
        me.add_machine_map(machine)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    cfg_key = "decode_record" if protocol == "astm" else "decode_segment"
    # pull the actual function object from the already-imported decoder
    # module - server_module imports xn330/ismart/selectra/cyanvision itself,
    # so no new import is needed here.
    decoder_module = {
        "xn330": server_module.xn330, "ismart": server_module.ismart,
        "selectra": server_module.selectra, "cyanvision": server_module.cyanvision,
        "xs500i": server_module.xn330,
    }[reuse_decoder_from]
    new_cfg = {"protocol": protocol, cfg_key: getattr(decoder_module, cfg_key),
              "initial_ack": False, "port": port}
    server_module.register_machine(machine, new_cfg)

    pg_module.upsert_machine_config(machine, label=label, kind=kind or "Analyzer",
                                    protocol=protocol.upper(), port=port,
                                    color=color, photo=photo_rel, photo_bg="transparent",
                                    machine_id=machine_id if machine_id is not None else "__unset__")
    _reload_mappings()

    return jsonify({"ok": True, "machine": machine})


@app.route("/api/machines")
def api_machines():
    editable = me.list_machines()
    matched_counts = dict(_pg_query(
        "SELECT machine, COUNT(*) FROM labo_bridge.labo_bridge_results GROUP BY machine"
    )[1] or [])
    pending_counts = dict(_pg_query(
        "SELECT machine, COUNT(*) FROM labo_bridge.pending_params GROUP BY machine"
    )[1] or [])
    sample_counts = dict(_pg_query(
        "SELECT machine, COUNT(*) FROM labo_bridge.samples GROUP BY machine"
    )[1] or [])
    last_seen_map = dict(_pg_query(
        "SELECT machine, MAX(received_at) FROM labo_bridge.samples GROUP BY machine"
    )[1] or [])

    all_meta = _machine_meta()
    out = []
    for machine, cfg in server_module.MACHINES.items():
        meta = all_meta.get(machine, {})
        machine_map = mapping_store.get_maps().get(machine, {})
        live = live_status.get(machine)
        last_seen = last_seen_map.get(machine)

        out.append({
            "machine": machine,
            "label": meta.get("label", machine),
            "kind": meta.get("kind", ""),
            "protocol": meta.get("protocol", cfg.get("protocol", "").upper()),
            "port": runtime_ports.get_port_for(machine, cfg.get("port")),
            "color": meta.get("color", "#0C8599"),
            "photo": meta.get("photo"),
            "photo_bg": meta.get("photo_bg", "transparent"),
            "machine_id": meta.get("machine_id"),
            "ip_address": meta.get("ip_address"),
            "mapped_codes": len(machine_map),
            "sample_count": sample_counts.get(machine, 0),
            "matched_count": matched_counts.get(machine, 0),
            "pending_count": pending_counts.get(machine, 0),
            "last_seen": last_seen.isoformat() if last_seen else None,
            "editable": editable.get(machine, False),
            # Real-time state from the listener thread itself (only accurate
            # when the listener runs in this same process - i.e. via
            # run_all.py, not a standalone `python -m labo_bridge.admin`).
            "live_state": live["state"],       # "listening" | "connected" | "unknown"
            "live_since": live["since"],
            "live_source_ip": live["source_ip"],
        })
    return jsonify(out)


def _resolve_ping_target(machine):
    """
    Returns (ip, is_configured). Prefers the IP explicitly set on this
    machine's config (real, machine-specific, entered from the analyzer's
    own network settings screen). Falls back to the last-seen source_ip
    from samples/live_status ONLY if no configured IP exists - but on
    networks where every analyzer routes through one shared gateway/NAT
    (confirmed on this deployment: all 6 machines show the same source_ip),
    that fallback can't actually distinguish one machine from another, so
    callers must surface is_configured=False to the user rather than
    silently presenting it as equivalent, machine-specific signal.
    """
    meta = pg_module.get_machine_config(machine) or {}
    configured_ip = (meta.get("ip_address") or "").strip()
    if configured_ip:
        return configured_ip, True

    live = live_status.get(machine)
    ip = live.get("source_ip")
    if not ip:
        cols, rows = _pg_query(
            "SELECT source_ip FROM labo_bridge.samples WHERE machine = %s "
            "AND source_ip IS NOT NULL AND source_ip <> '' "
            "ORDER BY received_at DESC LIMIT 1",
            (machine,),
        )
        ip = rows[0][0] if rows else None
    return ip, False


def _ping_ip(ip):
    try:
        result = subprocess.run(
            ["ping", "-n", "2", "-w", "1000", ip],
            capture_output=True, text=True, timeout=6,
        )
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        return False


@app.route("/api/machines/<machine>/ping")
def api_ping_machine(machine):
    """
    Real ICMP ping to this machine's configured IP (if set in its config)
    or its last-seen source IP as a fallback. "Listening" vs "Connected"
    only reflects whether a TCP session is open right now - several
    analyzers only open one when they have data to send, so that alone
    doesn't tell you if the machine is even powered on and reachable on
    the network between transmissions. Ping fills that specific gap.
    """
    if machine not in server_module.MACHINES:
        return jsonify({"error": f"unknown machine {machine!r}"}), 404

    ip, is_configured = _resolve_ping_target(machine)
    if not ip:
        return jsonify({"ok": False, "error": "no known IP for this machine yet - "
                         "set one in its config, or it needs to send us something first"}), 404

    reachable = _ping_ip(ip)
    return jsonify({"ok": True, "ip": ip, "reachable": reachable, "is_configured": is_configured})


@app.route("/api/machines/ping-all")
def api_ping_all_machines():
    """Ping every machine, same resolution/fallback rules as api_ping_machine."""
    results = []
    for machine in server_module.MACHINES:
        ip, is_configured = _resolve_ping_target(machine)
        if not ip:
            results.append({"machine": machine, "ip": None, "reachable": None,
                             "is_configured": False})
            continue
        results.append({"machine": machine, "ip": ip, "reachable": _ping_ip(ip),
                         "is_configured": is_configured})
    return jsonify(results)


# ---------------------------------------------------------------------------
# Mapping table for one machine
# ---------------------------------------------------------------------------

@app.route("/api/machines/<machine>/mappings")
def api_machine_mappings(machine):
    machine_map = mapping_store.get_maps().get(machine)
    if machine_map is None and (machine in me.list_machines()
                                or mapping_store.get_machine_tests(machine)):
        machine_map = {}
    if machine_map is None:
        return jsonify({"error": f"unknown machine {machine!r}"}), 404

    recent_by_code = {}
    if machine_map:
        rows = _pg_rows_as_dicts(
            """
            SELECT DISTINCT ON (test_code) test_code, result_value, unit, received_at
            FROM labo_bridge.labo_bridge_results
            WHERE machine = %s
            ORDER BY test_code, received_at DESC
            """,
            (machine,),
        )
        recent_by_code = {r["test_code"]: r for r in rows}

    order_codes = _order_codes(machine)
    entries = []
    for code, targets in machine_map.items():
        # Each code maps to a LIST of targets (mappings.py) - almost always
        # just one, but a code can legitimately have more (matcher.match_all()
        # sends every one). "targets" carries the FULL list for the admin UI
        # to show/edit; the flat param_id/service_tarification_id/etc. fields
        # below still mirror just the first/primary one, for any part of the
        # UI (search, mapped-table row summary) that only cares about "the"
        # match rather than every one.
        param_id, st_id, st_name, abbrev, name = targets[0]
        recent = recent_by_code.get(code)
        entries.append({
            "code": code,
            "param_id": param_id,
            "service_tarification_id": st_id,
            "service_tarification_name": st_name,
            "abbrev": abbrev,
            "name": name,
            "targets": [
                {"param_id": t[0], "service_tarification_id": t[1],
                 "service_tarification_name": t[2], "abbrev": t[3], "name": t[4]}
                for t in targets
            ],
            "last_value": recent["result_value"] if recent else None,
            "last_unit": recent["unit"] if recent else None,
            "last_seen": recent["received_at"].isoformat() if recent else None,
            **order_codes.get(code, _NO_ORDER_CODE),
        })
    # Selectra tests registered with a Nom abrégé but no clinic match yet.
    for code, test in mapping_store.get_machine_tests(machine).items():
        if code in machine_map:
            continue
        recent = recent_by_code.get(code)
        entries.append({
            "code": code,
            "param_id": None, "service_tarification_id": None,
            "service_tarification_name": None, "abbrev": None, "name": None,
            "targets": [],
            "last_value": recent["result_value"] if recent else None,
            "last_unit": recent["unit"] if recent else None,
            "last_seen": recent["received_at"].isoformat() if recent else None,
            **order_codes.get(code, _NO_ORDER_CODE),
        })
    entries.sort(key=lambda r: r["code"])
    return jsonify({
        "machine": machine,
        "editable": me.list_machines().get(machine, False),
        "has_order_codes": machine == "selectra",
        # Built-in Selectra codes, so the edit dialog can lock the field even
        # for a code opened from Pending (no mapping entry yet).
        "builtin_order_codes": _builtin_order_codes(machine),
        "entries": entries,
    })


_NO_ORDER_CODE = {"machine_code": None, "machine_code_builtin": False, "preferred_for_orders": False}


def _builtin_order_codes(machine):
    if machine != "selectra":
        return {}
    from selectra_host_query.protocol import KNOWN_SHORT_CODES
    return dict(KNOWN_SHORT_CODES)


def _order_codes(machine):
    """{result code: Selectra order code fields}; empty for other machines."""
    if machine != "selectra":
        return {}
    from selectra_host_query.protocol import KNOWN_SHORT_CODES
    out = {
        code: {"machine_code": short, "machine_code_builtin": True, "preferred_for_orders": False}
        for code, short in KNOWN_SHORT_CODES.items()
    }
    for code, test in mapping_store.get_machine_tests(machine).items():
        out[code] = {
            "machine_code": test["machine_code"],
            "machine_code_builtin": False,
            "preferred_for_orders": bool(test.get("preferred_for_orders")),
        }
    return out


def _requested_machine_test(machine, code, body):
    """Order-side fields from the admin form, validated like the public API.

    Returns None when the form did not send them (field left untouched).
    """
    if machine != "selectra" or "machine_code" not in body:
        return None
    from selectra_host_query.app import _validate_machine_code
    from selectra_host_query.protocol import KNOWN_SHORT_CODES
    machine_code = str(body.get("machine_code") or "").strip()
    if code in KNOWN_SHORT_CODES:
        # Built-in tests keep their confirmed code; only results are editable.
        if machine_code and machine_code != KNOWN_SHORT_CODES[code]:
            raise _AdminConflict(
                f"{code!r} is a confirmed built-in Selectra test; its Nom abrégé stays "
                f"{KNOWN_SHORT_CODES[code]!r}"
            )
        return None
    if not machine_code:
        return {"machine_code": None}
    return {
        "machine_code": _validate_machine_code(machine, code, machine_code),
        "preferred_for_orders": bool(body.get("preferred_for_orders")),
    }


class _AdminConflict(Exception):
    pass


@app.route("/api/machines/<machine>/mappings/<path:code>", methods=["PUT"])
def api_upsert_mapping(machine, code):
    code = urllib.parse.unquote(code)  # see api_sample_detail's comment on <path:> + %2F
    body = request.get_json(force=True)
    # "targets" (a list) is the current shape - one code can map to more than
    # one clinic param/exam. Still accept the old flat single-target body
    # (param_id/service_tarification_id/... at the top level, no "targets"
    # key) as a fallback so any older caller/script keeps working unchanged.
    targets = body.get("targets")
    if targets is None:
        targets = [{
            "param_id": body.get("param_id"),
            "service_tarification_id": body.get("service_tarification_id"),
            "service_tarification_name": body.get("service_tarification_name"),
            "abbrev": body.get("abbrev"),
            "name": body.get("name"),
        }]
    try:
        machine_test = _requested_machine_test(machine, code, body)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except (LookupError, _AdminConflict) as e:
        return jsonify({"error": str(e).strip("'\"")}), 409
    if not targets and not (machine_test or {}).get("machine_code"):
        return jsonify({"error": "pick a clinic parameter or exam to match this code to"
                        + (", or give a Nom abrégé" if machine == "selectra" else "")}), 400
    try:
        me.upsert_entry(
            machine, code,
            targets=[
                {
                    "param_id": t.get("param_id") or None,
                    "service_tarification_id": t.get("service_tarification_id") or None,
                    "service_tarification_name": t.get("service_tarification_name") or "",
                    "abbrev": t.get("abbrev") or "",
                    "name": t.get("name") or "",
                }
                for t in targets
            ],
            machine_test=machine_test,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except mapping_store.MappingStoreUnavailable as e:
        return jsonify({"error": str(e)}), 503
    _reload_mappings()
    return jsonify({"ok": True})


@app.route("/api/machines/<machine>/mappings/<path:code>", methods=["DELETE"])
def api_delete_mapping(machine, code):
    code = urllib.parse.unquote(code)  # see api_sample_detail's comment on <path:> + %2F
    try:
        found = me.delete_entry(machine, code)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except mapping_store.MappingStoreUnavailable as e:
        return jsonify({"error": str(e)}), 503
    if not found:
        return jsonify({"error": f"{code!r} not found in {machine}'s map"}), 404
    _reload_mappings()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Pending (unmapped) codes actually seen from the analyzer - the whole point
# of "find what needs mapping next" instead of guessing.
# ---------------------------------------------------------------------------

@app.route("/api/machines/<machine>/pending")
def api_machine_pending(machine):
    # pending_params is already one row per (machine, test_code) - a mapping
    # backlog, not a result log - so no aggregation is needed here anymore.
    rows = _pg_rows_as_dicts(
        """
        SELECT test_code, seen_count,
               example_value AS sample_value, example_unit AS sample_unit,
               last_seen_at AS last_seen
        FROM labo_bridge.pending_params
        WHERE machine = %s
        ORDER BY seen_count DESC
        """,
        (machine,),
    )
    for r in rows:
        if r.get("last_seen") is not None:
            r["last_seen"] = r["last_seen"].isoformat()
    return jsonify(rows)


# ---------------------------------------------------------------------------
# Recent samples for one machine (drill-down)
# ---------------------------------------------------------------------------

@app.route("/api/machines/<machine>/samples")
def api_machine_samples(machine):
    """
    Paginated, newest-first, with an optional received_at date range.
    Nothing is ever deleted or archived here - this only changes what's
    fetched from labo_bridge.samples for the current page; the full
    history always exists and is reachable by paging or widening the
    date range (previously the frontend never asked for more than the
    first 25 rows at all, with no way to see anything older).
    """
    page = max(1, int(request.args.get("page", 1)))
    page_size = min(200, max(1, int(request.args.get("page_size", 25))))
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    search = request.args.get("search", "").strip()

    where = ["machine = %s"]
    params = [machine]
    if date_from:
        where.append("received_at >= %s")
        params.append(date_from)
    if date_to:
        # date_to is a plain YYYY-MM-DD from an <input type="date">; treat
        # it as inclusive of the whole day, not midnight at its start.
        where.append("received_at < (%s::date + interval '1 day')")
        params.append(date_to)
    if search:
        # Pagination moved filtering server-side - the old client-side
        # .filter() only ever searched within whatever page was already
        # fetched (at most 25 rows), silently missing every older match.
        where.append("(sample_id ILIKE %s OR patient_name ILIKE %s)")
        params.append(f"%{search}%")
        params.append(f"%{search}%")
    where_sql = " AND ".join(where)

    total = _pg_rows_as_dicts(
        f"SELECT COUNT(*) AS n FROM labo_bridge.samples WHERE {where_sql}", params
    )
    total_count = total[0]["n"] if total else 0

    rows = _pg_rows_as_dicts(
        f"SELECT * FROM labo_bridge.samples WHERE {where_sql} "
        f"ORDER BY received_at DESC LIMIT %s OFFSET %s",
        params + [page_size, (page - 1) * page_size],
    )
    for r in rows:
        if r.get("received_at") is not None:
            r["received_at"] = r["received_at"].isoformat()

    return jsonify({
        "rows": rows,
        "total": total_count,
        "page": page,
        "page_size": page_size,
    })


@app.route("/api/samples/<machine>/<path:sample_id>")
def api_sample_detail(machine, sample_id):
    # <path:...> (not the default <sample_id>) so a slash-containing sample
    # ID (e.g. Selectra's "crp/796") doesn't 404 - the default string
    # converter treats "/" as a path-segment boundary. BUT: unlike normal
    # query-string decoding, Werkzeug does NOT auto-decode %2F back to "/"
    # inside a <path:> segment (confirmed - it arrives as the literal
    # string "crp%2F796"), so it must be unquoted here or the DB lookup
    # below silently searches for the wrong string and returns nothing.
    sample_id = urllib.parse.unquote(sample_id)
    # Only matched results are sample-scoped. pending_params tracks unmapped
    # CODES, not results tied to any one sample - there's nothing per-sample
    # to show for pending (see pg.py's module docstring).
    sample_rows = _pg_rows_as_dicts(
        "SELECT * FROM labo_bridge.samples WHERE machine = %s AND sample_id = %s LIMIT 1",
        (machine, sample_id),
    )
    sample = sample_rows[0] if sample_rows else None
    if sample and sample.get("received_at") is not None:
        sample["received_at"] = sample["received_at"].isoformat()

    matched = _pg_rows_as_dicts(
        "SELECT * FROM labo_bridge.labo_bridge_results "
        "WHERE machine = %s AND sample_id = %s ORDER BY id",
        (machine, sample_id),
    )
    for r in matched:
        if r.get("received_at") is not None:
            r["received_at"] = r["received_at"].isoformat()
    machine_meta = _machine_meta().get(machine, {})
    return jsonify({
        "sample": sample,
        "matched": matched,
        "machine_id": machine_meta.get("machine_id"),
    })


# ---------------------------------------------------------------------------
# labo_param / exam search - used by the mapping edit modal's "match to a
# clinic parameter" field. Clinic-DB-only by design: a mapping is [our
# unmatched code] -> [their clinic param/exam] - the machine-code side is
# picked from OUR pending list (see the fCode datalist in app.js), so this
# search only needs to answer "what does the clinic call this", not also
# re-surface codes we've already mapped (that would blur the two sides of
# the match together).
# ---------------------------------------------------------------------------

@app.route("/api/param-search")
def api_param_search():
    q = request.args.get("q", "").strip()
    if len(q) < 1:
        return jsonify([])

    if pg_module is None:
        return jsonify({"error": "clinic Postgres DB unreachable"}), 503
    conn = pg_module._get_conn()
    if conn is None:
        return jsonify({"error": "clinic Postgres DB unreachable"}), 503
    # A purely numeric query also matches lp.id exactly (e.g. typing "99138"
    # jumps straight to that param) - in addition to, not instead of, the
    # usual name/abbreviation search, since a query could coincidentally be
    # numeric-looking text too.
    id_match = int(q) if q.isdigit() else None
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT lp.id, lp.abbreviation, lp.name, lp.um,
                   ltp.service_tarification_id, st.name AS service_tarification_name
            FROM labo.labo_param lp
            LEFT JOIN labo.labo_test_param ltp ON ltp.param_id = lp.id
            LEFT JOIN clinic_management.service_tarification st ON st.id = ltp.service_tarification_id
            WHERE lp.name ILIKE %s OR lp.abbreviation ILIKE %s OR lp.id = %s
            ORDER BY (lp.id = %s) DESC, lp.name LIMIT 25
            """,
            (f"%{q}%", f"%{q}%", id_match, id_match),
        )
        cols = [c.name for c in cur.description]
        db_hits = [dict(zip(cols, row)) for row in cur.fetchall()]
    return jsonify(db_hits)


@app.route("/api/exam-search")
def api_exam_search():
    q = request.args.get("q", "").strip()
    if len(q) < 1 or pg_module is None:
        return jsonify([])
    conn = pg_module._get_conn()
    if conn is None:
        return jsonify({"error": "clinic Postgres DB unreachable"}), 503
    id_match = int(q) if q.isdigit() else None
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, name, is_composed
            FROM clinic_management.service_tarification
            WHERE (name ILIKE %s OR id = %s) AND deleted_at IS NULL
            ORDER BY (id = %s) DESC, name LIMIT 25
            """,
            (f"%{q}%", id_match, id_match),
        )
        cols = [c.name for c in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    return jsonify(rows)


# ---------------------------------------------------------------------------
# System status - DB connectivity, API flag, etc.
# ---------------------------------------------------------------------------

@app.route("/api/status")
def api_status():
    from labo_bridge import config as config_module
    pg_ok = False
    pg_error = None
    if pg_module is not None:
        conn = pg_module._get_conn()
        pg_ok = conn is not None
        if not pg_ok:
            pg_error = "unreachable"
    return jsonify({
        "postgres_ok": pg_ok,
        "postgres_error": pg_error,
        "use_machine_result_api": getattr(config_module, "USE_MACHINE_RESULT_API", False),
        "api_endpoint": getattr(__import__("labo_bridge.api_client", fromlist=["ENDPOINT"]),
                               "ENDPOINT", None),
    })


# ---------------------------------------------------------------------------
# API settings - real edits to api_client.py / config.py
# ---------------------------------------------------------------------------

@app.route("/api/settings/api")
def api_get_api_settings():
    return jsonify(ce.get_current())


@app.route("/api/settings/api", methods=["PUT"])
def api_put_api_settings():
    body = request.get_json(force=True)
    try:
        result = ce.update(
            endpoint=body.get("endpoint"),
            api_token=body.get("api_token"),
            use_machine_result_api=body.get("use_machine_result_api"),
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(result)


# ---------------------------------------------------------------------------
# Machine config - display name, machine_id (both in labo_bridge.
# machine_config, a plain Postgres UPDATE - see pg.py's module docstring for
# why this isn't a file edit anymore) and listen port (live rebind via
# runtime_ports.json - no restart needed, see server.py's _serve_one_machine
# which polls this on every accept-loop tick)
# ---------------------------------------------------------------------------

@app.route("/api/machines/<machine>/config", methods=["PUT"])
def api_put_machine_config(machine):
    if machine not in server_module.MACHINES:
        return jsonify({"error": f"unknown machine {machine!r}"}), 404
    if pg_module is None:
        return jsonify({"error": "clinic Postgres DB unreachable"}), 503

    # multipart/form-data when a photo file is attached, JSON otherwise - the
    # frontend always sends multipart now so one code path handles both.
    if request.content_type and request.content_type.startswith("multipart/"):
        data = request.form
    else:
        data = request.get_json(force=True) or {}

    def _get(key):
        # Distinguish "key absent" (don't touch) from "key present but empty"
        # (clear it) - request.form/get_json both return None for missing.
        return data.get(key) if key in data else "__absent__"

    label = _get("label")
    port = _get("port")
    kind = _get("kind")
    color = _get("color")
    machine_id = _get("machine_id")
    ip_address = _get("ip_address")

    if label not in (None, "__absent__"):
        label = label.strip()
        if not label:
            return jsonify({"error": "label cannot be empty"}), 400
    elif label == "__absent__":
        label = None

    if port not in (None, "", "__absent__"):
        try:
            port = int(port)
        except (TypeError, ValueError):
            return jsonify({"error": "port must be a number"}), 400
        if not (1024 <= port <= 65535):
            return jsonify({"error": "port must be between 1024 and 65535"}), 400
        in_use = [m for m, cfg in server_module.MACHINES.items()
                 if m != machine and runtime_ports.get_port_for(m, cfg["port"]) == port]
        if in_use:
            return jsonify({"error": f"port {port} is already used by {in_use[0]}"}), 400
        runtime_ports.set_override(machine, port)
    else:
        port = None

    if kind == "__absent__":
        kind = None
    if color == "__absent__":
        color = None

    if machine_id != "__absent__":
        if machine_id is not None and machine_id != "":
            try:
                machine_id = int(machine_id)
            except (TypeError, ValueError):
                return jsonify({"error": "machine_id must be a number"}), 400
        else:
            machine_id = None
    else:
        machine_id = "__unset__"

    if ip_address != "__absent__":
        ip_address = ip_address.strip() if ip_address else None
    else:
        ip_address = "__unset__"

    photo_rel = None
    photo_file = request.files.get("photo") if hasattr(request, "files") else None
    if photo_file and photo_file.filename:
        ext = os.path.splitext(photo_file.filename)[1].lower()
        if ext not in ALLOWED_PHOTO_EXTS:
            return jsonify({"error": f"photo must be one of: {sorted(ALLOWED_PHOTO_EXTS)}"}), 400
        os.makedirs(MACHINES_DIR, exist_ok=True)
        # Same automatic background removal as Add Analyzer - see
        # photo_processing.py and its comment there.
        processed = photo_processing.remove_background(photo_file.read())
        with open(os.path.join(MACHINES_DIR, f"{machine}.png"), "wb") as f:
            f.write(processed)
        photo_rel = f"machines/{machine}.png"

    if (any(v is not None for v in (label, kind, color, photo_rel))
            or machine_id != "__unset__" or ip_address != "__unset__"):
        ok = pg_module.upsert_machine_config(machine, label=label, kind=kind, color=color,
                                             photo=photo_rel, machine_id=machine_id,
                                             ip_address=ip_address)
        if not ok:
            return jsonify({"error": "failed to save - clinic Postgres DB unreachable"}), 503

    meta = pg_module.get_machine_config(machine) or {}
    return jsonify({"ok": True, "label": meta.get("label"), "kind": meta.get("kind"),
                    "color": meta.get("color"), "photo": meta.get("photo"),
                    "port": runtime_ports.get_port_for(machine, server_module.MACHINES[machine]["port"]),
                    "machine_id": meta.get("machine_id"), "ip_address": meta.get("ip_address")})


def main():
    print("Labo Bridge Admin running at http://127.0.0.1:5050")
    # threaded=True: without it, Flask's dev server handles ONE request at a
    # time. With a machine actively streaming (Postgres writes on every
    # result) plus the frontend's 2s polling loop, single-threaded mode lets
    # requests queue up behind each other indefinitely under real load - a
    # config save could sit "pending" for a long time not because anything
    # is broken, but because it's stuck waiting for its turn.
    app.run(host="127.0.0.1", port=5050, debug=False, threaded=True)


if __name__ == "__main__":
    main()
