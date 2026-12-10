"""
Admin UI's mapping editor: now a thin layer over labo_bridge.mapping_store.

Mappings used to be written into labo_bridge/mappings.py by rewriting one
line of that Python file at a time (with a Postgres mirror for pgAdmin).
The database is now the source of truth, so this module no longer touches
any source file - the same reasons machine_config moved to Postgres: a live
file rewrite can hang on Windows file locks, conflicts with `git pull` on the
server, and can leave invalid syntax behind.

Function names and signatures are unchanged so admin/app.py keeps working.
"""

from .. import mapping_store


def list_machines():
    """Every machine with mappings, plus every configured machine - all editable."""
    from .. import server
    machines = set(mapping_store.get_maps()) | set(server.MACHINES)
    return {machine: True for machine in sorted(machines)}


def add_machine_map(machine: str) -> None:
    """New machines start with no mappings; nothing to create any more."""
    return None


def upsert_entry(machine: str, code: str, targets: list, source: str = "admin",
                 machine_test: dict | None = None) -> None:
    """Replace one code's full target list (at least one target).

    machine_test: {machine_code, preferred_for_orders} for the order side
    ({machine_code: None} removes it), or None to leave it untouched.
    """
    if not targets and not (machine_test or {}).get("machine_code"):
        raise ValueError("pick a clinic parameter or exam, or give a Nom abrégé")
    mapping_store.save(machine, code, targets=targets, machine_test=machine_test, source=source)


def delete_entry(machine: str, code: str) -> bool:
    """Remove one code entirely. Returns False if it wasn't found."""
    return mapping_store.delete(machine, code)
