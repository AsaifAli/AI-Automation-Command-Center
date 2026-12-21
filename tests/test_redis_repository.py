from datetime import UTC, datetime

import fakeredis
import pytest

import app.storage.redis_state as redis_state_module
from app.core.config import Settings
from app.storage.repository import Repository


@pytest.fixture
def redis_repository(monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=False)
    monkeypatch.setattr(redis_state_module.Redis, "from_url", lambda *_args, **_kwargs: client)
    settings = Settings(
        _env_file=None,
        redis_state_enabled=True,
        redis_url="redis://unused/0",
        redis_key_prefix="aiac-test",
    )
    return Repository(settings), client


def _completed(run_id: str) -> dict:
    return {
        "run_id": run_id,
        "workflow": "competitor",
        "status": "completed",
        "output": {"summary": "persisted output"},
        "evidence": [],
        "duration_ms": 1200,
        "created_at": datetime.now(UTC),
        "usage": None,
        "warnings": [],
    }


def test_redis_store_persists_runs_across_repository_instances(redis_repository):
    repo, client = redis_repository
    run_id = repo.create_pending_run("competitor", owner_id="owner-a")

    second_repo = Repository(repo.settings)
    loaded = second_repo.get_run(run_id, owner_id="owner-a")

    assert loaded is not None
    assert loaded["status"] == "queued"
    assert loaded["workflow"] == "competitor"
    assert loaded["created_at"].tzinfo is not None
    assert second_repo.get_run(run_id, owner_id="owner-b") is None
    assert client.exists(f"aiac-test:run:{run_id}") == 1


def test_redis_dispatch_is_atomic_generation_scoped_and_recoverable(redis_repository):
    repo, _client = redis_repository
    run_id = repo.create_pending_run("competitor", owner_id="owner-a")
    envelope = {"run_id": run_id, "workflow": "competitor", "payload": {"q": "AI"}}

    generation = repo.prepare_rq_dispatch(run_id, envelope)
    assert generation == 1
    assert repo.set_rq_job_id(run_id, generation, f"{run_id}-1") is True
    assert repo.claim_rq_run(run_id, generation, f"{run_id}-1") is True
    assert repo.claim_rq_run(run_id, generation, f"{run_id}-1") is True
    assert repo.claim_rq_run(run_id, generation + 1, f"{run_id}-2") is False

    recovered = Repository(repo.settings).get_rq_dispatch(run_id)
    assert recovered["generation"] == 1
    assert recovered["job_id"] == f"{run_id}-1"
    assert recovered["payload"]["payload"] == {"q": "AI"}


def test_redis_pause_holds_completed_result_and_resume_commits_it_once(redis_repository):
    repo, _client = redis_repository
    run_id = repo.create_pending_run("competitor", owner_id="owner-a")
    envelope = {"run_id": run_id, "workflow": "competitor", "payload": {"q": "AI"}}
    repo.prepare_rq_dispatch(run_id, envelope)
    assert repo.pause_run(run_id) is True

    result = _completed(run_id)
    assert repo.save_paused_result(run_id, result) is True
    assert repo.save_paused_result(run_id, result) is False
    assert repo.get_run(run_id, owner_id="owner-a")["status"] == "paused"

    assert repo.resume_run(run_id) is True
    pending = repo.take_pending_result(run_id)
    assert pending["output"]["summary"] == "persisted output"
    repo.save_result(pending)

    loaded = Repository(repo.settings).get_run(run_id, owner_id="owner-a")
    assert loaded["status"] == "completed"
    assert loaded["output"]["summary"] == "persisted output"
    assert repo.take_pending_result(run_id) is None


def test_redis_stop_is_terminal_and_rejects_late_worker_results(redis_repository):
    repo, _client = redis_repository
    run_id = repo.create_pending_run("competitor", owner_id="owner-a")

    assert repo.stop_run(run_id) is True
    repo.mark_running(run_id)
    repo.save_result(_completed(run_id))

    loaded = Repository(repo.settings).get_run(run_id, owner_id="owner-a")
    assert loaded["status"] == "cancelled"
    assert loaded["output"]["error"] == "Workflow was stopped by the user."


