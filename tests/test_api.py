import base64
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.api.main as api_module
from app.core.config import Settings


class FakeRepo:
    def __init__(self):
        self.run = None
        self.dispatch = None
        self.events = []

    def init_db(self):
        return None

    def list_run_events(self, run_id, *, limit=100, owner_id=None, include_all=False):
        if not self.run or self.run.get("run_id") != run_id:
            return []
        if not include_all and owner_id is not None and self.run.get("owner_id") != owner_id:
            return []
        return list(self.events)[-limit:]

    def create_pending_run(self, workflow, owner_id="legacy"):
        requires_approval = workflow in {"content", "outreach"}
        self.run = {
            "run_id": "11111111-1111-1111-1111-111111111111",
            "owner_id": owner_id,
            "workflow": workflow,
            "status": "awaiting_approval" if requires_approval else "queued",
            "resume_status": None,
            "output": (
                {
                    "posts": [
                        {"topic": "AI operations", "channel": channel, "draft": f"Draft {index}"}
                        for index, channel in enumerate(("linkedin", "x"))
                    ] if workflow == "content" else [],
                    "approval": {
                        "status": "pending",
                        "action": "send_outreach" if workflow == "outreach" else "publish_content",
                        "title": "Review requested",
                        "summary": "Test approval request",
                        "items": [
                            {"topic": "AI operations", "channel": channel, "draft": f"Draft {index}", "approval_status": "pending"}
                            for index, channel in enumerate(("linkedin", "x"))
                        ] if workflow == "content" else [],
                        "approved_count": 0,
                        "rejected_count": 0,
                        "pending_count": 2 if workflow == "content" else 0,
                        "total_count": 2 if workflow == "content" else 0,
                    },
                }
                if requires_approval else {}
            ),
            "evidence": [],
            "duration_ms": 0,
            "created_at": datetime.now(UTC),
            "usage": None,
            "warnings": [],
        }
        self.dispatch = None
        self.rq_dispatch = None
        return self.run["run_id"]

    def ensure_pending_run(self, run_id, workflow, owner_id, request_fingerprint=None):
        if self.run and self.run["run_id"] == run_id:
            if self.run["workflow"] != workflow or self.run["owner_id"] != owner_id:
                raise ValueError("Workflow run scope does not match the existing run.")
            if self.request_fingerprint != request_fingerprint:
                raise ValueError("Idempotency key was already used with a different request payload.")
            return False
        self.request_fingerprint = request_fingerprint
        self.run = {
            "run_id": run_id,
            "owner_id": owner_id,
            "workflow": workflow,
            "status": "queued",
            "resume_status": None,
            "output": {},
            "evidence": [],
            "duration_ms": 0,
            "created_at": datetime.now(UTC),
            "usage": None,
            "warnings": [],
        }
        self.dispatch = None
        self.rq_dispatch = None
        return True

    def prepare_qstash_dispatch(self, run_id, payload):
        if not self.run or self.run["run_id"] != run_id or self.run["status"] != "queued":
            raise ValueError("Only queued runs can be dispatched.")
        generation = (self.dispatch or {}).get("generation", 0) + 1
        payload["dispatch_generation"] = generation
        self.dispatch = {
            "payload": json.loads(json.dumps(payload)),
            "message_id": None,
            "generation": generation,
            "pending_result": None,
        }
        return generation

    def prepare_rq_dispatch(self, run_id, payload):
        if not self.run or self.run["run_id"] != run_id or self.run["status"] not in {"queued", "awaiting_approval"}:
            raise ValueError("Only queued runs can be dispatched.")
        generation = (self.rq_dispatch or {}).get("generation", 0) + 1
        payload["dispatch_generation"] = generation
        self.rq_dispatch = {
            "payload": json.loads(json.dumps(payload)),
            "job_id": None,
            "generation": generation,
            "pending_result": None,
        }
        return generation

    def set_rq_job_id(self, run_id, generation, job_id):
        if not self.run or self.run["run_id"] != run_id or not self.rq_dispatch:
            return False
        if self.rq_dispatch["generation"] != generation:
            return False
        self.rq_dispatch["job_id"] = job_id
        return True

    def get_rq_dispatch(self, run_id):
        if not self.run or self.run["run_id"] != run_id:
            return None
        return dict(self.rq_dispatch) if self.rq_dispatch else None

    def restore_qstash_dispatch(self, run_id, payload):
        if not self.run or self.run["run_id"] != run_id:
            raise KeyError("Run not found")
        generation = payload["dispatch_generation"]
        if not self.dispatch or generation > self.dispatch["generation"]:
            self.dispatch = {
                "payload": dict(payload),
                "message_id": None,
                "generation": generation,
                "pending_result": None,
            }

    def set_qstash_message_id(self, run_id, generation, message_id):
        if not self.run or self.run["run_id"] != run_id or not self.dispatch:
            return False
        if self.dispatch["generation"] != generation:
            return False
        self.dispatch["message_id"] = message_id
        return True

    def get_qstash_dispatch(self, run_id):
        if not self.run or self.run["run_id"] != run_id:
            return None
        return dict(self.dispatch) if self.dispatch else None

    def claim_qstash_run(self, run_id, generation):
        if not self.run or self.run["run_id"] != run_id:
            return "missing"
        if not self.dispatch or self.dispatch["generation"] != generation:
            return "superseded"
        if self.run["status"] != "queued":
            return self.run["status"]
        self.run["status"] = "running"
        return "claimed"

    def save_paused_result(self, run_id, result):
        if not self.run or self.run["run_id"] != run_id or self.run["status"] != "paused":
            return False
        self.dispatch["pending_result"] = dict(result)
        return True

    def take_pending_result(self, run_id):
        if not self.run or self.run["run_id"] != run_id or not self.dispatch:
            return None
        result = self.dispatch.get("pending_result")
        self.dispatch["pending_result"] = None
        return result

    def fail_run_if_active(self, result):
        if not self.run or self.run["run_id"] != result["run_id"]:
            return False
        if self.run["status"] == "paused":
            self.dispatch["pending_result"] = dict(result)
            return True
        if self.run["status"] not in {"queued", "running"}:
            return False
        self.run.update({
            "status": "failed",
            "output": result.get("output", {}),
            "evidence": result.get("evidence", []),
            "duration_ms": result.get("duration_ms", 0),
            "usage": result.get("usage"),
            "warnings": result.get("warnings", []),
        })
        return True

    def mark_running(self, run_id):
        if self.run and self.run["run_id"] == run_id and self.run["status"] == "queued":
            self.run["status"] = "running"

    def pause_run(self, run_id):
        if not self.run or self.run["run_id"] != run_id or self.run["status"] not in {"queued", "running"}:
            return False
        self.run["resume_status"] = self.run["status"]
        self.run["status"] = "paused"
        return True

    def resume_run(self, run_id):
        if not self.run or self.run["run_id"] != run_id or self.run["status"] != "paused":
            return False
        self.run["status"] = self.run.pop("resume_status", None) or "queued"
        return True

    def stop_run(self, run_id):
        if not self.run or self.run["run_id"] != run_id or self.run["status"] not in {"queued", "running", "paused"}:
            return False
        self.run["status"] = "cancelled"
        self.run["resume_status"] = None
        self.run["output"] = {"error": "Workflow was stopped by the user."}
        self.run["warnings"] = ["Execution was canceled by the user."]
        return True

    def save_result(self, result):
        if not self.run or self.run["run_id"] != result["run_id"]:
            raise KeyError("Run not found")
        if self.run["status"] not in {"queued", "running"}:
            return
        self.run.update({
            "status": result["status"],
            "output": result.get("output", {}),
            "evidence": result.get("evidence", []),
            "duration_ms": result.get("duration_ms", 0),
            "usage": result.get("usage"),
            "warnings": result.get("warnings", []),
        })

    def get_run(self, run_id, *, owner_id=None, include_all=False):
        if not self.run or self.run["run_id"] != run_id:
            return None
        if not include_all and owner_id is not None and self.run.get("owner_id", "legacy") != owner_id:
            return None
        return dict(self.run)

    def list_runs(self, limit, *, owner_id=None, include_all=False):
        if not self.run:
            return []
        if not include_all and owner_id is not None and self.run.get("owner_id", "legacy") != owner_id:
            return []
        return [dict(self.run)][:limit]

    def clear_history(self):
        self.run = None
        self.dispatch = None
        return 1

    def metrics(self):
        status = (self.run or {}).get("status")
        return {
            "workflow_runs_total": int(bool(self.run)),
            "workflow_runs_completed": int(status == "completed"),
            "workflow_runs_failed": int(status == "failed"),
            "workflow_runs_queued": int(status == "queued"),
            "workflow_runs_running": int(status == "running"),
            "workflow_approvals_total": 0,
            "workflow_approvals_approved": 0,
        }

    def create_approval(self, run_id, decision, reviewer, note, *, item_index=None):
        if not self.run or self.run["status"] != "awaiting_approval":
            raise ValueError("This run is no longer awaiting approval")
        approval_request = self.run["output"].setdefault("approval", {})
        approval_id = "22222222-2222-2222-2222-222222222222"
        if self.run["workflow"] == "content":
            if item_index is None:
                raise ValueError("Content drafts must be approved individually")
            items = approval_request["items"]
            if item_index >= len(items):
                raise ValueError("Content draft item_index is out of range")
            item = items[item_index]
            if item.get("approval_status") != "pending":
                raise ValueError("This content draft has already been reviewed")
            item.update({"approval_status": decision, "reviewer": reviewer, "note": note})
            posts = self.run["output"].get("posts", [])
            if item_index < len(posts):
                posts[item_index]["approval_status"] = decision
            statuses = [draft.get("approval_status", "pending") for draft in items]
            approved = statuses.count("approved")
            rejected = statuses.count("rejected")
            pending = len(statuses) - approved - rejected
            approval_request.update({"approved_count": approved, "rejected_count": rejected, "pending_count": pending})
            if pending == 0:
                final_decision = "approved" if rejected == 0 else "rejected"
                approval_request.update({"status": final_decision, "decision": final_decision, "execution_status": "not_configured"})
                self.run["status"] = "completed" if final_decision == "approved" else "rejected"
        else:
            if item_index is not None:
                raise ValueError("item_index is only supported for content drafts")
            self.run["status"] = decision
            approval_request.update({"status": decision, "decision": decision, "reviewer": reviewer, "note": note, "execution_status": "not_configured"})
        return {
            "approval_id": approval_id,
            "run_id": run_id,
            "decision": decision,
            "reviewer": reviewer,
            "note": note,
            "decided_at": datetime.now(UTC),
            "item_index": item_index,
        }



