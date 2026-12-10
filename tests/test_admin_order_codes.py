import _isolated_mappings  # noqa: F401  (must stay first)
"""Admin console (5050) Mappings panel: Selectra Nom abrégé + preferred flag."""
import unittest
from unittest.mock import patch

from labo_bridge import mapping_store, mappings as file_mappings
from labo_bridge.admin import app as admin_app

HDL = {"service_tarification_id": 374, "service_tarification_name": "Cholestérol HDL"}


class AdminOrderCodesCase(unittest.TestCase):
    def setUp(self):
        previous = mapping_store._backend
        mapping_store.set_backend(mapping_store.MemoryBackend(seed=file_mappings.MAPS))
        self.addCleanup(mapping_store.set_backend, previous)
        patcher = patch.object(admin_app, "_pg_rows_as_dicts", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = admin_app.app.test_client()

    def put(self, code, **body):
        body.setdefault("targets", [HDL])
        return self.client.put(f"/api/machines/selectra/mappings/{code}", json=body)

    def entries(self, machine="selectra"):
        data = self.client.get(f"/api/machines/{machine}/mappings").get_json()
        return data, {e["code"]: e for e in data["entries"]}

    def test_save_order_code_and_list_it(self):
        r = self.put("HDL BIOLABO", machine_code="hdlb", preferred_for_orders=True)
        self.assertEqual(r.status_code, 200, r.get_json())
        data, entries = self.entries()
        self.assertTrue(data["has_order_codes"])
        e = entries["HDL BIOLABO"]
        self.assertEqual(e["machine_code"], "hdlb")
        self.assertTrue(e["preferred_for_orders"])
        self.assertFalse(e["machine_code_builtin"])
        self.assertEqual(e["targets"][0]["service_tarification_id"], 374)

    def test_empty_order_code_removes_it_keeps_results(self):
        self.put("HDL BIOLABO", machine_code="hdlb")
        self.put("HDL BIOLABO", machine_code="")
        e = self.entries()[1]["HDL BIOLABO"]
        self.assertIsNone(e["machine_code"])
        self.assertEqual(e["targets"][0]["service_tarification_id"], 374)

    def test_without_order_fields_leaves_code_untouched(self):
        self.put("HDL BIOLABO", machine_code="hdlb")
        self.put("HDL BIOLABO")  # e.g. only the target changed
        self.assertEqual(self.entries()[1]["HDL BIOLABO"]["machine_code"], "hdlb")

    def test_invalid_and_conflicting_codes(self):
        self.assertEqual(self.put("X TEST", machine_code="toolong").status_code, 400)
        self.assertEqual(self.put("X TEST", machine_code="a|b").status_code, 400)
        self.assertEqual(self.put("X TEST", machine_code="Crea").status_code, 409)  # built-in
        self.put("HDL BIOLABO", machine_code="hdlb")
        r = self.put("OTHER", machine_code="hdlb")
        self.assertEqual(r.status_code, 409)
        self.assertIn("HDL BIOLABO", r.get_json()["error"])

    def test_builtin_test_shows_fixed_code(self):
        e = self.entries()[1]["Creatinine"]
        self.assertEqual(e["machine_code"], "Crea")
        self.assertTrue(e["machine_code_builtin"])
        self.assertEqual(self.put("Creatinine", machine_code="Crea").status_code, 200)
        self.assertEqual(self.put("Creatinine", machine_code="zz").status_code, 409)

    def test_builtin_codes_listed_for_pending_dialog(self):
        data, _ = self.entries()
        self.assertEqual(data["builtin_order_codes"]["Cholesterol HDL"], "HDL")

    def test_order_only_test_without_clinic_match(self):
        r = self.put("PAL BIOSYSTEME", targets=[], machine_code="palb")
        self.assertEqual(r.status_code, 200, r.get_json())
        e = self.entries()[1]["PAL BIOSYSTEME"]
        self.assertEqual(e["machine_code"], "palb")
        self.assertEqual(e["targets"], [])
        # Matched later from the same panel.
        self.put("PAL BIOSYSTEME", machine_code="palb",
                 targets=[{"service_tarification_id": 481}])
        e = self.entries()[1]["PAL BIOSYSTEME"]
        self.assertEqual(e["targets"][0]["service_tarification_id"], 481)
        self.assertEqual(
            self.client.delete("/api/machines/selectra/mappings/PAL%20BIOSYSTEME").status_code, 200)
        self.assertNotIn("PAL BIOSYSTEME", self.entries()[1])

    def test_nothing_to_save_is_refused(self):
        self.assertEqual(self.put("EMPTY", targets=[]).status_code, 400)
        self.assertEqual(self.put("EMPTY", targets=[], machine_code="").status_code, 400)

    def test_other_machines_have_no_order_codes(self):
        data, _ = self.entries("cyanvision")
        self.assertFalse(data["has_order_codes"])


if __name__ == "__main__":
    unittest.main()
