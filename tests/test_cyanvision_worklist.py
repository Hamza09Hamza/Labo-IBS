import _isolated_mappings  # noqa: F401  (must stay first)
import os
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from cyanvision_worklist import protocol
from cyanvision_worklist.service import CyanVisionWorklistService
from labo_bridge import server
from labo_bridge.protocols import hl7_mllp
from selectra_host_query.app import create_app
from selectra_host_query.server import SelectraHostQueryServer
from selectra_host_query.store import BenchStore


ORDER = {
    "sample_id": "CYAN-DEMO-01",
    "given_name": "MANEL",
    "family_name": "APPELLE FODHIL",
    "birth_date": "1980-06-15",
    "sex": "F",
    "test_code": "CRE",
}

QUERY = [
    "MSH|^~\\&|CYPRESS|CYANVISION|||||QRY^Q02|QUERY-17|P|2.3.1",
    "QRD|20070723170000|R|D|1|||RD||OTH|||T|",
    "QRF|CyanVision|20070723000000|20070723170000|||RCT|COR|ALL||",
]


class FakeConnection:
    def __init__(self):
        self.sent = []

    def sendall(self, data):
        self.sent.append(data)


def unframe(payload):
    messages = list(hl7_mllp.iter_messages(payload))
    assert len(messages) == 1
    return hl7_mllp.split_segments(messages[0][0])


class CyanVisionWorklistCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = BenchStore(os.path.join(self.temp.name, "bench.db"))
        self.service = CyanVisionWorklistService(self.store, port=6004)

    def tearDown(self):
        self.temp.cleanup()

    def test_manual_dsr_layout_and_mllp_envelope(self):
        records = protocol.build_dsr(ORDER, QUERY, "DSR-18", "QUERY-17")
        fields = records[0].split("|")
        self.assertEqual(fields[2:6], ["", "", "CYPRESS", "CYANVISION"])
        self.assertEqual(fields[8:12], ["DSR^Q03", "DSR-18", "P", "2.3.1"])
        self.assertEqual(records[1], "MSA|AA|QUERY-17|Message accepted|||0|")
        self.assertEqual(records[3], "QAK|SR|OK|")
        self.assertEqual(records[4:6], QUERY[1:3])
        self.assertEqual(
            records[6:14],
            [
                "DSP|1||CYAN-DEMO-01|||",
                "DSP|2||Y|||",
                "DSP|3||MANEL|||",
                "DSP|4||APPELLE FODHIL|||",
                "DSP|5||F|||",
                "DSP|6||19800615000000|||",
                "DSP|7||1|||",
                "DSP|8||CRE|||",
            ],
        )
        self.assertEqual(records[-1], "DSC||")
        self.assertEqual(unframe(protocol.frame(records)), records)

    def test_dsp7_defaults_to_one_but_is_overridable_for_a_field_trial(self):
        default_records = protocol.build_dsr(ORDER, QUERY, "DSR-1", "QUERY-1")
        self.assertIn("DSP|7||1|||", default_records)

        overridden = protocol.build_dsr({**ORDER, "dsp7": "2"}, QUERY, "DSR-2", "QUERY-1")
        self.assertIn("DSP|7||2|||", overridden)
        self.assertIn("DSP|8||CRE|||", overridden)

    def test_web_api_stages_a_dsp7_override_for_a_controlled_trial(self):
        selectra = SelectraHostQueryServer(self.store, armed=False, embedded=True)
        client = create_app(self.store, selectra, self.service).test_client()
        staged = client.post(
            "/api/cyanvision/worklist",
            json={**ORDER, "test_code": "GPT", "dsp7": "2", "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(staged.status_code, 201)
        self.assertEqual(self.store.get_cyanvision_order(ORDER["sample_id"])["dsp7"], "2")

        connection = FakeConnection()
        self.service.handle_message(connection, QUERY)
        sent = unframe(connection.sent[0])
        self.assertIn("DSP|7||2|||", sent)
        self.assertIn("DSP|8||GPT|||", sent)

    def test_one_order_disarms_after_positive_ack(self):
        self.service.stage_and_arm(ORDER)
        connection = FakeConnection()
        self.assertTrue(self.service.handle_message(connection, QUERY))
        self.assertEqual(len(connection.sent), 1)
        sent = unframe(connection.sent[0])
        self.assertEqual(protocol.message_type(sent), "DSR^Q03")
        self.assertEqual(self.service.status()["status"], "waiting_for_ack")
        self.assertTrue(self.service.status()["armed"])

        matching_ack = [
            "MSH|^~\\&|CYPRESS|CYANVISION|||||ACK^Q03|A2|P|2.3.1",
            f"MSA|AA|{protocol.control_id(sent)}|Message accepted|||0|",
        ]
        self.service.handle_message(connection, matching_ack)
        status = self.service.status()
        self.assertFalse(status["armed"])
        self.assertFalse(status["pending_ack"])
        self.assertEqual(status["status"], "acknowledged")

    def test_ack_advances_pending_request_even_when_id_does_not_match(self):
        # Observed CYANVision firmware does not echo the DSR's MSH.10 back
        # in MSA.2 (it echoes the DSC continuation pointer, or sends an
        # unfilled "#parMessageId#" template). The loop is single-flight,
        # so any AA ACK received while a request is outstanding must still
        # be accepted, or the real unit stalls and drops the connection.
        self.service.stage_and_arm(ORDER)
        connection = FakeConnection()
        self.assertTrue(self.service.handle_message(connection, QUERY))
        self.assertEqual(self.service.status()["status"], "waiting_for_ack")

        mismatched_ack = [
            "MSH|^~\\&|CYPRESS|CYANVISION|||||ACK^Q03|#parMessageId#|P|2.3.1",
            "MSA|AA|2608000603|Message accepted|||0|",
        ]
        self.service.handle_message(connection, mismatched_ack)
        status = self.service.status()
        self.assertFalse(status["armed"])
        self.assertFalse(status["pending_ack"])
        self.assertEqual(status["status"], "acknowledged")

    def test_ack_ignored_when_no_request_is_pending(self):
        connection = FakeConnection()
        stray_ack = [
            "MSH|^~\\&|CYPRESS|CYANVISION|||||ACK^Q03|A1|P|2.3.1",
            "MSA|AA|SOME-ID|Message accepted|||0|",
        ]
        self.service.handle_message(connection, stray_ack)
        self.assertEqual(self.service.status()["status"], "empty")

    def test_connection_loss_keeps_order_armed_for_retry(self):
        self.service.stage_and_arm(ORDER)
        self.service.handle_message(FakeConnection(), QUERY)
        self.service.connection_closed()
        status = self.service.status()
        self.assertTrue(status["armed"])
        self.assertFalse(status["pending_ack"])
        self.assertEqual(status["status"], "armed")

    def test_connection_loss_does_not_auto_advance_clinical_orders(self):
        # source="manual" (this is a plain, non-trial worklist push), so a
        # dropped connection must never be treated as "checked" even with
        # auto-advance on - only source="trial" rows may be auto-cancelled.
        self.store.set_cyanvision_cre_trial_auto_advance(True)
        self.service.stage_and_arm(ORDER)
        self.service.handle_message(FakeConnection(), QUERY)
        self.service.connection_closed()
        saved = self.store.get_cyanvision_order(ORDER["sample_id"])
        self.assertTrue(saved["ready"])

    def test_connection_loss_auto_advances_trial_orders_when_enabled(self):
        trial_order = {**ORDER, "sample_id": "CYAN-TRIAL-AUTO"}
        self.store.upsert_cyanvision_order(trial_order, source="trial", ready=True)
        self.store.set_cyanvision_cre_trial_auto_advance(True)
        self.service.handle_message(FakeConnection(), QUERY)
        self.service.connection_closed()
        saved = self.store.get_cyanvision_order(trial_order["sample_id"])
        self.assertFalse(saved["ready"])

    def test_connection_loss_leaves_trial_order_ready_when_auto_advance_is_off(self):
        trial_order = {**ORDER, "sample_id": "CYAN-TRIAL-MANUAL"}
        self.store.upsert_cyanvision_order(trial_order, source="trial", ready=True)
        self.service.handle_message(FakeConnection(), QUERY)
        self.service.connection_closed()
        saved = self.store.get_cyanvision_order(trial_order["sample_id"])
        self.assertTrue(saved["ready"])

    def test_unarmed_query_returns_final_no_data_dataset(self):
        connection = FakeConnection()
        self.service.handle_message(connection, QUERY)
        records = unframe(connection.sent[0])
        self.assertIn("QAK|SR|NF|", records)
        self.assertFalse(any(record.startswith("DSP|") for record in records))
        self.assertEqual(records[-1], "DSC||")

    def test_legacy_order_without_program_id_is_rejected_not_sent(self):
        legacy = {**ORDER, "sample_id": "CYAN-LEGACY-01", "test_code": "UA"}
        self.store.upsert_cyanvision_order(legacy, source="api", ready=True)
        connection = FakeConnection()

        self.service.handle_message(connection, QUERY)

        records = unframe(connection.sent[0])
        self.assertIn("QAK|SR|NF|", records)
        self.assertFalse(any(record.startswith("DSP|") for record in records))
        saved = self.store.get_cyanvision_order("CYAN-LEGACY-01")
        self.assertEqual(saved["status"], "rejected")
        self.assertFalse(saved["ready"])
        self.assertIn("outbound Program ID", saved["last_error"])

    def test_web_api_validates_stages_and_disarms_one_order(self):
        selectra = SelectraHostQueryServer(self.store, armed=False, embedded=True)
        client = create_app(self.store, selectra, self.service).test_client()

        missing_confirmation = client.post("/api/cyanvision/worklist", json=ORDER)
        self.assertEqual(missing_confirmation.status_code, 400)
        invalid_ascii = client.post(
            "/api/cyanvision/worklist",
            json={**ORDER, "family_name": "HÉLÈNE", "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(invalid_ascii.status_code, 400)
        invalid_mllp_control = client.post(
            "/api/cyanvision/worklist",
            json={**ORDER, "sample_id": "BAD\u000bID", "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(invalid_mllp_control.status_code, 400)
        unknown_code = client.post(
            "/api/cyanvision/worklist",
            json={**ORDER, "test_code": "CRE-TYPO", "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(unknown_code.status_code, 400)
        self.assertIn("outbound Program ID", unknown_code.get_json()["error"])

        staged = client.post(
            "/api/cyanvision/worklist",
            json={**ORDER, "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(staged.status_code, 201)
        body = staged.get_json()
        self.assertTrue(body["armed"])
        self.assertEqual(
            {key: body["order"][key] for key in ORDER},
            ORDER,
        )
        self.assertEqual(body["response_preview"][-1], "DSC||")

        disarmed = client.delete("/api/cyanvision/worklist")
        self.assertEqual(disarmed.status_code, 200)
        self.assertFalse(disarmed.get_json()["armed"])

    def test_batch_stage_validates_and_delivers_multiple_program_types(self):
        selectra = SelectraHostQueryServer(self.store, armed=False, embedded=True)
        client = create_app(self.store, selectra, self.service).test_client()
        batch = [
            {**ORDER, "sample_id": "BATCH-01-ALP", "test_code": "ALP"},
            {**ORDER, "sample_id": "BATCH-02-CRE", "test_code": "CRE"},
            {**ORDER, "sample_id": "BATCH-03-GPT", "test_code": "GPT"},
            {**ORDER, "sample_id": "BATCH-04-LIPASE", "test_code": "LIPASE"},
        ]

        missing_confirmation = client.post("/api/cyanvision/worklist/batch", json={"orders": batch})
        self.assertEqual(missing_confirmation.status_code, 400)

        empty_batch = client.post(
            "/api/cyanvision/worklist/batch",
            json={"orders": [], "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(empty_batch.status_code, 400)

        duplicate_ids = client.post(
            "/api/cyanvision/worklist/batch",
            json={"orders": [batch[0], batch[0]], "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(duplicate_ids.status_code, 400)
        self.assertIn("duplicate", duplicate_ids.get_json()["error"])

        unknown_code = client.post(
            "/api/cyanvision/worklist/batch",
            json={
                "orders": [{**ORDER, "sample_id": "BATCH-BAD", "test_code": "UA"}],
                "confirmation": "ARM CYANVISION WORKLIST",
            },
        )
        self.assertEqual(unknown_code.status_code, 400)
        self.assertIn("BATCH-BAD", unknown_code.get_json()["error"])
        self.assertIsNone(self.store.get_cyanvision_order("BATCH-BAD"))

        staged = client.post(
            "/api/cyanvision/worklist/batch",
            json={"orders": batch, "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(staged.status_code, 201)
        self.assertEqual(staged.get_json()["staged"], 4)

        connection = FakeConnection()
        self.service.handle_message(connection, QUERY)
        first = unframe(connection.sent[0])
        self.assertIn("DSP|1||BATCH-01-ALP|||", first)
        self.assertIn("DSP|8||ALP|||", first)
        self.assertEqual(first[-1], "DSC|BATCH-02-CRE|")

        for expected_sample, expected_code, next_sample in (
            ("BATCH-02-CRE", "CRE", "BATCH-03-GPT"),
            ("BATCH-03-GPT", "GPT", "BATCH-04-LIPASE"),
            ("BATCH-04-LIPASE", "LIPASE", ""),
        ):
            control_id = protocol.control_id(unframe(connection.sent[-1]))
            self.service.handle_message(connection, [
                "MSH|^~\\&|CYPRESS|CYANVISION|||||ACK^Q03|ACK|P|2.3.1",
                f"MSA|AA|{control_id}|Message accepted|||0|",
            ])
            record = unframe(connection.sent[-1])
            self.assertIn(f"DSP|1||{expected_sample}|||", record)
            self.assertIn(f"DSP|8||{expected_code}|||", record)
            self.assertEqual(record[-1], f"DSC|{next_sample}|")

        for sample_id in ("BATCH-01-ALP", "BATCH-02-CRE", "BATCH-03-GPT"):
            self.assertFalse(self.store.get_cyanvision_order(sample_id)["ready"])
        self.assertTrue(self.store.get_cyanvision_order("BATCH-04-LIPASE")["ready"])

        pending_ack = client.post(
            "/api/cyanvision/worklist/batch",
            json={"orders": batch, "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(pending_ack.status_code, 409)

    def test_cre_trial_queue_uses_unique_names_and_manual_advancement(self):
        selectra = SelectraHostQueryServer(self.store, armed=False, embedded=True)
        client = create_app(self.store, selectra, self.service).test_client()

        unconfirmed = client.post("/api/cyanvision/cre-trials", json={})
        self.assertEqual(unconfirmed.status_code, 400)

        staged = client.post(
            "/api/cyanvision/cre-trials",
            json={"confirmation": "STAGE CYANVISION CRE TRIALS"},
        )
        self.assertEqual(staged.status_code, 201)
        payload = staged.get_json()
        self.assertEqual(payload["ready_count"], 8)
        self.assertEqual(payload["current"]["sample_id"], "JD123")
        self.assertEqual(payload["current"]["patient_name"], "Johnathana Does")
        self.assertEqual(payload["current"]["dsp8"], "GLUC")
        self.assertEqual(
            [entry["patient_name"] for entry in payload["entries"]],
            [
                "Johnathana Does",
                "TRIAL 01 CREA", "TRIAL 02 CRE", "TRIAL 03 Crea",
                "TRIAL 04 CREATININE", "TRIAL 05 NUM11",
                "TRIAL 06 NUM011", "TRIAL 07 BLANK",
            ],
        )

        first_connection = FakeConnection()
        self.service.handle_message(first_connection, QUERY)
        first = unframe(first_connection.sent[0])
        self.assertEqual(first[6:14], [
            "DSP|1||JD123|||",
            "DSP|2||Y|||",
            "DSP|3||Johnathana|||",
            "DSP|4||Does|||",
            "DSP|5||F|||",
            "DSP|6||19550604000000|||",
            "DSP|7||1|||",
            "DSP|8||GLUC|||",
        ])

        blocked = client.post(
            "/api/cyanvision/cre-trials/advance",
            json={"confirmation": "ADVANCE CYANVISION CRE TRIAL"},
        )
        self.assertEqual(blocked.status_code, 409)
        self.service.connection_closed()

        advanced = client.post(
            "/api/cyanvision/cre-trials/advance",
            json={"confirmation": "ADVANCE CYANVISION CRE TRIAL"},
        )
        self.assertEqual(advanced.status_code, 200)
        self.assertEqual(advanced.get_json()["ready_count"], 7)
        self.assertEqual(advanced.get_json()["current"]["sample_id"], "CV-01-CREA")
        self.assertEqual(
            self.store.get_cyanvision_order("JD123")["status"], "cancelled",
        )

        second_connection = FakeConnection()
        self.service.handle_message(second_connection, QUERY)
        second = unframe(second_connection.sent[0])
        self.assertIn("DSP|4||01 CREA|||", second)
        self.assertIn("DSP|8||CREA|||", second)
        self.service.connection_closed()

        cleared = client.delete("/api/cyanvision/cre-trials")
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.get_json()["ready_count"], 0)

    def test_cre_trial_queue_refuses_to_mix_with_clinical_ready_orders(self):
        selectra = SelectraHostQueryServer(self.store, armed=False, embedded=True)
        client = create_app(self.store, selectra, self.service).test_client()
        self.store.upsert_cyanvision_order(ORDER, source="api", ready=True)

        response = client.post(
            "/api/cyanvision/cre-trials",
            json={"confirmation": "STAGE CYANVISION CRE TRIALS"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("existing CYANVision", response.get_json()["error"])
        self.assertIsNone(self.store.get_cyanvision_order("JD123"))

    def test_leftover_trial_candidate_blocks_real_orders_instead_of_jumping_the_queue(self):
        """A trial run left ready from an earlier session must not silently
        cut in front of a real worklist: list_ready_cyanvision_orders()
        sorts by created_at, so an older, unfinished trial candidate would
        otherwise be served to the analyzer before today's real batch,
        exactly as happened in the field (CV-04-FULL / "CREATININE" was sent
        instead of a freshly staged demo batch, and the analyzer dropped the
        connection because that candidate's DSP.8 was never a confirmed
        value). Staging real orders must refuse instead of racing the trial.
        """
        selectra = SelectraHostQueryServer(self.store, armed=False, embedded=True)
        client = create_app(self.store, selectra, self.service).test_client()
        client.post(
            "/api/cyanvision/cre-trials",
            json={"confirmation": "STAGE CYANVISION CRE TRIALS"},
        )

        single = client.post(
            "/api/cyanvision/worklist",
            json={**ORDER, "confirmation": "ARM CYANVISION WORKLIST"},
        )
        self.assertEqual(single.status_code, 409)
        self.assertIn("trial", single.get_json()["error"])
        self.assertIsNone(self.store.get_cyanvision_order(ORDER["sample_id"]))

        batch = client.post(
            "/api/cyanvision/worklist/batch",
            json={
                "orders": [{**ORDER, "sample_id": "BATCH-DURING-TRIAL"}],
                "confirmation": "ARM CYANVISION WORKLIST",
            },
        )
        self.assertEqual(batch.status_code, 409)
        self.assertIn("trial", batch.get_json()["error"])
        self.assertIsNone(self.store.get_cyanvision_order("BATCH-DURING-TRIAL"))

        cleared = client.delete("/api/cyanvision/cre-trials")
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.get_json()["ready_count"], 0)

        retried = client.post(
            "/api/cyanvision/worklist/batch",
            json={
                "orders": [{**ORDER, "sample_id": "BATCH-DURING-TRIAL"}],
                "confirmation": "ARM CYANVISION WORKLIST",
            },
        )
        self.assertEqual(retried.status_code, 201)

        connection = FakeConnection()
        self.service.handle_message(connection, QUERY)
        sent = unframe(connection.sent[0])
        self.assertIn("DSP|1||BATCH-DURING-TRIAL|||", sent)

    @patch("selectra_host_query.app.pg.list_observed_test_codes")
    def test_web_api_lists_mapped_and_observed_cyanvision_codes(self, observed):
        observed.return_value = [
            {
                "code": "LIPASE", "display_name": "LIPASE",
                "last_seen": "2026-08-10T15:10:12", "source": "pending",
            },
            {
                "code": "ALP", "display_name": "Phosphatases alcalines",
                "last_seen": "2026-07-22T15:20:45", "source": "matched",
            },
        ]
        # Own mapping set: the server's mappings.py may map LIPASE.
        from labo_bridge import mapping_store, mappings as file_maps
        previous = mapping_store._backend
        mapping_store.set_backend(mapping_store.MemoryBackend(seed={
            "cyanvision": {"ALP": file_maps.CYANVISION_MAP["ALP"]},
        }))
        self.addCleanup(mapping_store.set_backend, previous)
        selectra = SelectraHostQueryServer(self.store, armed=False, embedded=True)
        client = create_app(self.store, selectra, self.service).test_client()
        response = client.get("/api/cyanvision/tests")
        self.assertEqual(response.status_code, 200)
        tests = {item["code"]: item for item in response.get_json()["tests"]}
        self.assertTrue(tests["ALP"]["mapped"])
        self.assertTrue(tests["ALP"]["observed"])
        self.assertEqual(tests["ALP"]["program_id"], "ALP")
        self.assertTrue(tests["LIPASE"]["observed"])
        self.assertFalse(tests["LIPASE"]["mapped"])
        self.assertEqual(tests["LIPASE"]["program_id"], "LIPASE")
        self.assertNotIn("UA", tests)

    def test_standalone_selectra_ui_reports_cyanvision_unavailable_without_error(self):
        selectra = SelectraHostQueryServer(self.store, armed=False, embedded=True)
        client = create_app(self.store, selectra).test_client()
        response = client.get("/api/cyanvision/worklist")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"available": False})

    def test_existing_cyanvision_port_dispatches_query_dsr_and_ack(self):
        self.service.stage_and_arm(ORDER)
        host_socket, instrument_socket = socket.socketpair()
        host_socket.settimeout(2)
        instrument_socket.settimeout(2)
        previous = server._cyanvision_worklist_service
        server.configure_cyanvision_worklist(self.service)

        def serve():
            with patch.object(server, "_write_session_file"):
                server._handle_hl7(
                    host_socket,
                    ("10.10.12.52", 50000),
                    server.MACHINES["cyanvision"],
                    "cyanvision",
                    quiet=True,
                )

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        try:
            instrument_socket.sendall(protocol.frame(QUERY))
            response = b""
            while hl7_mllp.B_FS not in response:
                response += instrument_socket.recv(4096)
            records = unframe(response)
            self.assertEqual(protocol.message_type(records), "DSR^Q03")
            self.assertFalse(any("ACK|" in record for record in records))

            response_id = protocol.control_id(records)
            ack = [
                "MSH|^~\\&|CYPRESS|CYANVISION|||||ACK^Q03|ACK-19|P|2.3.1",
                f"MSA|AA|{response_id}|Message accepted|||0|",
            ]
            instrument_socket.sendall(protocol.frame(ack))
            instrument_socket.shutdown(socket.SHUT_WR)
            worker.join(timeout=2)
        finally:
            instrument_socket.close()
            host_socket.close()
            server.configure_cyanvision_worklist(previous)

        self.assertFalse(worker.is_alive())
        self.assertEqual(self.service.status()["status"], "acknowledged")

    def test_continuation_control_ids_are_unique_and_within_cy014_limit(self):
        first = {**ORDER, "sample_id": "CYAN-CONTROL-001"}
        second = {**ORDER, "sample_id": "CYAN-CONTROL-002", "test_code": "ALP"}
        self.store.upsert_cyanvision_order(first, source="api", ready=True)
        self.store.upsert_cyanvision_order(second, source="api", ready=True)
        connection = FakeConnection()

        self.service.handle_message(connection, QUERY)
        first_records = unframe(connection.sent[0])
        first_id = protocol.control_id(first_records)
        self.assertEqual(len(first_id), 20)

        self.service.handle_message(connection, [
            "MSH|^~\\&|CYPRESS|CYANVISION|||||ACK^Q03|ACK-1|P|2.3.1",
            f"MSA|AA|{first_id}|Message accepted|||0|",
        ])
        second_records = unframe(connection.sent[1])
        second_id = protocol.control_id(second_records)
        self.assertEqual(len(second_id), 20)
        self.assertNotEqual(second_id, first_id)


if __name__ == "__main__":
    unittest.main()
