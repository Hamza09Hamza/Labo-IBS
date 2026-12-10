"""Flask API and static UI for controlled analyzer order downloads."""

from __future__ import annotations

import os
import hmac
import random
import re
from datetime import date, timedelta

from flask import Flask, jsonify, request, send_from_directory

from labo_bridge import mapping_store, pg
from cyanvision_worklist.programs import CRE_DSP8_TRIAL_SEQUENCE, WORKLIST_PROGRAM_IDS

from .protocol import KNOWN_SHORT_CODES, build_order_records, test_abbreviation


STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
SAFE_VALUE = re.compile(r"^[^|\\^&\r\n]+$")
ASSAY_SUGGESTIONS = [
    "Uree uv sl", "Cholesterol", "SGOT", "SGPT", "Phosphatase Alc",
    "Phosphatase ALP", "Creatinine", "GGT", "Glucose pap sl", "Acide Urique",
    "CAL elitech", "Calcium", "Phosphore", "Triglycerides", "Cholesterol HDL",
    "LDH-L SL", "Proteines U", "CRP IP V3", "CRP IP v3", "BILI TOTAL BIO",
    "BILI DIRECT BIO", "CK NAK", "CK-NAC", "Proteine totale", "Albumine",
]

# Some clinic targets have more than one historical/inbound method label.
# When those aliases would produce different analyzer codes, use the method
# confirmed for order download instead of relying on dictionary order.
PREFERRED_ORDER_METHODS = {
    "selectra": {
        (None, 481): "Phosphatase ALP",
        (99736, 366): "CALCUIM",
    },
}

# Non-clinical placeholder demographics, used to auto-fill any field the
# operator leaves blank when staging a bench order. Only sample_id has to
# match what's typed/scanned on the Selectra; everything else here is
# throwaway test data, not real patient information.
_RANDOM_FAMILY_NAMES = [
    "BENCHOR", "TESTIER", "DEMOUX", "SAMPLARD", "VERIFONT", "STAGEAU",
    "TRIALCOT", "MOCKAIN", "PROBEDOU", "CHECKARD",
]
_RANDOM_GIVEN_NAMES = [
    "ALEX", "SASHA", "TAYLOR", "MORGAN", "JULES", "ROBIN", "CASEY",
    "REMY", "LEO", "NOA",
]


# Set by create_app() to the active BenchStore so the module-level order
# validation helpers below (which run outside the request/app closure) can
# resolve operator-maintained test-name aliases alongside the hardcoded,
# field-confirmed KNOWN_SHORT_CODES table.
_alias_store_ref = {"store": None}


def _custom_aliases():
    store = _alias_store_ref["store"]
    if not store:
        return {}
    return {row["alias"]: row["target_code"] for row in store.list_test_aliases()}


def _registered_tests():
    """Selectra tests added after KNOWN_SHORT_CODES: {name: Nom abrégé}."""
    return {
        name: test["machine_code"]
        for name, test in mapping_store.get_machine_tests("selectra").items()
        if test["machine_code"]
    }


def _test_abbreviation(value):
    return test_abbreviation(
        value, extra_aliases=_custom_aliases(), registered_tests=_registered_tests(),
    )


def _canonical_target_codes():
    """Unique wire codes an alias is allowed to point at, grouped by label."""
    by_code = {}
    for label, code in KNOWN_SHORT_CODES.items():
        by_code.setdefault(code, label)
    for label, code in _registered_tests().items():
        by_code.setdefault(code, label)
    return sorted(
        ({"code": code, "label": label} for code, label in by_code.items()),
        key=lambda item: item["label"].casefold(),
    )


def _random_patient_id():
    return f"BENCH-{random.randint(100000, 999999)}"


def _random_birth_date():
    start = date(1945, 1, 1)
    end = date(2015, 12, 31)
    span_days = (end - start).days
    return (start + timedelta(days=random.randint(0, span_days))).isoformat()


def _random_sex():
    return random.choice(["M", "F"])


def _random_test():
    return random.choice(ASSAY_SUGGESTIONS)


def _validate_text(name, value, required=True, maximum=80):
    value = str(value or "").strip()
    if required and not value:
        raise ValueError(f"{name} is required")
    if maximum is not None and len(value) > maximum:
        raise ValueError(f"{name} must be {maximum} characters or fewer")
    if value and not SAFE_VALUE.fullmatch(value):
        raise ValueError(f"{name} contains a reserved protocol delimiter")
    return value


def _validated_order(body):
    # Only sample_id is required from the operator. Every other field is
    # auto-filled with random non-clinical placeholder data when left blank,
    # so staging a controlled bench order doesn't require typing
    # demographics by hand each time.
    tests = body.get("tests") or []
    if isinstance(tests, str):
        tests = [part.strip() for part in tests.split(",") if part.strip()]
    tests = list(dict.fromkeys(_validate_text("test code", value, maximum=60) for value in tests))
    if not tests:
        tests = [_random_test()]
    if len(tests) > 40:
        raise ValueError("no more than 40 tests can be staged in one order")
    for test in tests:
        _test_abbreviation(test)
    birth_date = str(body.get("birth_date") or "").strip() or _random_birth_date()
    try:
        date.fromisoformat(birth_date)
    except ValueError:
        raise ValueError("birth date must use YYYY-MM-DD") from None
    sex = str(body.get("sex") or "").upper() or _random_sex()
    if sex not in {"M", "F", "U"}:
        raise ValueError("sex must be M, F, or U")
    sample_id = _validate_text("sample ID", body.get("sample_id"), maximum=None)
    family_name = str(body.get("family_name") or "").strip() or random.choice(_RANDOM_FAMILY_NAMES)
    given_name = str(body.get("given_name") or "").strip() or random.choice(_RANDOM_GIVEN_NAMES)
    return {
        "sample_id": sample_id,
        "patient_id": _validate_text(
            "patient ID", body.get("patient_id") or _random_patient_id(), maximum=64
        ),
        "family_name": _validate_text("family name", family_name, maximum=80),
        "given_name": _validate_text("given name", given_name, maximum=80),
        "birth_date": birth_date,
        "sex": sex,
        "specimen_type": _validate_text("specimen type", body.get("specimen_type") or "SERUM", maximum=32),
        "tests": tests,
    }


def _require_ascii(order, analyzer):
    values = []
    for value in order.values():
        values.extend(value if isinstance(value, list) else [value])
    if any(
        any(ord(character) < 32 or ord(character) > 126 for character in str(value or ""))
        for value in values
    ):
        raise ValueError(f"{analyzer} fields must use printable ASCII characters")


