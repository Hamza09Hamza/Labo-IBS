# Labo Bridge API: integration guide for the clinic system

This guide is for the clinic system that sends lab orders to the analyzers and
manages test codes. The bridge sits between that system and the lab analyzers
(Selectra, CYANVision).

## Connection

| | |
| --- | --- |
| Base URL | `http://172.16.2.4:5052/api/v1` |
| Auth header | `X-API-TOKEN: <token>` (sent to you separately; keep it secret) |
| Body | JSON, UTF-8, `Content-Type: application/json; charset=utf-8` |

Every endpoint needs the token. A missing or wrong token gets `401`.

## Status codes

| Code | Meaning |
| --- | --- |
| `200` | OK (read, update, delete) |
| `201` | Created / order staged |
| `400` | Invalid value; the response says which field |
| `401` | Missing or wrong token |
| `404` | Unknown machine, code or sample |
| `409` | Conflict: the code already exists, or the analyzer code is already used |
| `503` | Bridge database unreachable; nothing was saved, retry later |

Errors come back as `{"error": "..."}`.

---

## 1. Test codes (mappings)

A mapping says two things about one analyzer test:

- **Results:** when the analyzer sends a result for this code, which clinic
  exam receives it (`targets`).
- **Orders:** which code to send to the analyzer when an order contains that
  exam (`machine_code`).

The clinic system owns these codes. Whatever it saves here is applied within
10 seconds, with no restart and no approval step.

### Endpoints

| Action | Request |
| --- | --- |
| List everything | `GET /mappings` (optional `?machine=selectra`) |
| List one machine | `GET /mappings/{machine}` |
| Read one code | `GET /mappings/{machine}/{code}` |
| Create (`409` if it exists) | `POST /mappings/{machine}` with `"code"` in the body |
| Create or replace | `PUT /mappings/{machine}/{code}` |
| Change only the fields sent | `PATCH /mappings/{machine}/{code}` |
| Delete | `DELETE /mappings/{machine}/{code}` |

- `{machine}`: `selectra`, `cyanvision`, `xs500i`, `minividas`.
- `{code}`: the name the analyzer prints on its results. On the Selectra this
  is the test **Nom**, for example `HDL BIOLABO`. URL-encode it:
  `HDL%20BIOLABO`.

### Body

```json
{
  "machine_code": "hdlb",
  "preferred_for_orders": true,
  "targets": [
    {
      "service_tarification_id": 374,
      "service_tarification_name": "Cholestérol HDL",
      "param_id": null
    }
  ]
}
```

| Field | Rules |
| --- | --- |
| `targets` | Clinic exams that receive the results. Each target needs `service_tarification_id`, `param_id`, or both. `[]` means results are received but not filed (they wait for a mapping). Optional: `service_tarification_name`, `name`, `abbrev`. |
| `machine_code` | Code sent to the analyzer in orders. **Selectra:** the test **Nom abrégé**, 1 to 4 characters, plain ASCII, **case-sensitive** (`hdlb` is not `HDLB`). Must match exactly what is configured on the analyzer. `null` removes it, and the code is then used for results only. |
| `preferred_for_orders` | If two codes file to the same exam (for example `Cholesterol HDL` and `HDL BIOLABO` both go to 374), an order for that exam uses the preferred one. |

`PUT` replaces the whole entry, so a field you leave out is cleared. `PATCH`
changes only the fields you send.

Never use `|`, `\`, `^`, `&` or line breaks in any value. The analyzer
protocol uses those characters as separators, so the bridge refuses them.

### Response

```json
{
  "mapping": {
    "machine": "selectra",
    "code": "HDL BIOLABO",
    "machine_code": "hdlb",
    "machine_code_builtin": false,
    "preferred_for_orders": true,
    "source": "api",
    "targets": [{"service_tarification_id": 374, "param_id": null,
                 "service_tarification_name": "Cholestérol HDL",
                 "abbrev": "", "name": "Cholestérol HDL"}]
  }
}
```

`machine_code_builtin: true` marks a Selectra code that is built into the
bridge. You cannot change its analyzer code (`409`), but you can change its
`targets`.

### Example: adding a new Selectra test

When the lab creates a new test on the Selectra, find its **Nom**, its
**Nom abrégé** and the clinic exam it belongs to, then:

```bash
curl -X PUT "http://172.16.2.4:5052/api/v1/mappings/selectra/HDL%20BIOLABO" \
  -H "X-API-TOKEN: $TOKEN" -H "Content-Type: application/json; charset=utf-8" \
  -d '{"machine_code":"hdlb","preferred_for_orders":true,
       "targets":[{"service_tarification_id":374,"service_tarification_name":"Cholestérol HDL"}]}'