class FakeQueue:
    last_enqueue = None

    def enqueue(self, *args, **kwargs):
        type(self).last_enqueue = {"args": args, "kwargs": dict(kwargs)}
        return SimpleNamespace(id=kwargs.get("job_id"), get_status=lambda refresh=True: "queued")

    def fetch_job(self, job_id):
        if type(self).last_enqueue and type(self).last_enqueue["kwargs"].get("job_id") == job_id:
            return SimpleNamespace(get_status=lambda refresh=True: "queued")
        return None


api_module.repo = FakeRepo()
api_module.queue = lambda: FakeQueue()
client = TestClient(api_module.app)


def _qstash_envelope(run_id="11111111-1111-1111-1111-111111111111", owner_id="owner-1"):
    return {
        "run_id": run_id,
        "workflow": "competitor",
        "payload": {"competitors": ["AI"]},
        "owner_id": owner_id,
        "dispatch_generation": 1,
        "gateway_token_ciphertext": None,
        "gateway_token_ttl_seconds": None,
    }


def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_queue_workflow():
    response = client.post(
        "/api/v1/runs",
        json={"workflow": "competitor", "payload": {"competitors": ["AI"]}},
    )
    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert FakeQueue.last_enqueue["kwargs"]["job_timeout"] == api_module.settings.workflow_job_timeout_seconds