def test_redis_gateway_job_credentials_are_single_use_and_expire(redis_repository):
    repo, _client = redis_repository
    run_id = repo.create_pending_run("competitor", owner_id="owner-a")
    credential_id = repo.store_gateway_job_credential(run_id, b"encrypted-bearer", 120)

    assert repo.consume_gateway_job_credential(run_id, credential_id) == b"encrypted-bearer"
    assert repo.consume_gateway_job_credential(run_id, credential_id) is None


def test_redis_approvals_and_metrics_survive_repository_recreation(redis_repository):
    repo, _client = redis_repository
    run_id = repo.create_pending_run("content", owner_id="owner-a")
    repo.mark_running(run_id)
    repo.save_result({
        **_completed(run_id),
        "workflow": "content",
        "status": "awaiting_approval",
        "output": {
            "posts": [
                {"topic": "AI operations", "channel": "linkedin", "draft": "LinkedIn draft"},
                {"topic": "AI operations", "channel": "x", "draft": "X draft"},
            ],
            "approval": {
                "status": "pending",
                "items": [
                    {"topic": "AI operations", "channel": "linkedin", "draft": "LinkedIn draft", "approval_status": "pending"},
                    {"topic": "AI operations", "channel": "x", "draft": "X draft", "approval_status": "pending"},
                ],
                "approved_count": 0,
                "rejected_count": 0,
                "pending_count": 2,
                "total_count": 2,
            },
        },
    })

    second_repo = Repository(repo.settings)
    approvals = second_repo.list_pending_approvals(owner_id="owner-a")
    assert len(approvals) == 1
    assert approvals[0]["run_id"] == run_id

    decision = second_repo.create_approval(run_id, "approved", "Reviewer A", "Looks good", item_index=0)
    assert decision["decision"] == "approved"
    partial = Repository(repo.settings).get_run(run_id, owner_id="owner-a")
    assert partial["status"] == "awaiting_approval"
    assert partial["output"]["approval"]["pending_count"] == 1

    decision = Repository(repo.settings).create_approval(
        run_id, "approved", "Reviewer B", "Looks good", item_index=1
    )
    assert decision["item_index"] == 1
    completed = Repository(repo.settings).get_run(run_id, owner_id="owner-a")
    assert completed["status"] == "completed"
    assert completed["output"]["approval"]["status"] == "approved"
    metrics = Repository(repo.settings).metrics()
    assert metrics["workflow_runs_total"] == 1
    assert metrics["workflow_runs_completed"] == 1
    assert metrics["workflow_approvals_approved"] == 2


def test_redis_history_clear_keeps_active_runs_and_deletes_terminal_runs(redis_repository):
    repo, _client = redis_repository
    active_id = repo.create_pending_run("competitor", owner_id="owner-a")
    terminal_id = repo.create_pending_run("kpi", owner_id="owner-a")
    repo.save_result(_completed(terminal_id))

    with pytest.raises(ValueError, match="queued, running, or awaiting-approval"):
        repo.clear_history()

    repo.stop_run(active_id)
    assert repo.clear_history() == 2
    assert Repository(repo.settings).list_runs(owner_id="owner-a") == []



def test_redis_state_repository_ping_checks_connection_without_loading_run_history(redis_repository):
    repo, client = redis_repository
    client.set("unrelated:existing-key", "keep")
    assert repo.ping() is True
    assert client.get("unrelated:existing-key") == b"keep"



def test_redis_run_events_are_persisted_chronologically_and_owner_scoped(redis_repository):
    repo, _client = redis_repository
    run_id = repo.create_pending_run("competitor", owner_id="owner-a")
    repo.append_run_event(run_id, "step_started", {"step_id": "execute", "label": "Analyse signals"})
    repo.append_run_event(run_id, "step_completed", {"step_id": "execute", "duration_ms": 840})
    repo.append_run_event(run_id, "gateway_credential_consumed", {})

    events = Repository(repo.settings).list_run_events(run_id, owner_id="owner-a")
    assert Repository(repo.settings).list_run_events(run_id, owner_id="owner-b") == []
    assert [event["event"] for event in events] == ["queued", "step_started", "step_completed"]
    assert [event["detail"].get("step_id") for event in events[1:]] == ["execute", "execute"]
    assert events[0]["created_at"]
    assert Repository(repo.settings).list_run_events(run_id, owner_id="owner-a", limit=1)[0]["event"] == "step_completed"


