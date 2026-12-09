"""Tests for CLI commands and stdlib ThreadingHTTPServer HTTP endpoints."""

import json
import threading
import unittest
import urllib.request

from textile_loom_select.cli import (
    run_bench_command,
    run_demo_command,
    run_fault_replay_command,
)
from textile_loom_select.coordinator import TextileSelectionCoordinator
from textile_loom_select.http_api import TextileHttpDispatcher, create_http_server
from textile_loom_select.mill_order_wal import CraftRuleProfile
from textile_loom_select.vat_cancel_probe.service import generate_synthetic_craft_lots


class TestCliAndHttp(unittest.TestCase):
    def test_cli_demo_and_fault_replay_succeed_cleanly(self):
        demo_out = run_demo_command(db_path=":memory:")
        self.assertTrue(demo_out["parity_all_passed"])
        self.assertEqual(demo_out["rollback_target_epoch"], 1)
        self.assertEqual(demo_out["rolled_back_shards"], 1)

        fault_out = run_fault_replay_command()
        self.assertTrue(fault_out["all_faults_handled"])

    def test_cli_bench_reports_tracemalloc_metrics(self):
        bench_out = run_bench_command(items=150)
        self.assertEqual(bench_out["command"], "bench")
        self.assertEqual(bench_out["item_count"], 150)
        self.assertTrue(bench_out["linear_memory_ok"])
        self.assertGreater(bench_out["peak_memory_bytes"], 0)

    def test_http_healthz_routes_and_unknown_404(self):
        coord = TextileSelectionCoordinator(":memory:")
        try:
            dispatcher = TextileHttpDispatcher(coord)
            st_code, st_body = dispatcher.dispatch("GET", "/healthz")
            self.assertEqual(st_code, 200)
            self.assertEqual(st_body["status"], "ok")

            rt_code, rt_body = dispatcher.dispatch("GET", "/routes")
            self.assertEqual(rt_code, 200)
            paths = {r["path"] for r in rt_body["routes"]}
            self.assertIn("/api/v1/ingest-reduce", paths)

            nf_code, nf_body = dispatcher.dispatch("GET", "/no-such-endpoint")
            self.assertEqual(nf_code, 404)
            self.assertEqual(nf_body["error"], "route_not_found")
        finally:
            coord.close()

    def test_http_ingest_retract_and_probe_parity_endpoints(self):
        coord = TextileSelectionCoordinator(":memory:")
        try:
            dispatcher = TextileHttpDispatcher(coord)
            lots = [r.to_dict() for r in generate_synthetic_craft_lots(8, rule_epoch=1)]
            body = json.dumps(
                {
                    "shard_id": "http-s1",
                    "idempotency_key": "http-k1",
                    "records": lots,
                }
            ).encode("utf-8")
            code, res = dispatcher.dispatch("POST", "/api/v1/ingest-reduce", body)
            self.assertEqual(code, 200)
            self.assertGreater(len(res["ranking"]), 0)

            r_body = json.dumps({"order_id": lots[0]["order_id"]}).encode("utf-8")
            r_code, r_res = dispatcher.dispatch("POST", "/api/v1/retract-order", r_body)
            self.assertEqual(r_code, 200)
            self.assertEqual(r_res["retracted_shards"], 1)

            p_code, p_res = dispatcher.dispatch("GET", "/api/v1/probe/parity")
            self.assertEqual(p_code, 200)
            self.assertTrue(p_res["all_passed"])
        finally:
            coord.close()

    def test_http_rollback_and_conflict_status_codes(self):
        coord = TextileSelectionCoordinator(":memory:")
        try:
            dispatcher = TextileHttpDispatcher(coord)
            lots_v1 = [r.to_dict() for r in generate_synthetic_craft_lots(4, rule_epoch=1)]
            dispatcher.dispatch(
                "POST",
                "/api/v1/ingest-reduce",
                json.dumps({"shard_id": "s1", "idempotency_key": "k1", "records": lots_v1}).encode("utf-8"),
            )
            coord.activate_rule_version(CraftRuleProfile(rule_epoch=2))
            lots_v2 = [r.to_dict() for r in generate_synthetic_craft_lots(4, rule_epoch=2)]
            dispatcher.dispatch(
                "POST",
                "/api/v1/ingest-reduce",
                json.dumps({"shard_id": "s2", "idempotency_key": "k2", "records": lots_v2}).encode("utf-8"),
            )

            # Optimistic lock conflict with stale lock_rev=1
            c_code, _ = dispatcher.dispatch(
                "POST",
                "/api/v1/rules/rollback",
                json.dumps({"target_epoch": 1, "expected_lock_rev": 1}).encode("utf-8"),
            )
            self.assertEqual(c_code, 409)

            ok_code, ok_res = dispatcher.dispatch(
                "POST",
                "/api/v1/rules/rollback",
                json.dumps({"target_epoch": 1}).encode("utf-8"),
            )
            self.assertEqual(ok_code, 200)
            self.assertEqual(ok_res["target_rule_epoch"], 1)
        finally:
            coord.close()

    def test_ephemeral_port_threading_http_server_smoke(self):
        coord = TextileSelectionCoordinator(":memory:")
        server = create_http_server(coord, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(payload["status"], "ok")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            coord.close()


if __name__ == "__main__":
    unittest.main()