def _optional_positive_id(field, value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a positive integer") from None
    if parsed <= 0 or str(value).strip() != str(parsed):
        raise ValueError(f"{field} must be a positive integer")
    return parsed


def _resolve_machine_test(machine, requested):
    """Reverse a clinic target into one exact curated analyzer method."""
    if not isinstance(requested, dict):
        raise ValueError(
            f"{machine} test must contain param_id and/or service_tarification_id"
        )
    param_id = _optional_positive_id("param_id", requested.get("param_id"))
    service_id = _optional_positive_id(
        "service_tarification_id", requested.get("service_tarification_id"),
    )
    if param_id is None and service_id is None:
        raise ValueError("each test must contain param_id and/or service_tarification_id")

    candidates = []
    for method, targets in mapping_store.get_maps().get(machine, {}).items():
        for target_param, target_service, *_ in targets:
            if param_id is not None and target_param != param_id:
                continue
            if service_id is not None and target_service != service_id:
                continue
            wire_code = _test_abbreviation(method) if machine == "selectra" else method
            candidates.append({
                "machine_test": method,
                "machine_code": wire_code,
                "param_id": target_param,
                "service_tarification_id": target_service,
            })

    if not candidates:
        raise ValueError(
            f"no curated {machine} mapping for param_id={param_id}, "
            f"service_tarification_id={service_id}"
        )

    target_pairs = {
        (candidate["param_id"], candidate["service_tarification_id"])
        for candidate in candidates
    }
    if len(target_pairs) == 1:
        target_pair = next(iter(target_pairs))
        preferred = PREFERRED_ORDER_METHODS.get(machine, {}).get(target_pair)
        if machine == "selectra" and not preferred:
            preferred = _registered_preferred_method(target_pair, candidates)
        if preferred:
            candidates = [
                candidate for candidate in candidates
                if candidate["machine_test"] == preferred
            ]

    # Multiple labels that generate the same wire code are harmless aliases.
    by_wire_code = {}
    for candidate in candidates:
        by_wire_code.setdefault(candidate["machine_code"], candidate)
    if len(by_wire_code) != 1:
        choices = ", ".join(sorted(by_wire_code))
        raise ValueError(
            f"ambiguous {machine} mapping for param_id={param_id}, "
            f"service_tarification_id={service_id}; matching machine codes: {choices}. "
            "Send both identifiers or correct the curated mapping."
        )
    return next(iter(by_wire_code.values()))


def _registered_preferred_method(target_pair, candidates):
    """A registered test flagged preferred_for_orders wins an ambiguous target.

    Example: "Cholesterol HDL" (HDL) and a newly created "HDL BIOLABO" (hdlb)
    can both map to clinic exam 374. Orders for 374 must pick exactly one.
    """
    names = {candidate["machine_test"] for candidate in candidates}
    preferred = [
        name for name, test in mapping_store.get_machine_tests("selectra").items()
        if test["preferred_for_orders"] and name in names
    ]
    return preferred[0] if len(preferred) == 1 else None


# ASTM/LIS2-A delimiters (field |, repeat \, component ^, escape &) would
# corrupt the order message if they appeared in a test name or code. This is
# the one check even pass-through data cannot skip: the frame itself breaks.
_ASTM_DELIMITERS = set("|\\^&")
_MACHINE_KEY = re.compile(r"^[a-z][a-z0-9_]*$")


class UnknownMachine(LookupError):
    pass


class MappingConflict(LookupError):
    pass


def _check_no_delimiters(label, value):
    if any(ch in _ASTM_DELIMITERS for ch in value) or "\r" in value or "\n" in value:
        raise ValueError(f"{label} must not contain | \\ ^ & or line breaks")
    return value


def _validate_machine(machine):
    from labo_bridge import server as bridge_server
    machine = str(machine or "").strip()
    known = set(mapping_store.get_maps()) | set(bridge_server.MACHINES)
    if not _MACHINE_KEY.match(machine) or machine not in known:
        raise UnknownMachine(f"unknown machine {machine!r}; known: {', '.join(sorted(known))}")
    return machine


def _validate_test_code(value):
    code = str(value or "").strip()
    if not code:
        raise ValueError("test code is required")
    if len(code) > 120:
        raise ValueError("test code must be 120 characters or fewer")
    return _check_no_delimiters("test code", code)


def _validate_target(value, index):
    if not isinstance(value, dict):
        raise ValueError(f"targets[{index}] must be an object")
    param_id = _optional_positive_id(f"targets[{index}].param_id", value.get("param_id"))
    service_id = _optional_positive_id(
        f"targets[{index}].service_tarification_id", value.get("service_tarification_id"),
    )
    if param_id is None and service_id is None:
        raise ValueError(f"targets[{index}] needs param_id and/or service_tarification_id")
    st_name = str(value.get("service_tarification_name") or "").strip()[:200]
    return {
        "param_id": param_id,
        "service_tarification_id": service_id,
        "service_tarification_name": st_name,
        "abbrev": str(value.get("abbrev") or "").strip()[:60],
        "name": str(value.get("name") or st_name).strip()[:200],
    }


def _validate_machine_code(machine, code, machine_code):
    machine_code = str(machine_code or "").strip()
    if not machine_code:
        raise ValueError("machine_code must not be empty (use null to remove it)")
    _check_no_delimiters("machine_code", machine_code)
    if machine == "selectra":
        if len(machine_code) > 4 or not machine_code.isascii():
            raise ValueError(
                "Selectra machine_code is the 'Nom abrégé': 1 to 4 ASCII characters, case-sensitive"
            )
        if code in KNOWN_SHORT_CODES:
            raise MappingConflict(
                f"{code!r} is a confirmed built-in Selectra test ({KNOWN_SHORT_CODES[code]!r}); "
                "its order code cannot be changed"
            )
        if machine_code in set(KNOWN_SHORT_CODES.values()):
            raise MappingConflict(f"code {machine_code!r} already belongs to a built-in Selectra test")
        if code in _custom_aliases():
            raise MappingConflict(f"{code!r} is already an alias; remove the alias first")
    for other, test in mapping_store.get_machine_tests(machine).items():
        if test["machine_code"] == machine_code and other != code:
            raise MappingConflict(f"machine_code {machine_code!r} is already used by {other!r}")
    return machine_code


def _mapping_view(machine, code):
    targets = mapping_store.get_maps().get(machine, {}).get(code, [])
    test = mapping_store.get_machine_tests(machine).get(code)
    builtin_code = KNOWN_SHORT_CODES.get(code) if machine == "selectra" else None
    if not targets and not test and not builtin_code:
        return None
    return {
        "machine": machine,
        "code": code,
        "targets": [
            {"param_id": t[0], "service_tarification_id": t[1],
             "service_tarification_name": t[2], "abbrev": t[3], "name": t[4]}
            for t in targets
        ],
        "machine_code": test["machine_code"] if test else builtin_code,
        "machine_code_builtin": bool(builtin_code) and not test,
        "preferred_for_orders": bool(test and test["preferred_for_orders"]),
        "source": test["source"] if test else None,
    }


def _list_mapping_views(machine):
    codes = set(mapping_store.get_maps().get(machine, {}))
    codes |= set(mapping_store.get_machine_tests(machine))
    if machine == "selectra":
        codes |= set(KNOWN_SHORT_CODES)
    views = (_mapping_view(machine, code) for code in sorted(codes, key=str.casefold))
    return [view for view in views if view]


def _save_mapping(store, machine, code, body, source, partial):
    """Create or update one mapping from an API body.

    body keys (all optional on PATCH, PUT replaces what it names):
      targets: [{param_id, service_tarification_id, service_tarification_name,
                 abbrev, name}]   where results for this code are filed
      machine_code: str | null    code sent to the analyzer in orders
      preferred_for_orders: bool  pick this code when an exam has several
    """
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    machine = _validate_machine(machine)
    code = _validate_test_code(code)
    existing = _mapping_view(machine, code)

    targets = None
    if "targets" in body:
        if not isinstance(body["targets"], list):
            raise ValueError("targets must be a list")
        targets = [_validate_target(t, i) for i, t in enumerate(body["targets"])]
    elif not partial:
        targets = []

    machine_test = None
    if "machine_code" in body or "preferred_for_orders" in body:
        if "machine_code" in body:
            raw_code = body["machine_code"]
        else:
            raw_code = existing["machine_code"] if existing and not existing["machine_code_builtin"] else None
        if raw_code is None:
            machine_test = {"machine_code": None}
        else:
            machine_test = {
                "machine_code": _validate_machine_code(machine, code, raw_code),
                "preferred_for_orders": body.get(
                    "preferred_for_orders",
                    bool(existing and existing["preferred_for_orders"]),
                ) is True,
            }
    elif not partial and existing and existing["source"] is not None:
        machine_test = {"machine_code": None}

    if targets is None and machine_test is None:
        raise ValueError("nothing to change: send targets and/or machine_code")

    mapping_store.save(machine, code, targets=targets, machine_test=machine_test, source=source)
    saved = _mapping_view(machine, code)
    if store:
        store.add_event(
            "api" if source == "api" else "local", "mapping_saved", None,
            f"{machine} mapping {code!r} saved via {source}: "
            f"order code {saved['machine_code'] if saved else None!r}, "
            f"{len(saved['targets']) if saved else 0} clinic target(s)",
        )
    return saved


class SelectraTestsRejected(ValueError):
    def __init__(self, message, rejected_tests):
        super().__init__(message)
        self.rejected_tests = rejected_tests


def _rejected_selectra_test(index, value, error):
    requested = value if isinstance(value, (dict, str, int, float, bool)) or value is None else str(value)
    return {
        "index": index,
        "requested": requested,
        "reason": str(error),
    }


def _resolve_selectra_tests(values):
    if not isinstance(values, list) or not values:
        raise ValueError("Selectra tests must be a non-empty JSON array")
    resolved = []
    rejected = []
    machine_codes = set()
    for index, value in enumerate(values):
        try:
            if isinstance(value, dict):
                item = _resolve_machine_test("selectra", value)
            else:
                # Backward compatibility for the local bench and existing clients.
                method = _validate_text("Selectra test", value, maximum=60)
                item = {
                    "machine_test": method,
                    "machine_code": _test_abbreviation(method),
                    "param_id": None,
                    "service_tarification_id": None,
                }
            if item["machine_code"] in machine_codes:
                continue
            if len(resolved) >= 40:
                raise ValueError("no more than 40 Selectra tests can be staged")
            resolved.append(item)
            machine_codes.add(item["machine_code"])
        except ValueError as exc:
            rejected.append(_rejected_selectra_test(index, value, exc))
    if not resolved:
        detail = rejected[0]["reason"] if rejected else "no test details were supplied"
        raise SelectraTestsRejected(
            "none of the requested Selectra tests could be mapped; "
            f"order was not staged: {detail}",
            rejected,
        )
    return resolved, rejected


def _resolve_passthrough_tests(values):
    """Pass-through: never refuse a code because the bridge doesn't know it.

    Known names (built-in, registered, alias) are still translated to their
    Selectra code, so "HDL BIOLABO" and "hdlb" both send hdlb. Anything else
    is sent to the analyzer exactly as received and the Selectra decides.
    The only refusal is a value that would break the ASTM message itself.
    """
    if not isinstance(values, list) or not values:
        raise ValueError("tests must be a non-empty JSON array of codes")
    resolved, rejected, seen = [], [], set()
    for index, value in enumerate(values):
        raw = value.get("code") if isinstance(value, dict) else value
        try:
            if not isinstance(raw, (str, int)) or isinstance(raw, bool):
                raise ValueError("each test must be a code string (or {\"code\": ...})")
            code = _check_no_delimiters("test code", str(raw).strip())
            if not code:
                raise ValueError("test code is empty")
            if not code.isascii():
                raise ValueError("test code must be ASCII")
            try:
                wire = _test_abbreviation(code)
                recognized = True
            except ValueError:
                wire, recognized = code, False
            if wire in seen:
                continue
            if len(resolved) >= 40:
                raise ValueError("no more than 40 Selectra tests can be staged")
            seen.add(wire)
            resolved.append({
                "machine_test": wire, "machine_code": wire, "requested": code,
                "recognized": recognized, "param_id": None, "service_tarification_id": None,
            })
        except ValueError as exc:
            rejected.append(_rejected_selectra_test(index, value, exc))
    if not resolved:
        detail = rejected[0]["reason"] if rejected else "no test codes were supplied"
        raise SelectraTestsRejected(f"no usable test code; order was not staged: {detail}", rejected)
    return resolved, rejected


def _validated_selectra_api_order(body, resolve_tests=None):
    resolve_tests = resolve_tests or _resolve_selectra_tests
    resolved_tests, rejected_tests = resolve_tests(body.get("tests"))
    tests = [item["machine_test"] for item in resolved_tests]
    birth_date = str(body.get("birth_date") or "").strip()
    try:
        date.fromisoformat(birth_date)
    except ValueError:
        raise ValueError("Selectra birth date must use YYYY-MM-DD") from None
    sex = str(body.get("sex") or "").strip().upper()
    if sex not in {"M", "F", "U"}:
        raise ValueError("Selectra sex must be M, F, or U")
    order = {
        # Do not impose the manual's historical 12-character O-3 limit at
        # the bridge boundary. Store and match the exact value Selectra sends
        # in Q-2; never truncate an identifier or guess a prefix match.
        "sample_id": _validate_text("Selectra sample ID", body.get("sample_id"), maximum=None),
        "patient_id": _validate_text("Selectra patient ID", body.get("patient_id"), maximum=64),
        "family_name": _validate_text("Selectra family name", body.get("family_name"), maximum=80),
        "given_name": _validate_text("Selectra given name", body.get("given_name"), maximum=80),
        "birth_date": birth_date,
        "sex": sex,
        "specimen_type": _validate_text(
            "Selectra specimen type", body.get("specimen_type"), required=False, maximum=32,
        ),
        "outbound_specimen_type": _validate_text(
            "Selectra specimen type", body.get("specimen_type"), required=False, maximum=32,
        ),
        "ordering_physician": _validate_text(
            "Selectra ordering physician", body.get("ordering_physician"),
            required=False, maximum=20,
        ),
        "comment": _validate_text(
            "Selectra comment", body.get("comment"), required=False, maximum=100,
        ),
        "tests": tests,
        "external_order_id": _validate_text(
            "external order ID", body.get("external_order_id"), required=False, maximum=100,
        ) or None,
    }
    patient_name = " ".join((order["family_name"], order["given_name"]))
    if len(patient_name) > 20:
        raise ValueError("Selectra family name plus given name must be 20 characters or fewer")
    _require_ascii(order, "Selectra")
    return order, resolved_tests, rejected_tests


def _validated_cyanvision_order(body):
    for value in (
        body.get("sample_id"), body.get("given_name"), body.get("family_name"),
        body.get("test_code"),
    ):
        if "~" in str(value or ""):
            raise ValueError("CYANVision values cannot contain HL7 delimiters")
    sample_id = _validate_text("CYANVision sample ID", body.get("sample_id"), maximum=20)
    birth_date = str(body.get("birth_date") or "").strip()
    if not birth_date:
        raise ValueError("CYANVision birth date is required")
    try:
        date.fromisoformat(birth_date)
    except ValueError:
        raise ValueError("CYANVision birth date must use YYYY-MM-DD") from None
    sex = str(body.get("sex") or "").strip().upper()
    if sex not in {"M", "F"}:
        raise ValueError("CYANVision sex must be M or F")
    order = {
        "sample_id": sample_id,
        "given_name": _validate_text(
            "CYANVision given name", body.get("given_name"), maximum=80,
        ),
        "family_name": _validate_text(
            "CYANVision family name", body.get("family_name"), maximum=80,
        ),
        "birth_date": birth_date,
        "sex": sex,
        "test_code": _validate_text(
            "CYANVision result code", body.get("test_code"), maximum=60,
        ),
        "dsp7": _validate_text(
            "CYANVision DSP.7", body.get("dsp7"), required=False, maximum=10,
        ) or "1",
    }
    if any(
        any(ord(character) < 32 or ord(character) > 126 for character in str(value))
        for value in order.values()
    ):
        raise ValueError("CYANVision fields must use printable ASCII characters for this protocol")
    return order


def _validated_cyanvision_api_order(body):
    order = _validated_cyanvision_order(body)
    order["external_order_id"] = _validate_text(
        "external order ID", body.get("external_order_id"), required=False, maximum=100,
    ) or None
    return order


def _cyanvision_test_options():
    """CYANVision result codes with a field-observed outbound ProgramID."""
    choices = {
        code: {
            "code": code,
            "program_id": program_id,
            "name": code,
            "observed": True,
            "mapped": False,
            "last_seen": None,
        }
        for code, program_id in WORKLIST_PROGRAM_IDS.items()
    }
    for code, targets in mapping_store.get_maps().get("cyanvision", {}).items():
        if code not in choices:
            continue
        primary = targets[0]
        choices[code]["name"] = primary[4] or primary[3] or primary[2] or code
        choices[code]["mapped"] = True
    for row in pg.list_observed_test_codes("cyanvision"):
        code = str(row.get("code") or "").strip()
        if code not in choices:
            continue
        entry = choices[code]
        entry["observed"] = True
        entry["last_seen"] = row.get("last_seen")
        if entry["name"] == code and row.get("display_name"):
            entry["name"] = row["display_name"]
    return sorted(choices.values(), key=lambda item: item["code"].casefold())


def _cyanvision_cre_trial_order(candidate):
    return {
        "sample_id": candidate["sample_id"],
        "given_name": candidate.get("given_name", "TRIAL"),
        "family_name": candidate.get("family_name", candidate["label"]),
        "birth_date": candidate.get("birth_date", "1980-01-01"),
        "sex": candidate.get("sex", "M"),
        "test_code": candidate["test_code"],
        "external_order_id": f"CYAN-CRE-TRIAL-{candidate['sequence']:02d}",
    }


def _ready_cyanvision_trial_sample_ids(store):
    return {
        order["sample_id"] for order in store.list_ready_cyanvision_orders()
        if order.get("source") == "trial"
    }


def _cyanvision_cre_trial_status(store, cyanvision_service):
    entries = []
    for candidate in CRE_DSP8_TRIAL_SEQUENCE:
        saved = store.get_cyanvision_order(candidate["sample_id"])
        order = _cyanvision_cre_trial_order(candidate)
        entries.append({
            **candidate,
            "patient_name": f"{order['given_name']} {order['family_name']}",
            "status": saved["status"] if saved else "not_staged",
            "ready": bool(saved and saved["ready"]),
            "query_count": saved["query_count"] if saved else 0,
        })
    current = next((entry for entry in entries if entry["ready"]), None)
    service_status = cyanvision_service.status()
    return {
        "entries": entries,
        "current": current,
        "ready_count": sum(1 for entry in entries if entry["ready"]),
        "pending_ack": service_status["pending_ack"],
        "auto_advance": store.cyanvision_cre_trial_auto_advance_enabled(),
    }


def create_app(store, service, cyanvision_service=None, order_api_token=None):
    app = Flask(__name__, static_folder=None)
    _alias_store_ref["store"] = store
    configured_order_api_token = (
        order_api_token if order_api_token is not None
        else os.environ.get("LABO_ORDER_API_TOKEN", "").strip()
    )

    @app.before_request
    def protect_order_api():
        if not request.path.startswith("/api/v1/"):
            return None
        if not configured_order_api_token:
            return jsonify({
                "error": "order API is disabled; configure LABO_ORDER_API_TOKEN"
            }), 503
        supplied = request.headers.get("X-API-TOKEN", "")
        if not hmac.compare_digest(supplied, configured_order_api_token):
            return jsonify({"error": "invalid or missing X-API-TOKEN"}), 401
        return None

    @app.after_request
    def no_cache(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/")
    def index():
        return send_from_directory(STATIC_DIR, "index.html")

    @app.route("/<path:filename>")
    def static_file(filename):
        return send_from_directory(STATIC_DIR, filename)

    @app.get("/api/status")
    def status():
        cyanvision = cyanvision_service.status() if cyanvision_service else None
        active_orders = [
            order for order in store.list_orders()
            if order.get("status") != "cancelled"
        ]
        return jsonify({
            **service.status(),
            "orders": len(active_orders),
            "api_armed_orders": len([
                order for order in active_orders
                if order.get("source") == "api" and order.get("ready")
            ]),
            "api_auto_arm": store.selectra_auto_arm_enabled(),
            "selectra_outbound_fields": store.selectra_outbound_fields(),
            "cyanvision": cyanvision,
        })

    @app.get("/api/cyanvision/worklist")
    def cyanvision_worklist_status():
        if not cyanvision_service:
            # The standalone Selectra bench uses the same static page without
            # installing a CYANVision listener. Let that UI hide this panel
            # instead of aborting all of its polling during initialization.
            return jsonify({"available": False})
        status_value = cyanvision_service.status()
        preview = cyanvision_service.preview(status_value["order"]) if status_value["order"] else []
        return jsonify({"available": True, **status_value, "response_preview": preview})

    @app.get("/api/cyanvision/tests")
    def cyanvision_tests():
        if not cyanvision_service:
            return jsonify({"available": False, "tests": []})
        return jsonify({"available": True, "tests": _cyanvision_test_options()})

    @app.post("/api/cyanvision/worklist")
    def stage_cyanvision_worklist():
        if not cyanvision_service:
            return jsonify({"error": "CYANVision worklist service is unavailable"}), 503
        body = request.get_json(silent=True) or {}
        if body.get("confirmation") != "ARM CYANVISION WORKLIST":
            return jsonify({"error": "explicit ARM CYANVISION WORKLIST confirmation is required"}), 400
        leftover_trial = _ready_cyanvision_trial_sample_ids(store)
        if leftover_trial:
            return jsonify({
                "error": (
                    "a CYANVision CRE trial run is still queued ("
                    + ", ".join(sorted(leftover_trial))
                    + "); clear it with DELETE /api/cyanvision/cre-trials before staging a real order"
                )
            }), 409
        try:
            order = _validated_cyanvision_order(body)
            allowed_codes = {item["code"] for item in _cyanvision_test_options()}
            if order["test_code"] not in allowed_codes:
                raise ValueError(
                    "Select a CYANVision test with a field-observed outbound Program ID"
                )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        status_value = cyanvision_service.stage_and_arm(order)
        return jsonify({
            "ok": True,
            **status_value,
            "response_preview": cyanvision_service.preview(order),
        }), 201

    @app.post("/api/cyanvision/worklist/batch")
    def stage_cyanvision_worklist_batch():
        """Stage several orders at once so CY014's own DSR/ACK continuation
        loop delivers all of them in a single Load-from-LIS download, instead
        of the operator re-pressing it once per sample. Bypasses the
        service's single-slot stage_and_arm (which can only hold one order)
        and writes straight to the ready queue, the same mechanism the
        authenticated order API and the CRE trial batch already use.
        """
        if not cyanvision_service:
            return jsonify({"error": "CYANVision worklist service is unavailable"}), 503
        body = request.get_json(silent=True) or {}
        if body.get("confirmation") != "ARM CYANVISION WORKLIST":
            return jsonify({"error": "explicit ARM CYANVISION WORKLIST confirmation is required"}), 400
        if cyanvision_service.status()["pending_ack"]:
            return jsonify({
                "error": "wait for the current CYANVision connection to close before staging a batch"
            }), 409
        leftover_trial = _ready_cyanvision_trial_sample_ids(store)
        if leftover_trial:
            return jsonify({
                "error": (
                    "a CYANVision CRE trial run is still queued ("
                    + ", ".join(sorted(leftover_trial))
                    + "); clear it with DELETE /api/cyanvision/cre-trials before staging a batch"
                )
            }), 409
        raw_orders = body.get("orders")
        if not isinstance(raw_orders, list) or not raw_orders:
            return jsonify({"error": "'orders' must be a non-empty list"}), 400
        allowed_codes = {item["code"] for item in _cyanvision_test_options()}
        staged = []
        try:
            for raw_order in raw_orders:
                if not isinstance(raw_order, dict):
                    raise ValueError("each item in 'orders' must be an object")
                order = _validated_cyanvision_order(raw_order)
                if order["test_code"] not in allowed_codes:
                    raise ValueError(
                        f"'{order['test_code']}' has no confirmed outbound program name "
                        f"(sample {order['sample_id']})"
                    )
                staged.append(order)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        sample_ids = [order["sample_id"] for order in staged]
        if len(set(sample_ids)) != len(sample_ids):
            return jsonify({"error": "duplicate sample_id within the batch"}), 400
        for order in staged:
            store.upsert_cyanvision_order(order, source="manual", ready=True)
        store.add_event(
            "local", "cyanvision_worklist_batch_staged", None,
            f"Staged {len(staged)} CYANVision worklist item(s) for one full-list download: "
            + ", ".join(f"{o['sample_id']}/{o['test_code']}" for o in staged),
        )
        return jsonify({
            "ok": True,
            "staged": len(staged),
            **cyanvision_service.status(),
        }), 201

    @app.delete("/api/cyanvision/worklist")
    def disarm_cyanvision_worklist():
        if not cyanvision_service:
            return jsonify({"error": "CYANVision worklist service is unavailable"}), 503
        return jsonify({"ok": True, **cyanvision_service.disarm()})

    @app.get("/api/cyanvision/cre-trials")
    def cyanvision_cre_trials():
        if not cyanvision_service:
            return jsonify({"available": False})
        return jsonify({
            "available": True,
            **_cyanvision_cre_trial_status(store, cyanvision_service),
        })

    @app.post("/api/cyanvision/cre-trials")
    def stage_cyanvision_cre_trials():
        if not cyanvision_service:
            return jsonify({"error": "CYANVision worklist service is unavailable"}), 503
        body = request.get_json(silent=True) or {}
        if body.get("confirmation") != "STAGE CYANVISION CRE TRIALS":
            return jsonify({
                "error": "explicit STAGE CYANVISION CRE TRIALS confirmation is required"
            }), 400
        if cyanvision_service.status()["pending_ack"]:
            return jsonify({
                "error": "wait for the current CYANVision connection to close before staging trials"
            }), 409
        trial_ids = {candidate["sample_id"] for candidate in CRE_DSP8_TRIAL_SEQUENCE}
        other_ready = [
            order for order in store.list_ready_cyanvision_orders()
            if order["sample_id"] not in trial_ids
        ]
        if other_ready:
            return jsonify({
                "error": "disarm or remove existing CYANVision worklist orders before staging the CRE trial"
            }), 409
        for candidate in CRE_DSP8_TRIAL_SEQUENCE:
            store.upsert_cyanvision_order(
                _cyanvision_cre_trial_order(candidate), source="trial", ready=True,
            )
        store.add_event(
            "local", "cyanvision_cre_trials_staged", None,
            "Staged the exact CY014 GLUC control plus 7 uniquely named Creatinine DSP.8 candidates",
        )
        return jsonify({
            "ok": True,
            **_cyanvision_cre_trial_status(store, cyanvision_service),
        }), 201

    @app.post("/api/cyanvision/cre-trials/advance")
    def advance_cyanvision_cre_trials():
        if not cyanvision_service:
            return jsonify({"error": "CYANVision worklist service is unavailable"}), 503
        body = request.get_json(silent=True) or {}
        if body.get("confirmation") != "ADVANCE CYANVISION CRE TRIAL":
            return jsonify({
                "error": "explicit ADVANCE CYANVISION CRE TRIAL confirmation is required"
            }), 400
        if cyanvision_service.status()["pending_ack"]:
            return jsonify({
                "error": "wait for CYANVision to close the current connection before advancing"
            }), 409
        status_value = _cyanvision_cre_trial_status(store, cyanvision_service)
        current = status_value["current"]
        if not current:
            return jsonify({"error": "no ready CYANVision CRE trial candidate remains"}), 409
        store.cancel_cyanvision_order(current["sample_id"])
        next_status = _cyanvision_cre_trial_status(store, cyanvision_service)
        next_candidate = next_status["current"]
        store.add_event(
            "local", "cyanvision_cre_trial_advanced", current["sample_id"],
            (
                f"Marked {current['patient_name']} / DSP.8 {current['dsp8'] or '(blank)'} checked; "
                + (f"{next_candidate['patient_name']} is next" if next_candidate else "trial sequence complete")
            ),
        )
        return jsonify({"ok": True, **next_status})

    @app.post("/api/cyanvision/cre-trials/auto-advance")
    def set_cyanvision_cre_trial_auto_advance():
        if not cyanvision_service:
            return jsonify({"error": "CYANVision worklist service is unavailable"}), 503
        body = request.get_json(silent=True) or {}
        enabled = bool(body.get("enabled"))
        if enabled and body.get("confirmation") != "AUTO-ADVANCE CYANVISION CRE TRIALS":
            return jsonify({
                "error": "explicit AUTO-ADVANCE CYANVISION CRE TRIALS confirmation is required"
            }), 400
        store.set_cyanvision_cre_trial_auto_advance(enabled)
        store.add_event(
            "local", "cyanvision_cre_trial_auto_advance_changed", None,
            f"CYANVision CRE trial auto-advance turned {'on' if enabled else 'off'}",
        )
        return jsonify({
            "ok": True,
            **_cyanvision_cre_trial_status(store, cyanvision_service),
        })

    @app.delete("/api/cyanvision/cre-trials")
    def clear_cyanvision_cre_trials():
        if not cyanvision_service:
            return jsonify({"error": "CYANVision worklist service is unavailable"}), 503
        if cyanvision_service.status()["pending_ack"]:
            return jsonify({
                "error": "wait for CYANVision to close the current connection before clearing trials"
            }), 409
        removed = 0
        for candidate in CRE_DSP8_TRIAL_SEQUENCE:
            saved = store.get_cyanvision_order(candidate["sample_id"])
            if saved and saved["ready"] and store.cancel_cyanvision_order(candidate["sample_id"]):
                removed += 1
        store.add_event(
            "local", "cyanvision_cre_trials_cleared", None,
            f"Cleared {removed} remaining Creatinine trial candidate(s)",
        )
        return jsonify({
            "ok": True,
            **_cyanvision_cre_trial_status(store, cyanvision_service),
        })

    @app.post("/api/v1/orders/selectra")
    def api_stage_selectra_order():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "request body must be a JSON object"}), 400
        try:
            order, resolved_tests, rejected_tests = _validated_selectra_api_order(body)
        except SelectraTestsRejected as exc:
            return jsonify({
                "error": str(exc),
                "rejected_tests": exc.rejected_tests,
            }), 400
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        order["validation_warnings"] = rejected_tests
        saved = store.upsert_order(
            order, source="api", ready=store.selectra_auto_arm_enabled(),
        )
        response = {
            "ok": True,
            "analyzer": "selectra",
            "sample_id": saved["sample_id"],
            "state": "armed" if saved["ready"] else "staged",
        }
        if rejected_tests:
            response.update({
                "warning": (
                    f"Order kept with {len(resolved_tests)} valid test(s); "
                    f"{len(rejected_tests)} requested test(s) rejected"
                ),
                "accepted_test_count": len(resolved_tests),
                "rejected_tests": rejected_tests,
            })
        return jsonify(response), 201

    @app.post("/api/v1/orders/selectra/codes")
    def api_stage_selectra_passthrough_order():
        """Same order body as POST /api/v1/orders/selectra, but tests are
        analyzer codes passed through to the Selectra without the bridge's
        mapping check. Both endpoints stay available side by side."""
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "request body must be a JSON object"}), 400
        try:
            order, resolved_tests, rejected_tests = _validated_selectra_api_order(
                body, resolve_tests=_resolve_passthrough_tests,
            )
        except SelectraTestsRejected as exc:
            return jsonify({"error": str(exc), "rejected_tests": exc.rejected_tests}), 400
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        order["raw_test_codes"] = True
        order["validation_warnings"] = rejected_tests
        saved = store.upsert_order(order, source="api", ready=store.selectra_auto_arm_enabled())
        unknown = [t["machine_code"] for t in resolved_tests if not t["recognized"]]
        if unknown:
            store.add_event(
                "api", "passthrough_unknown_codes", saved["sample_id"],
                f"Sending code(s) the bridge does not know, as received: {', '.join(unknown)}",
            )
        response = {
            "ok": True,
            "analyzer": "selectra",
            "sample_id": saved["sample_id"],
            "state": "armed" if saved["ready"] else "staged",
            "tests": [
                {"requested": t["requested"], "sent_code": t["machine_code"],
                 "known_to_bridge": t["recognized"]}
                for t in resolved_tests
            ],
        }
        if rejected_tests:
            response["rejected_tests"] = rejected_tests
        return jsonify(response), 201

    @app.post("/api/selectra/auto-arm")
    def set_selectra_auto_arm():
        body = request.get_json(silent=True) or {}
        enabled = body.get("enabled") is True
        if enabled and body.get("confirmation") != "ENABLE SELECTRA AUTO ARM":
            return jsonify({
                "error": "explicit ENABLE SELECTRA AUTO ARM confirmation is required"
            }), 400
        changed = store.set_selectra_auto_arm(enabled)
        store.add_event(
            "local", "selectra_auto_arm_enabled" if enabled else "selectra_auto_arm_disabled",
            None,
            (
                f"Selectra API auto-arm enabled; {changed} waiting order(s) armed"
                if enabled else
                f"Selectra API auto-arm disabled; {changed} waiting order(s) disarmed"
            ),
        )
        return jsonify({
            "ok": True,
            "enabled": enabled,
            "updated_orders": changed,
        })

    @app.post("/api/selectra/outbound-fields")
    def set_selectra_outbound_fields():
        body = request.get_json(silent=True) or {}
        if body.get("reset") is True:
            fields = store.reset_selectra_outbound_fields()
            store.add_event(
                "local", "selectra_outbound_fields_reset", None,
                "Selectra API output returned to minimal name, sample ID, and tests",
            )
            return jsonify({"ok": True, "fields": fields})
        field = str(body.get("field") or "").strip()
        enabled = body.get("enabled") is True
        if enabled and body.get("confirmation") != "ENABLE SELECTRA OUTBOUND FIELD":
            return jsonify({
                "error": "explicit ENABLE SELECTRA OUTBOUND FIELD confirmation is required"
            }), 400
        try:
            fields = store.set_selectra_outbound_field(field, enabled)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        store.add_event(
            "local", "selectra_outbound_field_changed", None,
            f"Selectra API outbound field {field} {'enabled' if enabled else 'disabled'}",
        )
        return jsonify({"ok": True, "fields": fields})

    # ------------------------------------------------------------------
    # Mappings API (X-API-TOKEN). The database is the source of truth.
    # ------------------------------------------------------------------
    def _mapping_error(exc):
        if isinstance(exc, UnknownMachine):
            return jsonify({"error": str(exc)}), 404
        if isinstance(exc, MappingConflict):
            return jsonify({"error": str(exc)}), 409
        if isinstance(exc, mapping_store.MappingStoreUnavailable):
            return jsonify({"error": str(exc)}), 503
        return jsonify({"error": str(exc)}), 400

    def _mapping_write(machine, code, body, source, partial, must_not_exist=False):
        try:
            if must_not_exist and _mapping_view(_validate_machine(machine), _validate_test_code(code)):
                raise MappingConflict(f"{machine} mapping {code!r} already exists; use PUT or PATCH")
            saved = _save_mapping(store, machine, code, body, source, partial)
        except (ValueError, LookupError, mapping_store.MappingStoreUnavailable) as exc:
            return _mapping_error(exc)
        return jsonify({"ok": True, "mapping": saved}), 201 if must_not_exist else 200

    @app.get("/api/v1/mappings")
    def api_list_all_mappings():
        machine = request.args.get("machine")
        try:
            machines = [_validate_machine(machine)] if machine else sorted(
                set(mapping_store.get_maps()) | {"selectra"}
            )
        except LookupError as exc:
            return _mapping_error(exc)
        return jsonify({
            "source": mapping_store.origin(),
            "mappings": {m: _list_mapping_views(m) for m in machines},
        })

    @app.get("/api/v1/mappings/<machine>")
    def api_list_machine_mappings(machine):
        try:
            machine = _validate_machine(machine)
        except LookupError as exc:
            return _mapping_error(exc)
        return jsonify({"source": mapping_store.origin(), "machine": machine,
                        "mappings": _list_mapping_views(machine)})

    @app.post("/api/v1/mappings/<machine>")
    def api_create_mapping(machine):
        body = request.get_json(silent=True)
        code = body.get("code") if isinstance(body, dict) else None
        return _mapping_write(machine, code, body, "api", partial=True, must_not_exist=True)

    @app.get("/api/v1/mappings/<machine>/<path:code>")
    def api_get_mapping(machine, code):
        try:
            view = _mapping_view(_validate_machine(machine), code)
        except LookupError as exc:
            return _mapping_error(exc)
        if not view:
            return jsonify({"error": f"no {machine} mapping for {code!r}"}), 404
        return jsonify({"mapping": view})

    @app.put("/api/v1/mappings/<machine>/<path:code>")
    def api_put_mapping(machine, code):
        return _mapping_write(machine, code, request.get_json(silent=True), "api", partial=False)

    @app.patch("/api/v1/mappings/<machine>/<path:code>")
    def api_patch_mapping(machine, code):
        return _mapping_write(machine, code, request.get_json(silent=True), "api", partial=True)

    @app.delete("/api/v1/mappings/<machine>/<path:code>")
    def api_delete_mapping(machine, code):
        try:
            machine = _validate_machine(machine)
            found = mapping_store.delete(machine, code)
        except (LookupError, mapping_store.MappingStoreUnavailable) as exc:
            return _mapping_error(exc)
        if not found:
            return jsonify({"error": f"no {machine} mapping for {code!r}"}), 404
        store.add_event("api", "mapping_deleted", None, f"{machine} mapping {code!r} deleted via api")
        return jsonify({"ok": True})

    # Local dashboard panel for new Selectra tests (same trust level as the
    # alias panel, no token). Same storage as the API above.
    @app.get("/api/selectra/tests")
    def list_selectra_tests():
        registered = set(mapping_store.get_machine_tests("selectra"))
        return jsonify({
            "source": mapping_store.origin(),
            "registered": [
                view for view in _list_mapping_views("selectra") if view["code"] in registered
            ],
        })

    @app.post("/api/selectra/tests")
    def add_selectra_test():
        body = request.get_json(silent=True) or {}
        payload = {
            "machine_code": body.get("code"),
            "preferred_for_orders": body.get("preferred_for_orders") is True,
        }
        if body.get("clinic_target"):
            payload["targets"] = [body["clinic_target"]]
        return _mapping_write("selectra", body.get("name"), payload, "dashboard", partial=True)

    @app.delete("/api/selectra/tests/<path:name>")
    def delete_selectra_test(name):
        try:
            mapping_store.save("selectra", name, machine_test={"machine_code": None}, source="dashboard")
        except mapping_store.MappingStoreUnavailable as exc:
            return _mapping_error(exc)
        store.add_event("local", "selectra_test_removed", None,
                        f"Selectra order code for {name!r} removed (result mapping kept)")
        return jsonify({"ok": True})

    @app.get("/api/selectra/aliases")
    def list_selectra_aliases():
        return jsonify({
            "aliases": store.list_test_aliases(),
            "target_codes": _canonical_target_codes(),
        })

    @app.post("/api/selectra/aliases")
    def add_selectra_alias():
        body = request.get_json(silent=True) or {}
        alias = _validate_text("alias word", body.get("alias"), maximum=60)
        target_code = str(body.get("target_code") or "").strip()
        known_codes = {item["code"] for item in _canonical_target_codes()}
        if target_code not in known_codes:
            return jsonify({
                "error": (
                    f"target_code must be one of this analyzer's confirmed installed "
                    f"codes: {', '.join(sorted(known_codes))}"
                )
            }), 400
        if alias in KNOWN_SHORT_CODES:
            return jsonify({
                "error": f"{alias!r} is already a confirmed mapping and cannot be overridden here"
            }), 409
        saved = store.add_test_alias(alias, target_code)
        store.add_event(
            "local", "selectra_alias_added", None,
            f"Selectra test alias {alias!r} now maps to {target_code!r}",
        )
        return jsonify({"ok": True, "alias": saved})

    @app.delete("/api/selectra/aliases/<path:alias>")
    def delete_selectra_alias(alias):
        removed = store.remove_test_alias(alias)
        if not removed:
            return jsonify({"error": "alias not found"}), 404
        store.add_event(
            "local", "selectra_alias_removed", None,
            f"Selectra test alias {alias!r} removed",
        )
        return jsonify({"ok": True})

    @app.get("/api/v1/orders/selectra/<sample_id>")
    def api_get_selectra_order(sample_id):
        order = store.get_order(sample_id)
        if not order or order.get("source") != "api":
            return jsonify({"error": "Selectra API order not found"}), 404
        response = {
            "analyzer": "selectra",
            "sample_id": order["sample_id"],
            "state": order["status"],
            "armed": order["ready"],
            "query_count": order["query_count"],
            "updated_at": order["updated_at"],
            "last_error": order["last_error"],
        }
        if order.get("validation_warnings"):
            response["rejected_tests"] = order["validation_warnings"]
        return jsonify(response)

    @app.delete("/api/v1/orders/selectra/<sample_id>")
    def api_cancel_selectra_order(sample_id):
        order = store.get_order(sample_id)
        if not order or order.get("source") != "api":
            return jsonify({"error": "Selectra API order not found"}), 404
        store.cancel_order(sample_id)
        store.add_event("api", "order_cancelled", sample_id, "Selectra API order cancelled")
        return jsonify({"ok": True, "analyzer": "selectra", "sample_id": sample_id, "state": "cancelled"})

    @app.post("/api/v1/orders/cyanvision")
    def api_stage_cyanvision_order():
        if not cyanvision_service:
            return jsonify({"error": "CYANVision worklist service is unavailable"}), 503
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "request body must be a JSON object"}), 400
        try:
            resolved_test = None
            if "test" in body:
                resolved_test = _resolve_machine_test("cyanvision", body["test"])
                body = {**body, "test_code": resolved_test["machine_code"]}
            order = _validated_cyanvision_api_order(body)
            allowed_codes = {item["code"] for item in _cyanvision_test_options()}
            if order["test_code"] not in allowed_codes:
                raise ValueError(
                    "Select a CYANVision test with a field-observed outbound Program ID"
                )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        saved = store.upsert_cyanvision_order(order, source="api", ready=True)
        return jsonify({
            "ok": True,
            "analyzer": "cyanvision",
            "state": "ready",
            "sample_id": saved["sample_id"],
        }), 201

    @app.get("/api/v1/orders/cyanvision/<sample_id>")
    def api_get_cyanvision_order(sample_id):
        order = store.get_cyanvision_order(sample_id)
        if not order or order.get("source") != "api":
            return jsonify({"error": "CYANVision API order not found"}), 404
        return jsonify({
            "analyzer": "cyanvision",
            "sample_id": order["sample_id"],
            "state": order["status"],
            "ready": order["ready"],
            "query_count": order["query_count"],
            "updated_at": order["updated_at"],
            "last_error": order["last_error"],
        })

    @app.delete("/api/v1/orders/cyanvision/<sample_id>")
    def api_cancel_cyanvision_order(sample_id):
        order = store.get_cyanvision_order(sample_id)
        if not order or order.get("source") != "api":
            return jsonify({"error": "CYANVision API order not found"}), 404
        store.cancel_cyanvision_order(sample_id)
        store.add_event("api", "cyanvision_order_cancelled", sample_id, "CYANVision API order cancelled")
        return jsonify({"ok": True, "analyzer": "cyanvision", "sample_id": sample_id, "state": "cancelled"})

    @app.get("/api/assays")
    def assays():
        return jsonify({"assays": ASSAY_SUGGESTIONS, "validated_for_order_download": False})

    @app.get("/api/orders")
    def orders():
        return jsonify({
            "orders": [
                order for order in store.list_orders()
                if order.get("status") != "cancelled"
            ],
        })

    @app.post("/api/orders/<sample_id>/arm")
    def arm_api_order(sample_id):
        body = request.get_json(silent=True) or {}
        if body.get("confirmation") != "ARM SELECTRA ORDER":
            return jsonify({"error": "explicit ARM SELECTRA ORDER confirmation is required"}), 400
        order = store.get_order(sample_id)
        if not order or order.get("source") != "api":
            return jsonify({"error": "staged API order not found"}), 404
        try:
            saved = store.set_order_ready(sample_id, True)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        store.add_event(
            "local", "api_order_armed", sample_id,
            "API order manually armed; waiting for an exact Selectra query",
        )
        return jsonify({"ok": True, "sample_id": sample_id, "state": "armed", "armed": saved["ready"]})

    @app.delete("/api/orders/<sample_id>/arm")
    def disarm_api_order(sample_id):
        order = store.get_order(sample_id)
        if not order or order.get("source") != "api":
            return jsonify({"error": "staged API order not found"}), 404
        saved = store.set_order_ready(sample_id, False)
        store.add_event(
            "local", "api_order_disarmed", sample_id,
            "API order manually disarmed; Selectra queries will not receive it",
        )
        return jsonify({"ok": True, "sample_id": sample_id, "state": "staged", "armed": saved["ready"]})

    @app.delete("/api/orders/<sample_id>")
    def remove_staged_order(sample_id):
        order = store.get_order(sample_id)
        if not order or order.get("status") == "cancelled":
            return jsonify({"error": "staged order not found"}), 404
        store.cancel_order(sample_id)
        store.add_event(
            "local", "order_removed", sample_id,
            "Order removed from the active staging queue",
        )
        return jsonify({"ok": True, "sample_id": sample_id, "state": "cancelled"})

    @app.post("/api/orders/bulk-remove")
    def remove_staged_orders():
        body = request.get_json(silent=True) or {}
        if body.get("confirmation") != "REMOVE SELECTRA ORDERS":
            return jsonify({
                "error": "explicit REMOVE SELECTRA ORDERS confirmation is required"
            }), 400
        values = body.get("sample_ids")
        if not isinstance(values, list) or not values:
            return jsonify({"error": "sample_ids must be a non-empty JSON array"}), 400
        if len(values) > 200:
            return jsonify({"error": "no more than 200 orders can be removed at once"}), 400
        sample_ids = []
        for value in values:
            if not isinstance(value, str) or not value.strip():
                return jsonify({"error": "every sample ID must be a non-empty string"}), 400
            sample_id = value.strip()
            if sample_id not in sample_ids:
                sample_ids.append(sample_id)
        removed = store.cancel_orders(sample_ids)
        if removed:
            store.add_event(
                "local", "orders_bulk_removed", None,
                f"Removed {len(removed)} selected order(s) from the active staging queue",
                "\n".join(removed),
            )
        return jsonify({
            "ok": True,
            "removed_count": len(removed),
            "removed_sample_ids": removed,
        })

    @app.post("/api/orders")
    def stage_order():
        try:
            order = _validated_order(request.get_json(silent=True) or {})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        saved = store.upsert_order(order)
        preview = build_order_records(
            saved, extra_aliases=_custom_aliases(), registered_tests=_registered_tests(),
        )
        return jsonify({"ok": True, "order": saved, "response_preview": preview}), 201

    @app.post("/api/simulate-query")
    def simulate_query():
        sample_id = str((request.get_json(silent=True) or {}).get("sample_id") or "").strip()
        if not sample_id:
            return jsonify({"error": "sample ID is required"}), 400
        try:
            records = service.preview(sample_id, simulated=True)
        except KeyError:
            return jsonify({"error": "no staged order exactly matches that sample ID"}), 404
        return jsonify({"ok": True, "sample_id": sample_id, "response_records": records})

    @app.post("/api/live-responses")
    def live_responses():
        body = request.get_json(silent=True) or {}
        armed = body.get("armed") is True
        if armed and body.get("confirmation") != "ARM SELECTRA":
            return jsonify({"error": "explicit ARM SELECTRA confirmation is required"}), 400
        service.set_armed(armed)
        return jsonify({"ok": True, "armed": service.armed})

    @app.post("/api/continuous-probe")
    def continuous_probe():
        body = request.get_json(silent=True) or {}
        armed = body.get("armed") is True
        if armed and body.get("confirmation") != "ARM CONTINUOUS PROBE":
            return jsonify({"error": "explicit ARM CONTINUOUS PROBE confirmation is required"}), 400
        service.set_probe_armed(armed)
        return jsonify({**service.status(), "ok": True})

    @app.get("/api/events")
    def events():
        try:
            after = max(0, int(request.args.get("after", "0")))
        except ValueError:
            return jsonify({"error": "after must be an integer"}), 400
        return jsonify({"events": store.list_events(after=after)})

    return app
