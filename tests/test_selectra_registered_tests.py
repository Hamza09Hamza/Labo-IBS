import _isolated_mappings  # noqa: F401  (must stay first)
"""Mappings stored in the database, the mappings API, and pass-through orders.

Real case (2026-12-10): the lab created "HDL BIOLABO" (Nom abrégé "hdlb") on
the Selectra. Results arrive as R|1|^^^hdlb^HDL BIOLABO|0.35|g/l|...
"""

import os
import tempfile
import unittest

from labo_bridge import mapping_store, mappings as file_mappings, matcher
from selectra_host_query.app import create_app
from selectra_host_query.server import SelectraHostQueryServer
from selectra_host_query.store import BenchStore


TOKEN = "integration-test-token"
HEADERS = {"X-API-TOKEN": TOKEN}
HDL_TARGET = {
    "service_tarification_id": 374,
    "service_tarification_name": "Cholestérol HDL",
    "abbrev": "HDL",
    "name": "Cholestérol HDL",
}
HDL_BIOLABO = {"machine_code": "hdlb", "preferred_for_orders": True, "targets": [HDL_TARGET]}
ORDER = {
    "sample_id": "2612032003",
    "patient_id": "PAT-001",
    "family_name": "BENCH",
    "given_name": "PATIENT",
    "birth_date": "1969-03-06",
    "sex": "M",
}


class MappingsApiCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backend = mapping_store.MemoryBackend(seed=file_mappings.MAPS)
        previous = mapping_store._backend
        mapping_store.set_backend(self.backend)
        self.addCleanup(mapping_store.set_backend, previous)
        self.store = BenchStore(os.path.join(self.temp.name, "orders.db"))
        self.selectra = SelectraHostQueryServer(self.store, armed=False, embedded=True)
        self.client = create_app(self.store, self.selectra, order_api_token=TOKEN).test_client()

    def put(self, code, body, machine="selectra"):
        return self.client.put(f"/api/v1/mappings/{machine}/{code}", json=body, headers=HEADERS)

    def order(self, tests, sample_id="2612032003", path="/api/v1/orders/selectra"):
        return self.client.post(path, json={**ORDER, "sample_id": sample_id, "tests": tests},
                                headers=HEADERS)

    def sent_tests(self, sample_id="2612032003"):
        records = self.selectra._build_order_records(self.store.get_order(sample_id))
        return records[2].split("|")[4]

    # --- mappings API ---------------------------------------------------

    def test_mappings_api_requires_the_token(self):
        self.assertEqual(self.client.get("/api/v1/mappings").status_code, 401)
        self.assertEqual(
            self.client.put("/api/v1/mappings/selectra/X", json=HDL_BIOLABO).status_code, 401,
        )

    def test_crud_round_trip(self):
        self.assertEqual(self.put("HDL BIOLABO", HDL_BIOLABO).status_code, 200)
        got = self.client.get("/api/v1/mappings/selectra/HDL BIOLABO", headers=HEADERS).get_json()
        self.assertEqual(got["mapping"]["machine_code"], "hdlb")
        self.assertEqual(got["mapping"]["targets"][0]["service_tarification_id"], 374)

        patched = self.client.patch(
            "/api/v1/mappings/selectra/HDL BIOLABO",
            json={"preferred_for_orders": False}, headers=HEADERS,
        ).get_json()["mapping"]
        self.assertFalse(patched["preferred_for_orders"])
        self.assertEqual(patched["machine_code"], "hdlb")
        self.assertEqual(len(patched["targets"]), 1)

        self.assertEqual(
            self.client.delete("/api/v1/mappings/selectra/HDL BIOLABO", headers=HEADERS).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/v1/mappings/selectra/HDL BIOLABO", headers=HEADERS).status_code,
            404,
        )

    def test_post_creates_and_refuses_duplicates(self):
        body = {"code": "PROT URINAIRE", "machine_code": "prtu"}
        self.assertEqual(
            self.client.post("/api/v1/mappings/selectra", json=body, headers=HEADERS).status_code, 201,
        )
        self.assertEqual(
            self.client.post("/api/v1/mappings/selectra", json=body, headers=HEADERS).status_code, 409,
        )

    def test_list_shows_builtin_and_database_entries(self):
        self.put("HDL BIOLABO", HDL_BIOLABO)
        listed = self.client.get("/api/v1/mappings/selectra", headers=HEADERS).get_json()
        by_code = {m["code"]: m for m in listed["mappings"]}
        self.assertEqual(by_code["Creatinine"]["machine_code"], "Crea")
        self.assertTrue(by_code["Creatinine"]["machine_code_builtin"])
        self.assertEqual(by_code["HDL BIOLABO"]["machine_code"], "hdlb")
        everything = self.client.get("/api/v1/mappings", headers=HEADERS).get_json()
        self.assertIn("minividas", everything["mappings"])

    def test_other_machines_are_editable_too(self):
        response = self.put("NEWCODE", {"targets": [{"service_tarification_id": 535,
                                                     "service_tarification_name": "TSH"}]},
                            machine="minividas")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(matcher.match_all("minividas", "NEWCODE")[0]["service_tarification_id"], 535)
        self.assertEqual(self.put("X", HDL_BIOLABO, machine="nosuchmachine").status_code, 404)

    def test_builtin_codes_cannot_be_overridden(self):
        self.assertEqual(self.put("Cholesterol HDL", HDL_BIOLABO).status_code, 409)
        self.assertEqual(self.put("HDL BIOLABO", {**HDL_BIOLABO, "machine_code": "HDL"}).status_code, 409)
        self.put("HDL BIOLABO", HDL_BIOLABO)
        self.assertEqual(self.put("OTHER", HDL_BIOLABO).status_code, 409)

    def test_invalid_values_are_rejected(self):
        for code in ("", "toolong", "a|b", "h^d"):
            self.assertEqual(self.put("HDL BIOLABO", {**HDL_BIOLABO, "machine_code": code}).status_code,
                             400, code)
        self.assertEqual(self.put("HDL BIOLABO", {"targets": [{"abbrev": "x"}]}).status_code, 400)

    def test_database_down_gives_503_and_matching_keeps_last_copy(self):
        self.put("HDL BIOLABO", HDL_BIOLABO)
        matcher.match_all("selectra", "HDL BIOLABO")
        self.backend.available = False
        mapping_store.invalidate()
        self.assertEqual(self.put("X", {"machine_code": "xx"}).status_code, 503)
        self.assertEqual(matcher.match_all("selectra", "HDL BIOLABO")[0]["service_tarification_id"], 374)

    # --- orders and results through the stored mapping --------------------

    def test_registered_test_is_orderable_and_results_match(self):
        self.put("HDL BIOLABO", HDL_BIOLABO)
        self.assertEqual(self.order(["HDL BIOLABO", "Creatinine"]).status_code, 201)
        self.assertEqual(self.sent_tests(), "^^^hdlb\\^^^Crea")

        # Exam 374 is produced by HDL and hdlb; preferred_for_orders decides.
        self.assertEqual(self.order([{"service_tarification_id": 374}], "S-374").status_code, 201)
        self.assertEqual(self.store.get_order("S-374")["tests"], ["HDL BIOLABO"])

        self.assertEqual(matcher.match_all("selectra", "HDL BIOLABO")[0]["service_tarification_id"], 374)

    def test_standard_endpoint_still_refuses_unknown_tests(self):
        self.assertEqual(self.order(["HDL BIOLABO"]).status_code, 400)

    def test_dashboard_panel_registers_and_removes(self):
        response = self.client.post("/api/selectra/tests", json={
            "name": "HDL BIOLABO", "code": "hdlb", "preferred_for_orders": True,
            "clinic_target": {"service_tarification_id": "374",
                              "service_tarification_name": "Cholestérol HDL"},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        listed = self.client.get("/api/selectra/tests").get_json()["registered"]
        self.assertEqual([(t["code"], t["machine_code"]) for t in listed], [("HDL BIOLABO", "hdlb")])
        self.assertEqual(self.client.delete("/api/selectra/tests/HDL BIOLABO").status_code, 200)
        self.assertEqual(self.order(["HDL BIOLABO"]).status_code, 400)
        # result mapping is kept
        self.assertTrue(matcher.match_all("selectra", "HDL BIOLABO"))

    # --- pass-through endpoint --------------------------------------------

    def test_passthrough_sends_unknown_codes_as_received(self):
        response = self.order(["hdlb", "Creatinine", "ZZZ9"], path="/api/v1/orders/selectra/codes")
        self.assertEqual(response.status_code, 201, response.get_json())
        body = response.get_json()
        self.assertEqual(
            [(t["requested"], t["sent_code"], t["known_to_bridge"]) for t in body["tests"]],
            [("hdlb", "hdlb", False), ("Creatinine", "Crea", True), ("ZZZ9", "ZZZ9", False)],
        )
        self.assertEqual(self.sent_tests(), "^^^hdlb\\^^^Crea\\^^^ZZZ9")

    def test_passthrough_only_refuses_codes_that_break_the_message(self):
        response = self.order(["ok1", "bad|x"], path="/api/v1/orders/selectra/codes")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(response.get_json()["rejected_tests"]), 1)
        self.assertEqual(self.sent_tests(), "^^^ok1")
        self.assertEqual(self.order(["a^b"], path="/api/v1/orders/selectra/codes").status_code, 400)

    def test_passthrough_requires_the_token(self):
        response = self.client.post("/api/v1/orders/selectra/codes",
                                    json={**ORDER, "tests": ["hdlb"]})
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
