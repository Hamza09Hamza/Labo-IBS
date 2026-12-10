"""
Runtime source of truth for analyzer test mappings: Postgres.

Two tables in the `labo_bridge` schema:

  labo_bridge.mappings       one row per (machine, test_code, clinic target).
                             test_code is what the analyzer sends in results
                             (Selectra: the method name, e.g. "HDL BIOLABO").
                             A code can have several targets (match_all()).
  labo_bridge.machine_tests  one row per (machine, test_code) that carries an
                             order-side code: machine_code is what the bridge
                             sends to the analyzer in orders (Selectra: the
                             "Nom abrégé", e.g. "hdlb"), plus
                             preferred_for_orders for exams produced by more
                             than one method.

mappings.py is no longer edited at runtime. It is only:
  - the one-time seed: the first time this runs against a database, every
    mappings.py entry not already in labo_bridge.mappings is inserted
    (never overwriting a DB row), and
  - the fallback used if Postgres cannot be reached before any mapping
    was ever loaded in this process. Once loaded, the last good copy is
    kept in memory and used while Postgres is down.

Reads are cached and reloaded every CACHE_SECONDS, so edits made through
another process or pgAdmin take effect without a restart. Writes from this
process clear the cache immediately.
"""

from __future__ import annotations

import threading
import time

from . import mappings as file_mappings

CACHE_SECONDS = 10
SEED_MIGRATION = "mappings_db_source_of_truth_v1"


class MappingStoreUnavailable(RuntimeError):
    """The database could not be reached for a write."""


def _target_tuple(target: dict) -> tuple:
    return (
        target.get("param_id"),
        target.get("service_tarification_id"),
        target.get("service_tarification_name") or "",
        target.get("abbrev") or "",
        target.get("name") or "",
    )


from contextlib import contextmanager


@contextmanager
def _transaction(conn):
    """pg's shared connections run in autocommit; group one save atomically."""
    previous = conn.autocommit
    conn.autocommit = False
    try:
        with conn.cursor() as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.autocommit = previous