```

From then on, orders for exam 374 go to the Selectra as `hdlb`, and results
named `HDL BIOLABO` are filed on exam 374.

---

## 2. Selectra orders

There are two endpoints. Both stay available, so use whichever suits you.

| Endpoint | `tests` contains | Unknown test |
| --- | --- | --- |
| `POST /orders/selectra` | Clinic exam IDs | That test is refused |
| `POST /orders/selectra/codes` | Analyzer codes or names | Sent to the analyzer as is |

Both share the following.

| Action | Request |
| --- | --- |
| Read an order | `GET /orders/selectra/{sample_id}` |
| Cancel an order | `DELETE /orders/selectra/{sample_id}` |

Posting the same `sample_id` again **replaces** the previous order; it does
not create a second order.

### Common fields

| Field | Required | Notes |
| --- | --- | --- |
| `sample_id` | yes | The tube barcode, exactly as the analyzer scans it |
| `patient_id` | yes | Up to 64 characters |
| `family_name`, `given_name` | yes | Up to 80 characters each |
| `birth_date` | yes | `YYYY-MM-DD` |
| `sex` | yes | `M`, `F` or `U` |
| `specimen_type` | optional | Up to 32 characters |
| `external_order_id` | optional | Your own reference, up to 100 characters |
| `tests` | yes | See each endpoint below |

### 2a. By clinic exam ID: `POST /orders/selectra`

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
    {"service_tarification_id": 374},
    {"param_id": 99953, "service_tarification_id": 528}
  ]
}
```

The bridge converts each exam to its Selectra code using the mappings.

- If an exam covers several analyzer tests (for example 528 Transaminases is
  SGOT plus SGPT), add `param_id` to pick one.
- Each test is checked on its own. Valid tests are staged, and invalid ones
  come back in `rejected_tests` (status `201`). If **every** test is invalid,
  the response is `400` and nothing is staged.

### 2b. By analyzer code: `POST /orders/selectra/codes`

```json
{
  "sample_id": "2612032003",
  "patient_id": "P1",
  "family_name": "DOE",
  "given_name": "JOHN",
  "birth_date": "1969-03-06",
  "sex": "M",
  "tests": ["hdlb", "Creatinine", "ZZZ9"]
}
```

Response:

```json
{
  "ok": true, "analyzer": "selectra", "sample_id": "2612032003", "state": "staged",
  "tests": [
    {"requested": "hdlb", "sent_code": "hdlb", "known_to_bridge": true},
    {"requested": "Creatinine", "sent_code": "Crea", "known_to_bridge": true},
    {"requested": "ZZZ9", "sent_code": "ZZZ9", "known_to_bridge": false}
  ]
}
```

- Names the bridge knows are converted to their code (`Creatinine` becomes
  `Crea`). Anything else is sent unchanged, and the **Selectra** decides
  whether it accepts it.
- The only codes refused are those containing `|` `\` `^` `&`, line breaks or
  non-ASCII characters. They come back in `rejected_tests`, and the rest of
  the order is still staged.
- `known_to_bridge: false` means the bridge has no mapping for that code, so
  its result **will not be filed** on a clinic exam until you add a mapping
  (section 1).

### Order response

```json
{"ok": true, "analyzer": "selectra", "sample_id": "2608130012", "state": "staged"}
```

`staged` means the bridge holds the order. The Selectra fetches it when the
tube is loaded and scanned.

---

## 3. CYANVision orders

| Action | Request |
| --- | --- |
| Stage / replace | `POST /orders/cyanvision` |
| Read | `GET /orders/cyanvision/{sample_id}` |
| Cancel | `DELETE /orders/cyanvision/{sample_id}` |

```json
{
  "external_order_id": "LIS-ORDER-7813",
  "sample_id": "CYAN-001",
  "family_name": "PATIENT",
  "given_name": "BENCH",
  "birth_date": "1980-06-15",
  "sex": "F",
  "test": {"service_tarification_id": 481}
}
```

Each order holds **one test** (`test`, not `tests`).

---

## Checklist when the lab adds a new Selectra test

1. Get these from the lab: the test **Nom**, its **Nom abrégé** (case
   matters) and the clinic exam it belongs to.
2. `PUT /mappings/selectra/{Nom}` with the `machine_code`, the `targets` and,
   if it replaces an older test for the same exam,
   `"preferred_for_orders": true`.
3. Check it with `GET /mappings/selectra/{Nom}`.
4. Send one test order and ask the lab to confirm that the test appears ticked
   on the Selectra.
