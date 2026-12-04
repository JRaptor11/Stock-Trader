import csv
import io
import hashlib
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

try:
    from fastapi.testclient import TestClient
    from research.app import (
        app, health, runtime, runtime_diagnostics, _deprioritize_worker,
        DatasetAmbiguityError, _health_egress_usage, _restore_dataset,
        _upload_status_snapshot, _validate_restored_audit_state, _restore_durable_state,
        require_coordinator_ready,
    )
except ImportError:
    TestClient = None
    app = None
    runtime = None
    _upload_status_snapshot = None

from research.experiment_audit import append_job_trials


class _EgressStore:
    durable = True

    def __init__(self): self.calls = 0
    def egress_usage(self):
        self.calls += 1
        return {"used_bytes": 123}


@unittest.skipIf(_upload_status_snapshot is None, "FastAPI dependencies are not installed")
class HealthResponsivenessTests(unittest.TestCase):
    def test_mutations_wait_for_durable_recovery(self):
        with patch.object(runtime, "coordinator_ready", False), patch.object(
            runtime, "restore_error", None
        ):
            with self.assertRaisesRegex(Exception, "recovery is still in progress") as raised:
                require_coordinator_ready()
            self.assertEqual(503, raised.exception.status_code)
            self.assertEqual("10", raised.exception.headers["Retry-After"])

        with patch.object(runtime, "coordinator_ready", True):
            require_coordinator_ready()

    def test_public_health_never_reads_external_egress_storage(self):
        store=_EgressStore()
        with patch.object(runtime,"store",store),patch(
                "research.app._queued_job_count",side_effect=AssertionError("queue scan")):
            payload=health()
        self.assertEqual("ok",payload["status"])
        self.assertNotIn("r2_egress",payload)
        self.assertNotIn("queued_jobs",payload)
        self.assertEqual(0,store.calls)

    def test_health_egress_usage_is_cached(self):
        store=_EgressStore()
        with patch.object(runtime,"store",store),patch.object(runtime,"_health_egress_cache",None):
            self.assertEqual(123,_health_egress_usage()["used_bytes"])
            self.assertEqual(123,_health_egress_usage()["used_bytes"])
        self.assertEqual(1,store.calls)

    def test_authenticated_runtime_diagnostics_contains_slow_fields(self):
        store=_EgressStore()
        with patch.object(runtime,"store",store),patch.object(runtime,"coordinator_ready",True),patch(
                "research.app._queued_job_count",return_value=2):
            payload=runtime_diagnostics()
        self.assertEqual(2,payload["queued_jobs"])
        self.assertEqual(123,payload["r2_egress"]["used_bytes"])
        self.assertRegex(payload["python_version"], r"^\d+\.\d+\.\d+")
        self.assertTrue(payload["python_implementation"])

    def test_runtime_diagnostics_do_not_race_partial_restore(self):
        store = _EgressStore()
        with patch.object(runtime, "store", store), patch.object(runtime, "coordinator_ready", False), \
                patch.object(runtime, "restore_error", None), patch.object(runtime, "_restore_phases", {}), \
                patch("research.app.audit_integrity_summary", side_effect=AssertionError("premature audit read")), \
                patch("research.app._queued_job_count", side_effect=AssertionError("premature queue scan")):
            with runtime.restore_phase("restore_jobs") as progress:
                progress.update(objects_expected=10, objects_downloaded=2)
                payload = runtime_diagnostics()
                public = health()
            self.assertEqual("restoring", payload["experiment_audit"]["status"])
            self.assertIsNone(payload["queued_jobs"])
            self.assertIsNone(payload["r2_egress"])
            self.assertEqual(2, payload["coordinator_restore"]["active"]["objects_downloaded"])
            self.assertEqual("restore_jobs", public["coordinator_restore_phase"])
            self.assertNotIn("coordinator_restore", public)
            self.assertEqual(0, store.calls)

    def test_posix_worker_is_deprioritized(self):
        process=type("Process",(),{"pid":42})()
        with patch.object(os,"name","posix"),patch.object(os,"PRIO_PROCESS",0,create=True),patch.object(os,"setpriority",create=True) as setpriority:
            _deprioritize_worker(process)
        setpriority.assert_called_once_with(0,42,10)