class PostgresBackend:
    """labo_bridge.mappings + labo_bridge.machine_tests via labo_bridge.pg."""

    SCHEMA_SQL = """
    CREATE SCHEMA IF NOT EXISTS labo_bridge;
    CREATE TABLE IF NOT EXISTS labo_bridge.mappings (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        machine TEXT NOT NULL,
        test_code TEXT NOT NULL,
        param_id INTEGER,
        service_tarification_id INTEGER,
        service_tarification_name TEXT,
        abbrev TEXT,
        name TEXT,
        updated_at TIMESTAMP NOT NULL DEFAULT now(),
        UNIQUE (machine, test_code, param_id, service_tarification_id)
    );
    ALTER TABLE labo_bridge.mappings ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'mappings.py';
    CREATE TABLE IF NOT EXISTS labo_bridge.machine_tests (
        machine TEXT NOT NULL,
        test_code TEXT NOT NULL,
        machine_code TEXT,
        preferred_for_orders BOOLEAN NOT NULL DEFAULT FALSE,
        source TEXT NOT NULL DEFAULT 'api',
        created_at TIMESTAMP NOT NULL DEFAULT now(),
        updated_at TIMESTAMP NOT NULL DEFAULT now(),
        PRIMARY KEY (machine, test_code)
    );
    CREATE UNIQUE INDEX IF NOT EXISTS machine_tests_machine_code_key
        ON labo_bridge.machine_tests (machine, machine_code)
        WHERE machine_code IS NOT NULL;
    CREATE TABLE IF NOT EXISTS labo_bridge.schema_migrations (
        name TEXT PRIMARY KEY,
        applied_at TIMESTAMP NOT NULL DEFAULT now()
    );
    """

    def __init__(self):
        self._schema_ready = False

    def _conn(self):
        from . import pg
        conn = pg._get_conn()
        if conn is None:
            return None
        if not self._schema_ready:
            self.ensure_schema(conn)
        return conn

    def ensure_schema(self, conn):
        with conn.cursor() as cur:
            cur.execute(self.SCHEMA_SQL)
            cur.execute("SELECT 1 FROM labo_bridge.schema_migrations WHERE name = %s",
                        (SEED_MIGRATION,))
            if cur.fetchone() is None:
                count = self._seed(cur, file_mappings.MAPS)
                cur.execute("INSERT INTO labo_bridge.schema_migrations (name) VALUES (%s)",
                            (SEED_MIGRATION,))
                print(f"[mappings] seeded {count} new row(s) from mappings.py into "
                      f"labo_bridge.mappings; the database is now the source of truth")
        self._schema_ready = True

    @staticmethod
    def _seed(cur, maps) -> int:
        """Insert mappings.py codes the database has never had (all targets)."""
        count = 0
        for machine, machine_map in maps.items():
            for code, targets in machine_map.items():
                cur.execute(
                    "SELECT 1 FROM labo_bridge.mappings WHERE machine = %s AND test_code = %s",
                    (machine, code),
                )
                if cur.fetchone() is not None:
                    continue
                for param_id, st_id, st_name, abbrev, name in targets:
                    cur.execute(
                        """
                        INSERT INTO labo_bridge.mappings
                            (machine, test_code, param_id, service_tarification_id,
                             service_tarification_name, abbrev, name, source)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,'mappings.py')
                        ON CONFLICT DO NOTHING
                        """,
                        (machine, code, param_id, st_id, st_name, abbrev, name),
                    )
                    count += cur.rowcount
        return count

    def load(self):
        conn = self._conn()
        if conn is None:
            return None
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT machine, test_code, param_id, service_tarification_id,
                       service_tarification_name, abbrev, name
                FROM labo_bridge.mappings ORDER BY id
                """
            )
            maps = {}
            for machine, code, *target in cur.fetchall():
                maps.setdefault(machine, {}).setdefault(code, []).append(tuple(target))
            cur.execute(
                """
                SELECT machine, test_code, machine_code, preferred_for_orders, source,
                       updated_at
                FROM labo_bridge.machine_tests
                """
            )
            tests = {}
            for machine, code, machine_code, preferred, source, updated_at in cur.fetchall():
                tests.setdefault(machine, {})[code] = {
                    "machine_code": machine_code,
                    "preferred_for_orders": bool(preferred),
                    "source": source,
                    "updated_at": updated_at.isoformat() if updated_at else None,
                }
        return maps, tests

    def save(self, machine, code, targets, machine_test, source):
        conn = self._conn()
        if conn is None:
            raise MappingStoreUnavailable("Postgres is unreachable; mapping not saved")
        with _transaction(conn) as cur:
                if targets is not None:
                    cur.execute(
                        "DELETE FROM labo_bridge.mappings WHERE machine = %s AND test_code = %s",
                        (machine, code),
                    )
                    for target in targets:
                        cur.execute(
                            """
                            INSERT INTO labo_bridge.mappings
                                (machine, test_code, param_id, service_tarification_id,
                                 service_tarification_name, abbrev, name, source)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                            """,
                            (machine, code, *_target_tuple(target), source),
                        )
                if machine_test is not None:
                    if machine_test.get("machine_code") is None:
                        cur.execute(
                            "DELETE FROM labo_bridge.machine_tests WHERE machine = %s AND test_code = %s",
                            (machine, code),
                        )
                    else:
                        cur.execute(
                            """
                            INSERT INTO labo_bridge.machine_tests
                                (machine, test_code, machine_code, preferred_for_orders, source)
                            VALUES (%s,%s,%s,%s,%s)
                            ON CONFLICT (machine, test_code) DO UPDATE SET
                                machine_code = EXCLUDED.machine_code,
                                preferred_for_orders = EXCLUDED.preferred_for_orders,
                                source = EXCLUDED.source,
                                updated_at = now()
                            """,
                            (machine, code, machine_test["machine_code"],
                             bool(machine_test.get("preferred_for_orders")), source),
                        )
                if targets:
                    # Mapped now, so no longer waiting in the Pending tab.
                    cur.execute(
                        "DELETE FROM labo_bridge.pending_params WHERE machine = %s AND test_code = %s",
                        (machine, code),
                    )

    def delete(self, machine, code) -> bool:
        conn = self._conn()
        if conn is None:
            raise MappingStoreUnavailable("Postgres is unreachable; mapping not deleted")
        with _transaction(conn) as cur:
                cur.execute("DELETE FROM labo_bridge.mappings WHERE machine = %s AND test_code = %s",
                            (machine, code))
                removed = cur.rowcount
                cur.execute("DELETE FROM labo_bridge.machine_tests WHERE machine = %s AND test_code = %s",
                            (machine, code))
                removed += cur.rowcount
        return removed > 0


class MemoryBackend:
    """In-process backend for tests; same behaviour as PostgresBackend."""

    def __init__(self, seed=None):
        self.maps = {m: {c: list(t) for c, t in codes.items()} for m, codes in (seed or {}).items()}
        self.tests = {}
        self.available = True

    def load(self):
        if not self.available:
            return None
        return ({m: {c: list(t) for c, t in codes.items()} for m, codes in self.maps.items()},
                {m: {c: dict(v) for c, v in codes.items()} for m, codes in self.tests.items()})

    def save(self, machine, code, targets, machine_test, source):
        if not self.available:
            raise MappingStoreUnavailable("backend unavailable")
        if targets is not None:
            if targets:
                self.maps.setdefault(machine, {})[code] = [_target_tuple(t) for t in targets]
            else:
                self.maps.get(machine, {}).pop(code, None)
        if machine_test is not None:
            if machine_test.get("machine_code") is None:
                self.tests.get(machine, {}).pop(code, None)
            else:
                self.tests.setdefault(machine, {})[code] = {
                    "machine_code": machine_test["machine_code"],
                    "preferred_for_orders": bool(machine_test.get("preferred_for_orders")),
                    "source": source,
                    "updated_at": None,
                }

    def delete(self, machine, code) -> bool:
        if not self.available:
            raise MappingStoreUnavailable("backend unavailable")
        found = self.maps.get(machine, {}).pop(code, None) is not None
        found = (self.tests.get(machine, {}).pop(code, None) is not None) or found
        return found


_lock = threading.RLock()
_backend = PostgresBackend()
_cache = None          # (maps, tests)
_cache_loaded_at = 0.0
_cache_origin = "none"  # "database" | "mappings.py fallback" | "stale database copy"


def set_backend(backend) -> None:
    """Swap the storage backend (tests use MemoryBackend)."""
    global _backend
    with _lock:
        _backend = backend
        invalidate()


def invalidate() -> None:
    global _cache_loaded_at
    with _lock:
        _cache_loaded_at = 0.0


def _snapshot():
    global _cache, _cache_loaded_at, _cache_origin
    with _lock:
        if _cache is not None and time.monotonic() - _cache_loaded_at < CACHE_SECONDS:
            return _cache
        try:
            loaded = _backend.load()
        except Exception as exc:
            print(f"[mappings] WARNING: could not load mappings from the database: {exc}")
            loaded = None
        if loaded is not None:
            _cache, _cache_origin = loaded, "database"
        elif _cache is not None:
            _cache_origin = "stale database copy" if _cache_origin != "mappings.py fallback" else _cache_origin
        else:
            _cache = ({m: dict(c) for m, c in file_mappings.MAPS.items()}, {})
            _cache_origin = "mappings.py fallback"
        _cache_loaded_at = time.monotonic()
        return _cache


def origin() -> str:
    _snapshot()
    return _cache_origin


def get_maps() -> dict:
    """{machine: {test_code: [(param_id, st_id, st_name, abbrev, name), ...]}}"""
    return _snapshot()[0]


def get_machine_tests(machine: str) -> dict:
    """{test_code: {machine_code, preferred_for_orders, source, updated_at}}"""
    return _snapshot()[1].get(machine, {})


def save(machine, code, targets=None, machine_test=None, source="api") -> None:
    """Create/replace one code.

    targets: list of target dicts replacing the code's targets ([] removes
    them), or None to leave them untouched. machine_test: {machine_code,
    preferred_for_orders} to set the order-side code ({machine_code: None}
    removes it), or None to leave it untouched.
    """
    with _lock:
        _backend.save(machine, code, targets, machine_test, source)
        invalidate()


def delete(machine, code) -> bool:
    with _lock:
        found = _backend.delete(machine, code)
        invalidate()
        return found
