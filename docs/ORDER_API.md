# Inbound analyzer order API

## Purpose

An authorized clinic server stages orders in the bridge on TCP port 5052. The API response is intentionally small and does not echo patient payloads or protocol frames.

Base URL:

```text
http://<bridge-IP>:5052/api/v1/orders
```

## Authentication

Every endpoint requires:

```http
X-API-TOKEN: <bridge-generated-secret>
Content-Type: application/json
```

Responses:

- `401`: missing or invalid token.
- `503`: bridge authentication is unavailable.
- `400`: validation, unknown mapping, ambiguity, or unsupported value.
- `404`: authenticated request, order not found.
- `201`: order successfully staged/replaced.
- `200`: successful read/cancel operation where applicable.

The token is generated locally at startup and stored in `selectra_host_query/data/order_api_token.txt`. Never commit it.

## Endpoints

| Analyzer | Stage/replace | Read | Cancel |
|---|---|---|---|
| Selectra | `POST /selectra` | `GET /selectra/<sample_id>` | `DELETE /selectra/<sample_id>` |
| CYANVision | `POST /cyanvision` | `GET /cyanvision/<sample_id>` | `DELETE /cyanvision/<sample_id>` |

## Compact success response

```json
{
  "ok": true,
  "analyzer": "selectra",
  "sample_id": "2608130012",
  "state": "staged"
}
```

`state` describes bridge staging only.

## Selectra example

```json
{
  "external_order_id": "LIS-ORDER-7812",
  "sample_id": "2608130012",
  "patient_id": "PAT-4821",
  "family_name": "BENCH",
  "given_name": "PATIENT",
  "birth_date": "1980-06-15",
  "sex": "F",
  "tests": [
    {"service_tarification_id": 392},
    {"param_id": 99953, "service_tarification_id": 528}
  ]
}
```

The bridge reverse-maps clinic identifiers to installed Selectra codes. Ambiguous tarifications require `param_id`. Each test is validated independently: a request containing both valid and invalid tests returns `201`, stages only the valid tests, and includes a persistent `rejected_tests` warning. If every test is invalid, the bridge returns `400` and stages nothing. Patient ID and optional demographics may be retained locally while omitted from the analyzer payload according to outbound-field settings.

## CYANVision example

```json
{
  "external_order_id": "LIS-ORDER-7813",
  "sample_id": "CYAN-001",
  "given_name": "BENCH",
  "family_name": "PATIENT",
  "birth_date": "1980-06-15",
  "sex": "F",
  "test": {"service_tarification_id": 481}
}
```

Current conservative model: one test per worklist item. The clinic identifier
resolves first to a result code and then to a separate numeric outbound
ProgramID. Current field-trial values are ALP `3`, CRE `11`, and LIPASE `23`.
XN-330 has no order endpoint; it remains receive-only.

## Replacement and duplicate semantics

The analyzer-specific sample ID is the local identity key. Reposting the same sample ID is an intentional upsert: stored content is replaced and the order returns to its analyzer-specific ready/staged state. It does not create two independently deliverable orders with the same key.

If the clinic needs two test groups for one physical sample, combine them into one analyzer order when the protocol supports multiple test identifiers. Do not append arbitrary suffixes unless the analyzer will query that exact suffixed ID.

## Full field rules

The older root-level `ORDER_DOWNLOAD_API.md` contains additional compatibility notes and exact limits. When modifying the API, update this canonical overview and the detailed contract together until the older file is retired.


## Mappings API

Mappings live in Postgres. Every analyzer, every code, same token as orders
(`X-API-TOKEN`).

| Action | Request |
| --- | --- |
| Everything, all machines | `GET /api/v1/mappings` (optional `?machine=selectra`) |
| One machine | `GET /api/v1/mappings/<machine>` |
| One code | `GET /api/v1/mappings/<machine>/<code>` |
| Create (409 if it exists) | `POST /api/v1/mappings/<machine>` with `"code"` in the body |
| Create or replace | `PUT /api/v1/mappings/<machine>/<code>` |
| Change only the fields sent | `PATCH /api/v1/mappings/<machine>/<code>` |
| Delete | `DELETE /api/v1/mappings/<machine>/<code>` |