def test_redis_idempotent_run_replay_returns_original_and_rejects_changed_payload(redis_repository):
    repo, _client = redis_repository
    run_id = "55555555-5555-4555-8555-555555555555"

    assert repo.ensure_pending_run(
        run_id, "competitor", "owner-a", request_fingerprint="a" * 64
    ) is True
    assert repo.ensure_pending_run(
        run_id, "competitor", "owner-a", request_fingerprint="a" * 64
    ) is False
    with pytest.raises(ValueError, match="different request payload"):
        repo.ensure_pending_run(
            run_id, "competitor", "owner-a", request_fingerprint="b" * 64
        )
    assert Repository(repo.settings).get_run(run_id, owner_id="owner-a")["status"] == "queued"


def test_redis_idempotent_run_is_owner_scoped(redis_repository):
    repo, _client = redis_repository
    run_id = "66666666-6666-4666-8666-666666666666"
    repo.ensure_pending_run(run_id, "competitor", "owner-a", request_fingerprint="a" * 64)
    with pytest.raises(ValueError, match="scope does not match"):
        repo.ensure_pending_run(run_id, "competitor", "owner-b", request_fingerprint="a" * 64)



def test_redis_idempotent_creation_is_atomic_under_concurrent_retries(redis_repository):
    from concurrent.futures import ThreadPoolExecutor

    repo, _client = redis_repository
    run_id = "77777777-7777-4777-8777-777777777777"

    def create_once(_):
        return repo.ensure_pending_run(
            run_id, "competitor", "owner-a", request_fingerprint="f" * 64
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(create_once, range(8)))

    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 7
    assert len(Repository(repo.settings).list_runs(owner_id="owner-a")) == 1


def test_redis_list_queued_runs_returns_only_queued_records_oldest_first(redis_repository):
    repo, _client = redis_repository
    older = repo.create_pending_run("competitor", owner_id="owner-a")
    newer = repo.create_pending_run("content", owner_id="owner-b")
    assert repo.mark_running(older) is True if hasattr(repo, "mark_running") else True
    # A terminal run must not be presented as a recovery candidate.
    repo.save_result(_completed(older))

    queued = repo.list_queued_runs()
    assert [run["run_id"] for run in queued] == [newer]


def test_redis_list_dispatch_recovery_runs_includes_queued_and_running_only_oldest_first(redis_repository):
    repo, _client = redis_repository
    queued = repo.create_pending_run("competitor", owner_id="owner-a")
    running = repo.create_pending_run("content", owner_id="owner-b")
    repo.mark_running(running)
    terminal = repo.create_pending_run("outreach", owner_id="owner-a")
    repo.save_result(_completed(terminal))

    candidates = repo.list_dispatch_recovery_runs()
    assert [run["run_id"] for run in candidates] == [queued, running]
    assert all(run["status"] in {"queued", "running"} for run in candidates)


def test_redis_dispatch_scan_pages_past_recent_terminal_history_and_returns_oldest_active():
    from datetime import UTC, datetime, timedelta
    import json

    from app.storage.redis_state import RedisStateStore

    total = 11050
    identifiers = [f"run-{index:05d}" for index in reversed(range(total))]
    records = {}
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(total):
        run_id = f"run-{index:05d}"
        status = "queued" if index in {500, 1000} else "completed"
        if index == 500:
            status = "running"
        records[f"flowpilot-test:run:{run_id}"] = json.dumps({
            "run_id": run_id,
            "owner_id": "owner-test",
            "workflow": "competitor",
            "status": status,
            "created_at": (base + timedelta(seconds=index)).isoformat(),
        }).encode("utf-8")

    class FakePagedRedis:
        def __init__(self):
            self.offsets = []

        def zrevrange(self, key, start, end):
            self.offsets.append(start)
            return [run_id.encode("utf-8") for run_id in identifiers[start:end + 1]]

        def mget(self, keys):
            return [records.get(key) for key in keys]

    state = RedisStateStore.__new__(RedisStateStore)
    state.prefix = "flowpilot-test"
    state.client = FakePagedRedis()

    candidates = state.list_dispatch_recovery_runs(limit=10)

    assert [run["run_id"] for run in candidates] == ["run-00500", "run-01000"]
    assert state.client.offsets[:3] == [0, 500, 1000]