def test_qstash_publish_uses_plain_http_delivery_and_failure_callback(monkeypatch):
    import asyncio

    captured = {}

    class FakeResponse:
        status_code = 200

        @staticmethod
        def json():
            return {"messageId": "msg_flowpilot_test"}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured["client_options"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def post(self, url, *, headers, json):
            captured.update({"url": url, "headers": headers, "body": json})
            return FakeResponse()

    monkeypatch.setattr(api_module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(api_module.settings, "qstash_url", "https://qstash-eu-central-1.upstash.io")
    monkeypatch.setattr(api_module.settings, "qstash_token", "private-qstash-token")
    monkeypatch.setattr(api_module.settings, "upstash_workflow_url", "https://flowpilot.example.com")

    envelope = _qstash_envelope()
    result = asyncio.run(api_module._publish_qstash_message(envelope, envelope["run_id"], 1))

    assert result == "msg_flowpilot_test"
    assert captured["url"] == (
        "https://qstash-eu-central-1.upstash.io/v2/publish/"
        "https://flowpilot.example.com/internal/qstash/execute"
    )
    assert captured["headers"]["Authorization"] == "Bearer private-qstash-token"
    assert captured["headers"]["Upstash-Retries"] == "0"
    assert captured["headers"]["Upstash-Timeout"] == "14m"
    assert captured["headers"]["Upstash-Failure-Callback"] == (
        "https://flowpilot.example.com/internal/qstash/failure"
    )
    assert captured["headers"]["Upstash-Flow-Control-Key"] == "flowpilot-global"
    assert captured["headers"]["Upstash-Deduplication-Id"] == (
        "flowpilot-11111111-1111-1111-1111-111111111111-1"
    )
    assert captured["body"]["dispatch_generation"] == 1
    assert captured["client_options"]["trust_env"] is False


def test_qstash_publish_sanitizes_rejection_details(monkeypatch):
    import asyncio

    class FakeResponse:
        status_code = 400

        @staticmethod
        def json():
            return {"error": "Authorization: Bearer sensitive-qstash-value; invalid flow-control header"}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def post(self, url, *, headers, json):
            return FakeResponse()

    monkeypatch.setattr(api_module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(api_module.settings, "qstash_url", "https://qstash-eu-central-1.upstash.io")
    monkeypatch.setattr(api_module.settings, "qstash_token", "private-qstash-token")
    monkeypatch.setattr(api_module.settings, "upstash_workflow_url", "https://flowpilot.example.com")

    with pytest.raises(RuntimeError) as exc:
        asyncio.run(api_module._publish_qstash_message(_qstash_envelope(), "11111111-1111-1111-1111-111111111111", 1))

    assert "HTTP 400" in str(exc.value)
    assert "invalid flow-control header" in str(exc.value)
    assert "sensitive-qstash-value" not in str(exc.value)
    assert "private-qstash-token" not in str(exc.value)


def test_qstash_dispatch_encrypts_byok_before_publishing(monkeypatch):
    captured = {}

    async def fake_publish(envelope, run_id, generation):
        captured["envelope"] = dict(envelope)
        captured["run_id"] = run_id
        captured["generation"] = generation
        return "msg_flowpilot_test"

    class FakeVault:
        def __init__(self, key, ttl_seconds):
            captured["vault_ttl"] = ttl_seconds

        def encrypt(self, token):
            captured["raw_token_seen_by_vault"] = token
            return b"encrypted-ciphertext"

    monkeypatch.setattr(api_module, "_publish_qstash_message", fake_publish)
    monkeypatch.setattr(api_module, "GatewayCredentialVault", FakeVault)
    monkeypatch.setattr(
        api_module,
        "verify_flowpilot_gateway_session",
        lambda token: api_module.GatewaySessionLifetime(720, "a" * 64),
    )
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", True)
    monkeypatch.setattr(api_module.settings, "gateway_job_credential_encryption_key", "test-fernet-key")
    fake_repo = FakeRepo()
    monkeypatch.setattr(api_module, "repo", fake_repo)

    raw_token = "raw-bearer-secret"
    response = client.post(
        "/api/v1/runs",
        headers={"X-LLM-Gateway-Token": raw_token},
        json={"workflow": "competitor", "payload": {"competitors": ["AI"]}},
    )

    assert response.status_code == 202
    assert captured["raw_token_seen_by_vault"] == raw_token
    assert captured["vault_ttl"] == 720
    assert captured["envelope"]["gateway_token_ciphertext"] == "ZW5jcnlwdGVkLWNpcGhlcnRleHQ="
    assert captured["envelope"]["dispatch_generation"] == 1
    assert raw_token not in repr(captured["envelope"])
    assert fake_repo.dispatch["message_id"] == "msg_flowpilot_test"
    assert response.json()["status"] == "queued"


def test_qstash_dispatch_failure_marks_run_failed(monkeypatch):
    async def fail_publish(envelope, run_id, generation):
        raise RuntimeError("private provider or QStash response must not be surfaced")

    monkeypatch.setattr(api_module, "_publish_qstash_message", fail_publish)
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", True)
    fake_repo = FakeRepo()
    monkeypatch.setattr(api_module, "repo", fake_repo)

    response = client.post(
        "/api/v1/runs",
        json={"workflow": "competitor", "payload": {"competitors": ["AI"]}},
    )

    assert response.status_code == 503
    assert fake_repo.run["status"] == "failed"


def test_qstash_envelope_validation_rejects_malformed_owner_ciphertext_and_generation():
    valid = _qstash_envelope()
    assert api_module._validate_qstash_payload(valid)["encrypted_gateway_token"] is None

    with pytest.raises(ValueError, match="owner scope"):
        api_module._validate_qstash_payload({**valid, "owner_id": ""})
    with pytest.raises(ValueError, match="Encrypted Gateway credential"):
        api_module._validate_qstash_payload({**valid, "gateway_token_ciphertext": "not-base64"})
    with pytest.raises(ValueError, match="dispatch generation"):
        api_module._validate_qstash_payload({**valid, "dispatch_generation": 0})


def test_qstash_delivery_is_idempotent_and_returns_terminal_result(monkeypatch):
    fake_repo = FakeRepo()
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", True)
    monkeypatch.setattr(api_module, "_verify_qstash_signature", lambda body, signature, expected_url: None)
    calls = []

    def fake_execute(*args, **kwargs):
        calls.append(args[0])
        return {
            "run_id": args[0],
            "workflow": "competitor",
            "status": "completed",
            "output": {"summary": "done"},
            "evidence": [],
            "duration_ms": 1200,
            "created_at": datetime.now(UTC),
            "usage": None,
            "warnings": [],
        }

    monkeypatch.setattr(api_module, "execute_run", fake_execute)
    envelope = _qstash_envelope()
    first = client.post("/internal/qstash/execute", json=envelope)
    duplicate = client.post("/internal/qstash/execute", json=envelope)

    assert first.status_code == 200
    assert first.json()["status"] == "completed"
    assert duplicate.status_code == 200
    assert duplicate.json()["status"] == "completed"
    assert calls == [envelope["run_id"]]


def test_qstash_failure_callback_records_terminal_failure(monkeypatch):
    fake_repo = FakeRepo()
    fake_repo.ensure_pending_run(
        "11111111-1111-1111-1111-111111111111",
        "competitor",
        "owner-1",
    )
    fake_repo.prepare_qstash_dispatch("11111111-1111-1111-1111-111111111111", _qstash_envelope())
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", True)
    monkeypatch.setattr(api_module, "_verify_qstash_signature", lambda body, signature, expected_url: None)
    callback = {
        "status": 504,
        "sourceBody": base64.b64encode(json.dumps(_qstash_envelope()).encode()).decode(),
    }

    response = client.post("/internal/qstash/failure", json=callback)

    assert response.status_code == 200
    assert response.json()["status"] == "failure_recorded"
    assert fake_repo.run["status"] == "failed"
    assert fake_repo.run["output"]["failure_code"] == "qstash_delivery_failed"


def test_pause_resume_and_stop_target_only_the_owned_run(monkeypatch):
    fake_repo = FakeRepo()
    fake_repo.create_pending_run("competitor", owner_id="local-development")
    envelope = {
        "run_id": fake_repo.run["run_id"],
        "workflow": "competitor",
        "payload": {"competitors": ["AI"]},
        "owner_id": "local-development",
    }
    generation = fake_repo.prepare_qstash_dispatch(fake_repo.run["run_id"], envelope)
    fake_repo.set_qstash_message_id(fake_repo.run["run_id"], generation, "msg_flowpilot_test")
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", True)
    cancelled = []

    async def fake_cancel(message_id):
        cancelled.append(message_id)
        return True

    async def fake_publish(envelope, run_id, generation):
        return "msg_flowpilot_resumed"

    monkeypatch.setattr(api_module, "_cancel_qstash_message", fake_cancel)
    monkeypatch.setattr(api_module, "_publish_qstash_message", fake_publish)

    run_id = fake_repo.run["run_id"]
    paused = client.post(f"/api/v1/runs/{run_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert paused.json()["queued_message_cancelled"] is True

    resumed = client.post(f"/api/v1/runs/{run_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "queued"
    assert resumed.json()["requeued"] is True

    stopped = client.post(f"/api/v1/runs/{run_id}/stop")
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "cancelled"
    assert cancelled == ["msg_flowpilot_test", "msg_flowpilot_resumed"]


def test_rq_pause_resume_and_stop_work_without_qstash(monkeypatch):
    fake_repo = FakeRepo()
    fake_repo.create_pending_run("competitor", owner_id="local-development")
    run_id = fake_repo.run["run_id"]
    envelope = {
        "run_id": run_id,
        "workflow": "competitor",
        "payload": {"competitors": ["AI"]},
        "owner_id": "local-development",
        "gateway_credential_id": "credential-ref",
    }
    generation = fake_repo.prepare_rq_dispatch(run_id, envelope)
    first_job_id = f"{run_id}-{generation}"
    fake_repo.set_rq_job_id(run_id, generation, first_job_id)

    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(api_module.settings, "inline_execution", False)

    queue_jobs = []
    class FakeRQQueue:
        def enqueue(self, *args, **kwargs):
            queue_jobs.append({"args": args, "kwargs": dict(kwargs)})
            return SimpleNamespace(id=kwargs["job_id"])

    monkeypatch.setattr(api_module, "queue", lambda: FakeRQQueue())
    cancelled = []
    stopped = []
    monkeypatch.setattr(api_module, "_cancel_rq_job", lambda job_id: cancelled.append(job_id) or True)
    monkeypatch.setattr(api_module, "_stop_rq_job", lambda job_id: stopped.append(job_id) or True)

    paused = client.post(f"/api/v1/runs/{run_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert paused.json()["queued_job_cancelled"] is True
    assert cancelled == [first_job_id]

    resumed = client.post(f"/api/v1/runs/{run_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "queued"
    assert resumed.json()["requeued"] is True
    assert len(queue_jobs) == 1
    assert queue_jobs[0]["kwargs"]["job_id"] == f"{run_id}-2"
    assert queue_jobs[0]["kwargs"]["gateway_credential_id"] == "credential-ref"

    stopped_response = client.post(f"/api/v1/runs/{run_id}/stop")
    assert stopped_response.status_code == 200
    assert stopped_response.json()["status"] == "cancelled"
    assert stopped == [f"{run_id}-2"]


def test_run_controls_are_rejected_for_inline_demo_execution(monkeypatch):
    fake_repo = FakeRepo()
    fake_repo.create_pending_run("competitor", owner_id="local-development")
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(api_module.settings, "inline_execution", True)

    response = client.post(f"/api/v1/runs/{fake_repo.run['run_id']}/pause")
    assert response.status_code == 409


def test_run_controls_do_not_disclose_another_owners_run(monkeypatch):
    fake_repo = FakeRepo()
    fake_repo.create_pending_run("competitor", owner_id="someone-else")
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", True)
    monkeypatch.setattr(api_module.settings, "api_auth_enabled", True)
    monkeypatch.setattr(api_module.settings, "api_operator_keys", "operator-secret")
    monkeypatch.setattr(api_module.settings, "api_admin_keys", "")
    monkeypatch.setattr(api_module.settings, "api_key", "")

    response = client.post(
        f"/api/v1/runs/{fake_repo.run['run_id']}/pause",
        headers={"X-API-Key": "operator-secret"},
    )

    assert response.status_code == 404
    assert fake_repo.run["status"] == "queued"


def test_qstash_message_cancellation_targets_message_id(monkeypatch):
    import asyncio

    captured = {}

    class FakeResponse:
        status_code = 202

        @staticmethod
        def json():
            return {"cancelled": 1}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured["client_options"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def delete(self, url, *, headers):
            captured.update({"url": url, "headers": headers})
            return FakeResponse()

    monkeypatch.setattr(api_module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(api_module.settings, "qstash_url", "https://qstash-eu-central-1.upstash.io")
    monkeypatch.setattr(api_module.settings, "qstash_token", "private-qstash-token")

    assert asyncio.run(api_module._cancel_qstash_message("msg_flowpilot_123")) is True
    assert captured["url"] == "https://qstash-eu-central-1.upstash.io/v2/messages/msg_flowpilot_123"
    assert captured["headers"]["Authorization"] == "Bearer private-qstash-token"
    assert captured["client_options"]["trust_env"] is False


def test_clear_run_history():
    client.post("/api/v1/runs", json={"workflow": "kpi", "payload": {"updates": []}})
    response = client.delete("/api/v1/runs/history")
    assert response.status_code == 200
    assert response.json()["deleted_runs"] == 1



def test_content_approval_requires_and_applies_an_individual_draft_index(monkeypatch):
    fake_repo = FakeRepo()
    monkeypatch.setattr(api_module, "repo", fake_repo)
    created = client.post(
        "/api/v1/runs",
        json={"workflow": "content", "payload": {"topics": ["AI operations"]}},
    )
    assert created.status_code == 202
    run_id = created.json()["run_id"]

    missing_index = client.post(
        f"/api/v1/runs/{run_id}/approval",
        json={"decision": "approved", "note": "Looks good"},
    )
    assert missing_index.status_code == 422
    assert "individually" in missing_index.json()["detail"]

    approved = client.post(
        f"/api/v1/runs/{run_id}/approval",
        json={"decision": "approved", "item_index": 0, "note": "Looks good"},
    )
    assert approved.status_code == 200
    assert approved.json()["item_index"] == 0
    assert fake_repo.run["status"] == "awaiting_approval"
    assert fake_repo.run["output"]["approval"]["approved_count"] == 1


def test_outreach_approval():
    response = client.post("/api/v1/runs", json={"workflow": "outreach", "payload": {"candidates": [{"name": "A"}]}})
    run_id = response.json()["run_id"]
    approval = client.post(
        f"/api/v1/runs/{run_id}/approval",
        json={"decision": "approved", "reviewer": "Tester", "note": "OK"},
    )
    assert approval.status_code == 200
    assert approval.json()["decision"] == "approved"


def test_json_serialization_of_datetime_evidence():
    from app.storage.repository import _json_dumps

    payload = {"observed_at": datetime(2026, 8, 10, 12, 0, tzinfo=UTC)}
    encoded = _json_dumps(payload)
    assert "2026-08-10T12:00:00+00:00" in encoded


def test_usage_metadata_normalization():
    from app.workflows.orchestrator import WorkflowEngine

    class DummySettings:
        demo_mode = True
        llm_provider = "demo"
        openai_model = "deterministic-demo"

    class DummyLLM:
        settings = DummySettings()

    engine = WorkflowEngine.__new__(WorkflowEngine)
    engine.llm = DummyLLM()
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "estimated_cost_usd": 0.0}
    usage.setdefault("provider", engine.llm.settings.llm_provider)
    usage.setdefault("model", engine.llm.settings.openai_model)
    assert usage["provider"] == "demo"
    assert usage["model"] == "deterministic-demo"


def test_legacy_usage_is_normalized_at_repository_boundary():
    from app.storage.repository import _normalize_usage

    legacy = {
        "prompt_tokens": 2,
        "completion_tokens": 3,
        "total_tokens": 5,
        "estimated_cost_usd": 0.0,
    }
    normalized = _normalize_usage(legacy)
    assert normalized["provider"] == "unknown"
    assert normalized["model"] is None
    assert normalized["total_tokens"] == 5


def test_empty_usage_remains_none():
    from app.storage.repository import _normalize_usage

    assert _normalize_usage(None) is None
    assert _normalize_usage({}) is None


def test_qstash_signature_verification_binds_the_exact_delivery_url(monkeypatch):
    captured = {}

    class FakeReceiver:
        def __init__(self, *, current_signing_key, next_signing_key):
            captured["current"] = current_signing_key
            captured["next"] = next_signing_key

        def verify(self, *, signature, body, url, clock_tolerance):
            captured.update({
                "signature": signature,
                "body": body,
                "url": url,
                "clock_tolerance": clock_tolerance,
            })

    monkeypatch.setattr(api_module, "Receiver", FakeReceiver)
    monkeypatch.setattr(api_module.settings, "qstash_current_signing_key", "current-key")
    monkeypatch.setattr(api_module.settings, "qstash_next_signing_key", "next-key")

    api_module._verify_qstash_signature(
        b'{"run_id":"123"}',
        "signed-jwt",
        "https://flowpilot.example.com/internal/qstash/failure",
    )

    assert captured == {
        "current": "current-key",
        "next": "next-key",
        "signature": "signed-jwt",
        "body": '{"run_id":"123"}',
        "url": "https://flowpilot.example.com/internal/qstash/failure",
        "clock_tolerance": 5,
    }


def test_pause_after_qstash_claim_prevents_model_execution(monkeypatch):
    fake_repo = FakeRepo()
    fake_repo.ensure_pending_run(
        "11111111-1111-1111-1111-111111111111",
        "competitor",
        "owner-1",
    )
    envelope = _qstash_envelope()
    fake_repo.restore_qstash_dispatch(envelope["run_id"], envelope)
    original_claim = fake_repo.claim_qstash_run

    def claim_then_pause(run_id, generation):
        claim = original_claim(run_id, generation)
        fake_repo.pause_run(run_id)
        return claim

    calls = []
    monkeypatch.setattr(fake_repo, "claim_qstash_run", claim_then_pause)
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", True)
    monkeypatch.setattr(api_module, "_verify_qstash_signature", lambda body, signature, expected_url: None)
    monkeypatch.setattr(api_module, "execute_run", lambda *args, **kwargs: calls.append(args))

    response = client.post("/internal/qstash/execute", json=envelope)

    assert response.status_code == 200
    assert response.json()["status"] == "paused"
    assert calls == []



def test_rq_queue_helpers_cancel_only_queued_jobs_and_stop_started_jobs(monkeypatch):
    from rq.job import JobStatus

    class FakeJob:
        def __init__(self, status):
            self.status = status
            self.id = "rq-job-test"
            self.connection = object()
            self.cancelled = False

        def get_status(self, refresh=False):
            return self.status

        def cancel(self):
            self.cancelled = True

    class FakeQueue:
        def __init__(self, job):
            self.job = job

        def fetch_job(self, job_id):
            assert job_id == "rq-job-test"
            return self.job

    queued = FakeJob(JobStatus.QUEUED)
    monkeypatch.setattr(api_module, "queue", lambda: FakeQueue(queued))
    assert api_module._cancel_rq_job("rq-job-test") is True
    assert queued.cancelled is True

    running = FakeJob(JobStatus.STARTED)
    stop_commands = []
    monkeypatch.setattr(api_module, "queue", lambda: FakeQueue(running))
    monkeypatch.setattr(
        api_module,
        "send_stop_job_command",
        lambda connection, job_id: stop_commands.append((connection, job_id)),
    )
    assert api_module._cancel_rq_job("rq-job-test") is False
    assert api_module._stop_rq_job("rq-job-test") is True
    assert stop_commands == [(running.connection, "rq-job-test")]


def test_rq_enqueue_persists_job_identity_and_worker_callbacks(monkeypatch):
    fake_repo = FakeRepo()
    fake_repo.create_pending_run("competitor", owner_id="local-development")
    run_id = fake_repo.run["run_id"]
    envelope = {
        "run_id": run_id,
        "workflow": "competitor",
        "payload": {"competitors": ["AI"]},
        "owner_id": "local-development",
        "gateway_credential_id": None,
    }
    generation = fake_repo.prepare_rq_dispatch(run_id, envelope)
    captured = {}

    class FakeRQQueue:
        def enqueue(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module, "queue", lambda: FakeRQQueue())
    monkeypatch.setattr(api_module.settings, "workflow_job_timeout_seconds", 432)

    job_id = api_module._enqueue_rq_dispatch(envelope, generation)

    assert job_id == f"{run_id}-1"
    assert fake_repo.get_rq_dispatch(run_id)["job_id"] == job_id
    assert captured["kwargs"]["job_timeout"] == 432
    assert captured["kwargs"]["rq_generation"] == 1
    assert captured["kwargs"]["rq_job_id"] == job_id
    assert captured["kwargs"]["on_failure"] is api_module.record_rq_job_failure
    assert captured["kwargs"]["on_stopped"] is api_module.record_rq_job_stopped


def test_production_embedded_worker_accepts_tls_upstash_url():
    settings = Settings(
        _env_file=None,
        app_env="production",
        api_auth_enabled=True,
        api_auth_require_keys=False,
        redis_url="rediss://default:nonempty-test-password@upstash.example:6379/0",
        redis_state_enabled=True,
        redis_key_prefix="flowpilot",
        embedded_rq_worker_enabled=True,
        inline_execution=False,
        qstash_workflow_enabled=False,
    )

    assert settings.redis_state_enabled is True
    assert settings.embedded_rq_worker_enabled is True


def test_embedded_worker_requires_redis_state_and_exclusive_queue_mode():
    with pytest.raises(ValueError, match="requires REDIS_STATE_ENABLED"):
        Settings(_env_file=None, embedded_rq_worker_enabled=True)

    with pytest.raises(ValueError, match="cannot be combined"):
        Settings(
            _env_file=None,
            redis_state_enabled=True,
            embedded_rq_worker_enabled=True,
            inline_execution=True,
        )


def test_embedded_worker_stop_does_not_send_rq_kill_horse_command(monkeypatch):
    class FakeJob:
        id = "active-job"
        worker_name = "embedded-worker"
        connection = object()

        def get_status(self, refresh=False):
            return api_module.JobStatus.STARTED

    class FakeQueue:
        def fetch_job(self, job_id):
            assert job_id == "active-job"
            return FakeJob()

    calls = []
    monkeypatch.setattr(api_module, "queue", lambda: FakeQueue())
    monkeypatch.setattr(api_module.settings, "embedded_rq_worker_enabled", True)
    monkeypatch.setattr(
        api_module,
        "send_stop_job_command",
        lambda *_args, **_kwargs: pytest.fail("must not issue kill-horse for the embedded SimpleWorker"),
    )
    monkeypatch.setattr(
        api_module,
        "embedded_rq_worker",
        SimpleNamespace(stop_current_job=lambda job: calls.append(job.id) or True),
    )

    assert api_module._stop_rq_job("active-job") is True
    assert calls == ["active-job"]



def test_rq_byoK_sessions_can_be_queued_with_redis_backed_state(monkeypatch):
    captured = {}

    class RedisBackedFakeRepo(FakeRepo):
        def store_gateway_job_credential(self, run_id, encrypted_token, ttl_seconds):
            captured["credential"] = (run_id, encrypted_token, ttl_seconds)
            return "redis-credential-reference"

    class FakeVault:
        def __init__(self, key, ttl_seconds):
            captured["vault"] = (key, ttl_seconds)

        def encrypt(self, token):
            captured["raw_token_seen_by_vault"] = token
            return b"encrypted-gateway-session"

    fake_repo = RedisBackedFakeRepo()
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module, "GatewayCredentialVault", FakeVault)
    monkeypatch.setattr(
        api_module,
        "verify_flowpilot_gateway_session",
        lambda _token: api_module.GatewaySessionLifetime(720, "b" * 64),
    )
    monkeypatch.setattr(api_module, "queue", lambda: FakeQueue())
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(api_module.settings, "inline_execution", False)
    monkeypatch.setattr(api_module.settings, "redis_state_enabled", True)
    monkeypatch.setattr(api_module.settings, "database_url", "")
    monkeypatch.setattr(api_module.settings, "gateway_job_credential_encryption_key", "test-fernet-key")
    monkeypatch.setattr(api_module.settings, "gateway_job_credential_ttl_seconds", 900)

    raw_token = "raw-byoK-bearer"
    response = client.post(
        "/api/v1/runs",
        headers={"X-LLM-Gateway-Token": raw_token},
        json={"workflow": "competitor", "payload": {"competitors": ["Example AI"]}},
    )

    assert response.status_code == 202
    assert captured["vault"] == ("test-fernet-key", 900)
    assert captured["raw_token_seen_by_vault"] == raw_token
    assert captured["credential"] == (
        fake_repo.run["run_id"],
        b"encrypted-gateway-session",
        720,
    )
    assert FakeQueue.last_enqueue["kwargs"]["gateway_credential_id"] == "redis-credential-reference"
    assert raw_token not in repr(FakeQueue.last_enqueue)
    assert b"encrypted-gateway-session" not in repr(FakeQueue.last_enqueue).encode()
    assert response.json()["status"] == "queued"


def test_rq_submission_keeps_sync_redis_and_queue_calls_off_the_api_event_loop(monkeypatch):
    import asyncio

    calls = []

    class ThreadAwareFakeRepo(FakeRepo):
        @staticmethod
        def _record(operation):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                calls.append((operation, "worker-thread"))
            else:
                calls.append((operation, "event-loop"))

        def create_pending_run(self, workflow, owner_id="legacy"):
            self._record("create_pending_run")
            return super().create_pending_run(workflow, owner_id=owner_id)

        def prepare_rq_dispatch(self, run_id, payload):
            self._record("prepare_rq_dispatch")
            return super().prepare_rq_dispatch(run_id, payload)

        def set_rq_job_id(self, run_id, generation, job_id):
            self._record("set_rq_job_id")
            return super().set_rq_job_id(run_id, generation, job_id)

        def get_run(self, run_id, *, owner_id=None, include_all=False):
            self._record("get_run")
            return super().get_run(run_id, owner_id=owner_id, include_all=include_all)

    monkeypatch.setattr(api_module, "repo", ThreadAwareFakeRepo())
    monkeypatch.setattr(api_module, "queue", lambda: FakeQueue())
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(api_module.settings, "inline_execution", False)
    monkeypatch.setattr(api_module.settings, "redis_state_enabled", True)
    monkeypatch.setattr(api_module.settings, "database_url", "")

    response = client.post(
        "/api/v1/runs",
        json={"workflow": "competitor", "payload": {"competitors": ["Example AI"]}},
    )

    assert response.status_code == 202
    assert calls
    assert {thread for _operation, thread in calls} == {"worker-thread"}


def test_readiness_uses_backend_ping_without_scanning_run_metrics(monkeypatch):
    calls = []

    class ReadinessRepo:
        def ping(self):
            calls.append("ping")
            return True

        def metrics(self):
            pytest.fail("readiness must not scan run metrics")

    monkeypatch.setattr(api_module, "repo", ReadinessRepo())
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(api_module.settings, "inline_execution", False)
    monkeypatch.setattr(api_module.settings, "redis_state_enabled", True)
    monkeypatch.setattr(api_module.settings, "embedded_rq_worker_enabled", True)
    monkeypatch.setattr(api_module.settings, "database_url", "")

    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json()["state_store"] == "redis"
    assert response.json()["redis"] == "embedded_rq_worker"
    assert calls == ["ping"]



def test_run_events_endpoint_returns_a_run_scoped_timeline(monkeypatch):
    fake_repo = FakeRepo()
    monkeypatch.setattr(api_module, "repo", fake_repo)
    created = client.post(
        "/api/v1/runs",
        json={"workflow": "competitor", "payload": {"competitors": ["AI"]}},
    )
    assert created.status_code == 202
    run_id = created.json()["run_id"]
    fake_repo.events = [
        {"event": "queued", "detail": {"workflow": "competitor"}, "created_at": "2026-11-27T10:00:00+00:00"},
        {"event": "step_started", "detail": {"step_id": "execute"}, "created_at": "2026-11-27T10:00:01+00:00"},
    ]

    response = client.get(f"/api/v1/runs/{run_id}/events?limit=25")
    assert response.status_code == 200
    assert response.json()["run_id"] == run_id
    assert [event["event"] for event in response.json()["events"]] == ["queued", "step_started"]



def test_legacy_usage_without_cost_provenance_is_not_reported_as_free():
    from app.storage.repository import _normalize_usage

    normalized = _normalize_usage({
        "provider": "unknown",
        "prompt_tokens": 12,
        "completion_tokens": 8,
        "total_tokens": 20,
    })
    assert normalized["estimated_cost_usd"] is None
    assert normalized["cost_estimate_available"] is False


def test_unavailable_gateway_cost_is_not_persisted_as_zero_dollars():
    from app.storage.repository import _normalize_usage

    normalized = _normalize_usage({
        "provider": "portfolio-gateway",
        "model": "byok-model",
        "prompt_tokens": 12,
        "completion_tokens": 8,
        "total_tokens": 20,
        "estimated_cost_usd": 0.0,
        "cost_estimate_available": False,
    })
    assert normalized["estimated_cost_usd"] is None
    assert normalized["cost_estimate_available"] is False


def test_explicit_cost_estimate_is_preserved():
    from app.storage.repository import _normalize_usage

    normalized = _normalize_usage({
        "provider": "openai",
        "model": "model-a",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "estimated_cost_usd": 0.0125,
        "cost_estimate_available": True,
    })
    assert normalized["estimated_cost_usd"] == 0.0125
    assert normalized["cost_estimate_available"] is True



def test_run_creation_with_same_idempotency_key_enqueues_only_once(monkeypatch):
    fake_repo = FakeRepo()
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module, "queue", lambda: FakeQueue())
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(api_module.settings, "inline_execution", False)
    monkeypatch.setattr(api_module.settings, "database_url", "postgresql://test")
    monkeypatch.setattr(api_module.settings, "redis_state_enabled", False)
    FakeQueue.last_enqueue = None

    headers = {"Idempotency-Key": "request-12345678"}
    payload = {"workflow": "competitor", "payload": {"competitors": ["AI"]}}
    first = client.post("/api/v1/runs", headers=headers, json=payload)
    first_enqueue = FakeQueue.last_enqueue
    second = client.post("/api/v1/runs", headers=headers, json=payload)

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["run_id"] == first.json()["run_id"]
    assert first_enqueue is not None
    assert FakeQueue.last_enqueue is first_enqueue


def test_run_creation_rejects_reusing_idempotency_key_with_changed_payload(monkeypatch):
    fake_repo = FakeRepo()
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module, "queue", lambda: FakeQueue())
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(api_module.settings, "inline_execution", False)
    monkeypatch.setattr(api_module.settings, "database_url", "postgresql://test")
    monkeypatch.setattr(api_module.settings, "redis_state_enabled", False)
    FakeQueue.last_enqueue = None

    headers = {"Idempotency-Key": "request-87654321"}
    first = client.post(
        "/api/v1/runs",
        headers=headers,
        json={"workflow": "competitor", "payload": {"competitors": ["AI"]}},
    )
    second = client.post(
        "/api/v1/runs",
        headers=headers,
        json={"workflow": "competitor", "payload": {"competitors": ["Security"]}},
    )

    assert first.status_code == 202
    assert second.status_code == 409


def test_run_creation_rejects_malformed_idempotency_key():
    response = client.post(
        "/api/v1/runs",
        headers={"Idempotency-Key": "bad key"},
        json={"workflow": "competitor", "payload": {"competitors": ["AI"]}},
    )
    assert response.status_code == 400


def test_request_id_is_validated_before_logging_and_response_echo():
    valid_id = "flowpilot.trace-123"
    valid = client.get("/health", headers={"X-Request-ID": valid_id})
    assert valid.status_code == 200
    assert valid.headers["x-request-id"] == valid_id

    malformed = client.get("/health", headers={"X-Request-ID": "bad id with spaces"})
    generated_id = malformed.headers["x-request-id"]
    assert malformed.status_code == 200
    assert generated_id != "bad id with spaces"
    assert 8 <= len(generated_id) <= 100
    assert all(char.isalnum() or char in "._-" for char in generated_id)



def test_run_creation_forwards_validated_request_id_to_rq_job(monkeypatch):
    fake_repo = FakeRepo()
    monkeypatch.setattr(api_module, "repo", fake_repo)
    monkeypatch.setattr(api_module, "queue", lambda: FakeQueue())
    monkeypatch.setattr(api_module.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(api_module.settings, "inline_execution", False)
    monkeypatch.setattr(api_module.settings, "database_url", "postgresql://test")
    monkeypatch.setattr(api_module.settings, "redis_state_enabled", False)
    FakeQueue.last_enqueue = None

    request_id = "studio-request-0123456789"
    response = client.post(
        "/api/v1/runs",
        headers={"X-Request-ID": request_id},
        json={"workflow": "competitor", "payload": {"competitors": ["AI"]}},
    )

    assert response.status_code == 202
    assert response.headers["x-request-id"] == request_id
    assert FakeQueue.last_enqueue is not None
    assert FakeQueue.last_enqueue["kwargs"]["request_id"] == request_id


def test_qstash_envelope_preserves_validated_request_correlation():
    envelope = {
        **_qstash_envelope(),
        "request_id": "studio-request-0123456789",
    }
    assert api_module._validate_qstash_payload(envelope)["request_id"] == "studio-request-0123456789"

    with pytest.raises(ValueError, match="request correlation"):
        api_module._validate_qstash_payload({**envelope, "request_id": "invalid id"})