`<code>` is what the analyzer sends in results (Selectra: the test **Nom**,
e.g. `HDL BIOLABO`; URL-encode spaces as `%20`).

Body:

```json
{
  "machine_code": "hdlb",
  "preferred_for_orders": true,
  "targets": [
    {
      "service_tarification_id": 374,
      "service_tarification_name": "Cholestérol HDL",
      "param_id": null,
      "abbrev": "HDL",
      "name": "Cholestérol HDL"
    }
  ]
}
```

- `targets`: where results for this code are filed. Each needs
  `service_tarification_id` and/or `param_id`. `[]` = results stay pending.
- `machine_code`: what is sent to the analyzer in orders. Selectra: the
  **Nom abrégé**, 1–4 ASCII characters, case-sensitive. `null` removes it.
- `preferred_for_orders`: when two codes file to the same exam (e.g.
  `Cholesterol HDL` and `HDL BIOLABO` → 374), an order for that exam ID uses
  this one.
- `PUT` replaces the whole entry (omitted `targets` become `[]`); `PATCH`
  keeps anything not sent.

Response (`GET` one code; list endpoints return arrays of the same object):

```json
{
  "mapping": {
    "machine": "selectra",
    "code": "HDL BIOLABO",
    "machine_code": "hdlb",
    "machine_code_builtin": false,
    "preferred_for_orders": true,
    "source": "api",
    "targets": [{"param_id": null, "service_tarification_id": 374,
                 "service_tarification_name": "Cholestérol HDL",
                 "abbrev": "HDL", "name": "Cholestérol HDL"}]
  }
}
```

Errors: `400` invalid value, `404` unknown machine or code, `409` conflict
(built-in Selectra name/code from `KNOWN_SHORT_CODES`, or `machine_code`
already used by another code), `503` Postgres unreachable (nothing saved).
List responses include `"source"`: `database`, or `mappings.py fallback` /
`stale database copy` while Postgres is down.

A saved mapping takes effect for results and orders within 10 seconds, with
no restart, and clears that code from `pending_params`. The local
host-query dashboard has a **New Selectra tests** panel using the same
storage.

## Pass-through Selectra orders

`POST /api/v1/orders/selectra/codes` takes the same body as
`POST /api/v1/orders/selectra`, but `tests` is a list of analyzer codes that
are **sent to the Selectra as received**. Both endpoints stay available; the
sending system chooses which one to use.

```json
{"sample_id": "2612032003", "patient_id": "P1", "family_name": "BOUDJEMAA",
 "given_name": "SMAIN", "birth_date": "1969-03-06", "sex": "M",
 "tests": ["hdlb", "Creatinine", "ZZZ9"]}
```

```json
{"ok": true, "analyzer": "selectra", "sample_id": "2612032003", "state": "staged",
 "tests": [
   {"requested": "hdlb", "sent_code": "hdlb", "known_to_bridge": false},
   {"requested": "Creatinine", "sent_code": "Crea", "known_to_bridge": true},
   {"requested": "ZZZ9", "sent_code": "ZZZ9", "known_to_bridge": false}]}
```

- Known names are still translated (`Creatinine` → `Crea`); anything else
  goes out unchanged, and the Selectra decides whether it knows it.
- The only codes refused are those containing `|` `\` `^` `&`, line breaks or
  non-ASCII characters, because they would break the ASTM message. Those come
  back in `rejected_tests`; the rest of the order is still staged.
- Arming, auto-arm and outbound-field rules are the same as the standard
  endpoint. Unknown codes sent are logged as `passthrough_unknown_codes`.
- Results for codes with no mapping go to `pending_params` as usual.