class _SnapshotStore:
    durable = True

    def __init__(self, source: Path, *, fail=False):
        self.source = source
        self.fail = fail
        self.uploaded = None

    def upload_file(self, path, _key):
        # Simulate the live worker replacing the original status while the
        # coordinator uploads. The immutable snapshot must remain unchanged.
        self.source.write_text('{"status":"newer"}', encoding="utf-8")
        if self.fail:
            raise RuntimeError("transient upload failure")
        self.uploaded = Path(path).read_bytes()


@unittest.skipIf(_upload_status_snapshot is None, "FastAPI dependencies are not installed")
class StatusSnapshotTests(unittest.TestCase):
    def test_status_upload_uses_immutable_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = Path(directory) / "job.status.json"
            original = b'{"status":"running"}'
            status_path.write_bytes(original)
            store = _SnapshotStore(status_path)
            with patch.object(runtime, "store", store):
                digest = _upload_status_snapshot(
                    status_path, durable_key="status/job.status.json"
                )
            self.assertEqual(original, store.uploaded)
            self.assertEqual(hashlib.sha256(original).hexdigest(), digest)

    def test_status_upload_failure_is_nonfatal_and_retriable(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = Path(directory) / "job.status.json"
            status_path.write_text('{"status":"running"}', encoding="utf-8")
            store = _SnapshotStore(status_path, fail=True)
            with patch.object(runtime, "store", store):
                digest = _upload_status_snapshot(
                    status_path, durable_key="status/job.status.json",
                    previous_digest="previous",
                )
            self.assertEqual("previous", digest)


class _AmbiguousDatasetStore:
    durable = True

    def list_keys(self, _prefix=""):
        return [
            "datasets/" + "1" * 64 + "-bars.csv",
            "datasets/" + "2" * 64 + "-bars.csv",
        ]


@unittest.skipIf(_upload_status_snapshot is None, "FastAPI dependencies are not installed")
class AuditRecoveryTests(unittest.TestCase):
    def test_restore_times_each_category_and_retains_audit_validation(self):
        calls = []
        class Store:
            durable = True
            def list_keys(self, prefix):
                calls.append(("list", prefix))
                return {"status/": ["status/a.status.json", "status/notes.txt"],
                        "jobs/": ["jobs/a.json", "jobs/b.json"],
                        "audit/": ["audit/trial-ledger.jsonl", "audit/ignored.jsonl"]}[prefix]
            def download_file(self, key, target):
                calls.append(("download", key))
                return key != "jobs/b.json"
        def validate():
            calls.append(("validate", None))
        with patch.object(runtime, "store", Store()), patch.object(runtime, "_restore_phases", {}), \
                patch.object(runtime, "_restore_active", None), \
                patch("research.app._validate_restored_audit_state", side_effect=validate):
            _restore_durable_state()
            summary = runtime.restore_diagnostics()
        self.assertEqual([
            ("list", "status/"), ("download", "status/a.status.json"),
            ("list", "jobs/"), ("download", "jobs/a.json"), ("download", "jobs/b.json"),
            ("list", "audit/"), ("download", "audit/trial-ledger.jsonl"), ("validate", None),
        ], calls)
        phases = summary["phases"]
        self.assertIsNone(summary["active"])
        self.assertEqual({"restore_statuses", "restore_jobs", "restore_audit", "validate_audit"}, set(phases))
        self.assertEqual(2, phases["restore_jobs"]["objects_expected"])
        self.assertEqual(1, phases["restore_jobs"]["objects_downloaded"])
        self.assertEqual(1, phases["restore_jobs"]["objects_missing"])
        self.assertGreaterEqual(phases["restore_jobs"]["listing_seconds"], 0)
        self.assertGreaterEqual(phases["restore_jobs"]["download_seconds"], 0)
        self.assertEqual("complete", phases["validate_audit"]["status"])

    def test_audit_failure_is_recorded_and_still_propagates(self):
        store = type("LocalOnly", (), {"durable": False})()
        with patch.object(runtime, "store", store), patch.object(runtime, "_restore_phases", {}), \
                patch.object(runtime, "_restore_active", None), \
                patch("research.app._validate_restored_audit_state", side_effect=RuntimeError("test failure")):
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                _restore_durable_state()
            summary = runtime.restore_diagnostics()
        self.assertIsNone(summary["active"])
        self.assertEqual("failed", summary["phases"]["validate_audit"]["status"])

    def test_job_anchor_rejects_valid_prefix_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trial = root / "audit" / "trial-ledger.jsonl"
            first_job = {"job_id": "one", "bars_csv": "bars.csv"}
            first = append_job_trials(trial, first_job)
            prefix = trial.read_bytes()
            second_job = {"job_id": "two", "bars_csv": "bars.csv"}
            second = append_job_trials(trial, second_job)
            self.assertNotEqual(first["chain_sha256"], second["chain_sha256"])
            trial.write_bytes(prefix)
            (root / "jobs").mkdir()
            (root / "results").mkdir()
            (root / "jobs" / "two.json").write_text(json.dumps({
                **second_job,
                "_experiment_audit": {
                    "trial_chain_sha256": second["chain_sha256"],
                    "holdout_chain_sha256": None,
                },
            }), encoding="utf-8")
            with patch.object(runtime, "job_root", root / "jobs"), patch.object(
                runtime, "results_root", root / "results"
            ), patch.object(runtime, "audit_root", root / "audit"):
                with self.assertRaisesRegex(Exception, "rollback or truncation"):
                    _validate_restored_audit_state()

    def test_ambiguous_durable_filename_requires_expected_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(runtime, "data_root", Path(directory)), patch.object(
                runtime, "store", _AmbiguousDatasetStore()
            ):
                with self.assertRaisesRegex(DatasetAmbiguityError, "multiple durable datasets"):
                    _restore_dataset("bars.csv")


@unittest.skipIf(TestClient is None, "FastAPI test dependencies are not installed")
class ResearchAppTests(unittest.TestCase):
    token = "test-research-token-at-least-24-characters"

    def test_job_lookup_distinguishes_startup_miss_restored_record_and_real_miss(self):
        with tempfile.TemporaryDirectory() as directory:
            self._check_job_lookup_recovery(Path(directory))

    def _check_job_lookup_recovery(self, root):
        # Exercise the API during an intentionally controlled partial restore,
        # rather than waiting for a real R2 or launching a worker.
        client = TestClient(app)
        self.addCleanup(client.close)
        auth = {"Authorization": f"Bearer {self.token}"}
        (root / "loaded.status.json").write_text(
            json.dumps({"job_id": "loaded", "status": "complete"}), encoding="utf-8")
        with patch.object(runtime, "api_token", self.token), patch.object(runtime, "results_root", root), \
                patch.object(runtime, "coordinator_ready", False), patch.object(runtime, "restore_error", None):
            self.assertEqual(401, client.get("/api/jobs/missing").status_code)
            pending = client.get("/api/jobs/missing", headers=auth)
            self.assertEqual(503, pending.status_code)
            self.assertEqual("10", pending.headers["Retry-After"])
            self.assertIn("still in progress", pending.json()["detail"])
            loaded = client.get("/api/jobs/loaded", headers=auth)
            self.assertEqual(200, loaded.status_code)
            self.assertEqual("complete", loaded.json()["status"])
            with patch.object(runtime, "restore_error", "test restore failure"):
                failed = client.get("/api/jobs/missing", headers=auth)
                self.assertEqual(503, failed.status_code)
                self.assertIn("recovery failed", failed.json()["detail"])
            with patch.object(runtime, "coordinator_ready", True):
                missing = client.get("/api/jobs/missing", headers=auth)
                self.assertEqual(404, missing.status_code)
                self.assertNotIn("Retry-After", missing.headers)

    def test_guarded_job_missing_basis_is_rejected_before_dataset_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {
                "SERVICE_MODE": "historical_research",
                "BROKER_EXECUTION_ENABLED": "false",
                "RESEARCH_API_TOKEN": self.token,
                "RESEARCH_DATA_DIR": str(root / "data"),
                "RESEARCH_JOB_DIR": str(root / "jobs"),
                "RESEARCH_RESULTS_DIR": str(root / "results"),
            }
            with patch.dict(os.environ, env, clear=False), TestClient(app) as client:
                response = client.post(
                    "/api/jobs", headers={"Authorization": f"Bearer {self.token}"},
                    json={"job_id": "guard-rejection", "engine": "tier1_etf_daily_guarded_v1",
                          "bars_csv": "unavailable.csv", "dataset_sha256": {"bars_csv": "f" * 64}},
                )
                self.assertEqual(400, response.status_code)
                self.assertIn("price_basis", response.json()["detail"])
                self.assertFalse((root / "jobs" / "guard-rejection.json").exists())

    def _bars(self) -> bytes:
        stream = io.StringIO()
        fields = ["timestamp", "symbol", "open", "high", "low", "close", "volume", "trade_count", "vwap"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        start = datetime(2026, 1, 5, 14, 30, tzinfo=timezone.utc)
        for index in range(76):
            for symbol, offset in (("AAA", 0.0), ("BBB", 10.0)):
                price = 100.0 + offset + index * 0.05
                writer.writerow({
                    "timestamp": (start + timedelta(minutes=5 * index)).isoformat(),
                    "symbol": symbol, "open": price, "high": price + 0.1,
                    "low": price - 0.1, "close": price + 0.02,
                    "volume": 1000, "trade_count": 100, "vwap": price,
                })
        return stream.getvalue().encode("utf-8")

    def test_authenticated_dataset_job_and_download_lifecycle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {
                "SERVICE_MODE": "historical_research",
                "BROKER_EXECUTION_ENABLED": "false",
                "RESEARCH_API_TOKEN": self.token,
                "RESEARCH_DATA_DIR": str(root / "data"),
                "RESEARCH_JOB_DIR": str(root / "jobs"),
                "RESEARCH_RESULTS_DIR": str(root / "results"),
            }
            with patch.dict(os.environ, env, clear=False), TestClient(app) as client:
                self.assertEqual(client.get("/healthz").status_code, 200)
                self.assertEqual(client.get("/api/public/uptime-health").status_code, 200)
                self.assertEqual(client.head("/api/public/uptime-health").status_code, 200)
                self.assertEqual(client.get("/api/jobs").status_code, 401)
                headers = {"Authorization": f"Bearer {self.token}"}
                runtime_report = client.get("/api/diagnostics/runtime", headers=headers)
                self.assertEqual(200, runtime_report.status_code)
                restore = runtime_report.json()["coordinator_restore"]
                self.assertIsNone(restore["active"])
                self.assertEqual({"validate_audit", "recover_interrupted_job"}, set(restore["phases"]))
                self.assertTrue(all(step["status"] == "complete" for step in restore["phases"].values()))
                uploaded = client.put(
                    "/api/datasets/bars.csv", content=self._bars(), headers=headers,
                )
                self.assertEqual(uploaded.status_code, 200, uploaded.text)
                submitted = client.post("/api/jobs", headers=headers, json={
                    "job_id": "api-smoke", "bars_csv": "bars.csv",
                    "replay_config": {
                        "warmup_bars": 61, "min_train_sessions": 1,
                        "test_sessions": 1, "require_benchmark": False,
                    },
                })
                self.assertEqual(submitted.status_code, 202, submitted.text)
                audit = submitted.json()["experiment_audit"]
                self.assertTrue(audit["trial_chain_sha256"])
                self.assertEqual(1, audit["trial_records_added"])
                self.assertFalse(audit["variant_enumeration_complete"])
                self.assertTrue(runtime.trial_ledger_path.is_file())
                # Windows CI and instrumented replay builds can spend more than
                # ten seconds finalizing diagnostics. Never tear down the test
                # directory while the subprocess still owns spill files.
                deadline = time.monotonic() + 60
                payload = {}
                while time.monotonic() < deadline:
                    response = client.get("/api/jobs/api-smoke", headers=headers)
                    if response.status_code == 200:
                        payload = response.json()
                        if payload.get("status") in {"complete", "failed"} and payload.get("archive"):
                            break
                    time.sleep(0.05)
                self.assertEqual(payload.get("status"), "complete", payload)
                downloaded = client.get("/api/jobs/api-smoke/download", headers=headers)
                self.assertEqual(downloaded.status_code, 200)
                self.assertTrue(downloaded.content.startswith(b"PK"))
                coordinator_deadline=time.monotonic()+10
                while runtime.active_job_id is not None and time.monotonic()<coordinator_deadline:
                    time.sleep(.05)
                self.assertIsNone(runtime.active_job_id,"coordinator did not finish final status handling")
            runtime.active_job_id = None

    def test_job_acceptance_rejects_reused_holdout_before_queueing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {
                "SERVICE_MODE": "historical_research",
                "BROKER_EXECUTION_ENABLED": "false",
                "RESEARCH_API_TOKEN": self.token,
                "RESEARCH_DATA_DIR": str(root / "data"),
                "RESEARCH_JOB_DIR": str(root / "jobs"),
                "RESEARCH_RESULTS_DIR": str(root / "results"),
            }
            with patch.dict(os.environ, env, clear=False), TestClient(app) as client:
                headers = {"Authorization": f"Bearer {self.token}"}
                uploaded = client.put(
                    "/api/datasets/bars.csv", content=self._bars(), headers=headers,
                )
                self.assertEqual(200, uploaded.status_code, uploaded.text)

                def job(job_id, consumer_id, start_date, end_date):
                    return {
                        "job_id": job_id, "bars_csv": "bars.csv",
                        "experiment": {
                            "hypothesis_id": "AUDIT_ACCEPTANCE_TEST",
                            "holdout_consumption": {
                                "holdout_id": f"holdout-{job_id}",
                                "consumer_id": consumer_id,
                                "dataset_id": "bars", "universe_id": "test-universe",
                                "frequency": "5m", "start_date": start_date,
                                "end_date": end_date, "purpose": "locked validation",
                            },
                        },
                    }

                with patch("research.app._start_next_job"):
                    first = client.post(
                        "/api/jobs", headers=headers,
                        json=job("audit-one", "study-one", "2026-01-01", "2026-06-30"),
                    )
                    second = client.post(
                        "/api/jobs", headers=headers,
                        json=job("audit-two", "study-two", "2026-06-01", "2026-12-31"),
                    )
                self.assertEqual(202, first.status_code, first.text)
                self.assertEqual(409, second.status_code, second.text)
                self.assertIn("study-one", second.json()["detail"])
                self.assertFalse((runtime.job_root / "audit-two.json").exists())
                self.assertTrue(runtime.holdout_registry_path.is_file())
            runtime.active_job_id = None

    def test_job_audit_binds_exact_dataset_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {
                "SERVICE_MODE": "historical_research",
                "BROKER_EXECUTION_ENABLED": "false",
                "RESEARCH_API_TOKEN": self.token,
                "RESEARCH_DATA_DIR": str(root / "data"),
                "RESEARCH_JOB_DIR": str(root / "jobs"),
                "RESEARCH_RESULTS_DIR": str(root / "results"),
            }
            with patch.dict(os.environ, env, clear=False), TestClient(app) as client:
                headers = {"Authorization": f"Bearer {self.token}"}
                uploaded = client.put(
                    "/api/datasets/bars.csv", content=self._bars(), headers=headers,
                )
                self.assertEqual(200, uploaded.status_code, uploaded.text)
                digest = uploaded.json()["sha256"]
                with patch("research.app._start_next_job"):
                    response = client.post("/api/jobs", headers=headers, json={
                        "job_id": "dataset-bound", "bars_csv": "bars.csv",
                    })
                self.assertEqual(202, response.status_code, response.text)
                durable_job = json.loads(
                    (runtime.job_root / "dataset-bound.json").read_text(encoding="utf-8")
                )
                self.assertEqual(digest, durable_job["dataset_sha256"]["bars_csv"])
                self.assertEqual(
                    response.json()["experiment_audit"]["trial_chain_sha256"],
                    durable_job["_experiment_audit"]["trial_chain_sha256"],
                )
                with patch("research.app._start_next_job"):
                    retried = client.post("/api/jobs", headers=headers, json={
                        "job_id": "dataset-bound", "bars_csv": "bars.csv",
                    })
                self.assertEqual(202, retried.status_code, retried.text)
                self.assertTrue(retried.json()["idempotent_retry"])
                self.assertEqual(
                    response.json()["experiment_audit"]["trial_chain_sha256"],
                    retried.json()["experiment_audit"]["trial_chain_sha256"],
                )

                with patch("research.app._start_next_job"):
                    mismatch = client.post("/api/jobs", headers=headers, json={
                        "job_id": "dataset-mismatch", "bars_csv": "bars.csv",
                        "dataset_sha256": {"bars_csv": "0" * 64},
                    })
                self.assertEqual(409, mismatch.status_code, mismatch.text)
                self.assertFalse((runtime.job_root / "dataset-mismatch.json").exists())
            runtime.active_job_id = None

    def test_research_app_refuses_execution_enabled(self):
        with patch.dict(os.environ, {
            "SERVICE_MODE": "historical_research",
            "BROKER_EXECUTION_ENABLED": "true",
            "RESEARCH_API_TOKEN": self.token,
        }, clear=False):
            with self.assertRaises(RuntimeError):
                runtime.initialize()
        runtime.active_job_id = None

    def test_shadow_endpoint_is_authenticated_and_broker_free(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {"SERVICE_MODE": "historical_research",
                   "BROKER_EXECUTION_ENABLED": "false",
                   "RESEARCH_API_TOKEN": self.token,
                   "RESEARCH_DATA_DIR": str(root / "data"),
                   "RESEARCH_JOB_DIR": str(root / "jobs"),
                   "RESEARCH_RESULTS_DIR": str(root / "results")}
            with patch.dict(os.environ, env, clear=False), TestClient(app) as client:
                self.assertEqual(401, client.get("/api/shadow/status").status_code)
                headers = {"Authorization": f"Bearer {self.token}"}
                status_response = client.get("/api/shadow/status", headers=headers)
                self.assertEqual(200, status_response.status_code)
                self.assertFalse(status_response.json()["broker_orders_enabled"])
                self.assertEqual(
                    401, client.post("/api/shadow/readiness", json={}).status_code
                )
                readiness = client.post("/api/shadow/readiness", headers=headers, json={})
                self.assertEqual(400, readiness.status_code)
                bad = client.post("/api/shadow/sessions", headers=headers, json={})
                self.assertEqual(400, bad.status_code)
            runtime.shadow_coordinator = None

    def test_supersede_retires_nonrunning_job_and_preserves_audit_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {
                "SERVICE_MODE": "historical_research",
                "BROKER_EXECUTION_ENABLED": "false",
                "RESEARCH_API_TOKEN": self.token,
                "RESEARCH_DATA_DIR": str(root / "data"),
                "RESEARCH_JOB_DIR": str(root / "jobs"),
                "RESEARCH_RESULTS_DIR": str(root / "results"),
            }
            with patch.dict(os.environ, env, clear=False), TestClient(app) as client:
                headers = {"Authorization": f"Bearer {self.token}"}
                status_path = runtime.results_root / "obsolete.status.json"
                status_path.write_text(json.dumps({
                    "job_id": "obsolete", "status": "retry_wait",
                    "blocks_queue": False,
                    "next_retry_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                }), encoding="utf-8")
                response = client.post("/api/jobs/obsolete/supersede", headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                payload = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(payload["status"], "superseded")
                self.assertIsNone(payload["next_retry_at"])
                self.assertIn("superseded_at", payload)
            runtime.active_job_id = None

    def test_manual_retry_preserves_job_id_and_resets_automatic_retry_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {
                "SERVICE_MODE": "historical_research",
                "BROKER_EXECUTION_ENABLED": "false",
                "RESEARCH_API_TOKEN": self.token,
                "RESEARCH_DATA_DIR": str(root / "data"),
                "RESEARCH_JOB_DIR": str(root / "jobs"),
                "RESEARCH_RESULTS_DIR": str(root / "results"),
            }
            with patch.dict(os.environ, env, clear=False), TestClient(app) as client:
                headers = {"Authorization": f"Bearer {self.token}"}
                (runtime.job_root / "failed-job.json").write_text(json.dumps({
                    "job_id": "failed-job", "bars_csv": "bars.csv",
                }), encoding="utf-8")
                status_path = runtime.results_root / "failed-job.status.json"
                status_path.write_text(json.dumps({
                    "job_id": "failed-job", "status": "failed",
                    "attempt_count": 4, "blocks_queue": True,
                    "error": "restart allowance exhausted",
                    "failure_class": "interrupted_service_restart",
                    "queued_at": "2026-08-25T00:00:00+00:00",
                }), encoding="utf-8")
                with patch("research.app._start_next_job"):
                    response = client.post("/api/jobs/failed-job/retry", headers=headers)
                self.assertEqual(200, response.status_code, response.text)
                payload = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual("queued", payload["status"])
                self.assertEqual(0, payload["attempt_count"])
                self.assertEqual(4, payload["lifetime_attempt_count"])
                self.assertEqual(1, payload["manual_retry_count"])
                self.assertFalse(payload["blocks_queue"])
                self.assertEqual(runtime.maximum_retries, payload["retries_remaining"])
                self.assertEqual(
                    "restart allowance exhausted", payload["last_failure"]["error"]
                )
            runtime.active_job_id = None


if __name__ == "__main__":
    unittest.main()
