import pytest

from app.api import main


class FakeRepo:
    def __init__(self, runs, dispatches):
        self.runs = runs
        self.dispatches = dispatches
        self.failures = []

    def list_queued_runs(self, limit=10000):
        queued = [run for run in self.runs if run.get("status") == "queued"]
        return queued[:limit]

    def get_rq_dispatch(self, run_id):
        return self.dispatches.get(run_id)

    def get_qstash_dispatch(self, run_id):
        return self.dispatches.get(run_id)

    def set_qstash_message_id(self, run_id, generation, message_id):
        self.dispatches[run_id]["message_id"] = message_id
        return True

    def fail_run_if_active(self, result):
        self.failures.append(result)
        return True


class FakeQueue:
    def __init__(self, jobs=None):
        self.jobs = jobs or {}

    def fetch_job(self, job_id):
        return self.jobs.get(job_id)


class FakeJob:
    def __init__(self, status):
        self.status = status

    def get_status(self, refresh=True):
        return self.status


@pytest.mark.asyncio
async def test_rq_recovery_reenqueues_missing_job_using_persisted_generation(monkeypatch):
    run_id = "11111111-1111-4111-8111-111111111111"
    envelope = {"run_id": run_id, "workflow": "competitor", "payload": {"query": "AI"}}
    repo = FakeRepo([{"run_id": run_id, "status": "queued", "workflow": "competitor"}], {
        run_id: {"payload": envelope, "job_id": None, "generation": 4, "status": "queued"},
    })
    calls = []
    monkeypatch.setattr(main, "repo", repo)
    monkeypatch.setattr(main, "queue", lambda: FakeQueue())
    monkeypatch.setattr(main, "_enqueue_rq_dispatch", lambda payload, generation: calls.append((payload, generation)))
    monkeypatch.setattr(main.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(main.settings, "inline_execution", False)
    monkeypatch.setattr(main.settings, "database_url", "postgresql://test")
    monkeypatch.setattr(main.settings, "redis_state_enabled", False)

    result = await main.recover_pending_dispatches()

    assert result == {"recovered": 1, "failed": 0, "skipped": 0}
    assert calls == [(envelope, 4)]


@pytest.mark.asyncio
async def test_rq_recovery_does_not_duplicate_an_active_job(monkeypatch):
    run_id = "22222222-2222-4222-8222-222222222222"
    envelope = {"run_id": run_id, "workflow": "competitor", "payload": {}}
    repo = FakeRepo([{"run_id": run_id, "status": "queued", "workflow": "competitor"}], {
        run_id: {"payload": envelope, "job_id": "job-1", "generation": 1, "status": "queued"},
    })
    calls = []
    monkeypatch.setattr(main, "repo", repo)
    monkeypatch.setattr(main, "queue", lambda: FakeQueue({"job-1": FakeJob("queued")}))
    monkeypatch.setattr(main, "_enqueue_rq_dispatch", lambda *args: calls.append(args))
    monkeypatch.setattr(main.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(main.settings, "inline_execution", False)
    monkeypatch.setattr(main.settings, "database_url", "postgresql://test")
    monkeypatch.setattr(main.settings, "redis_state_enabled", False)

    result = await main.recover_pending_dispatches()

    assert result == {"recovered": 0, "failed": 0, "skipped": 1}
    assert calls == []


@pytest.mark.asyncio
async def test_rq_recovery_fails_orphan_without_a_durable_envelope(monkeypatch):
    run_id = "33333333-3333-4333-8333-333333333333"
    repo = FakeRepo([{"run_id": run_id, "status": "queued", "workflow": "competitor"}], {
        run_id: {"payload": None, "job_id": None, "generation": 0, "status": "queued"},
    })
    monkeypatch.setattr(main, "repo", repo)
    monkeypatch.setattr(main, "queue", lambda: FakeQueue())
    monkeypatch.setattr(main.settings, "qstash_workflow_enabled", False)
    monkeypatch.setattr(main.settings, "inline_execution", False)
    monkeypatch.setattr(main.settings, "database_url", "postgresql://test")
    monkeypatch.setattr(main.settings, "redis_state_enabled", False)

    result = await main.recover_pending_dispatches()

    assert result == {"recovered": 0, "failed": 1, "skipped": 0}
    assert repo.failures[0]["output"]["failure_code"] == "dispatch_envelope_missing"


@pytest.mark.asyncio
async def test_qstash_recovery_republishes_missing_message_id_with_same_generation(monkeypatch):
    run_id = "44444444-4444-4444-8444-444444444444"
    envelope = {"run_id": run_id, "workflow": "competitor", "payload": {}, "dispatch_generation": 7}
    repo = FakeRepo([{"run_id": run_id, "status": "queued", "workflow": "competitor"}], {
        run_id: {"payload": envelope, "message_id": None, "generation": 7, "status": "queued"},
    })
    published = []
    async def publish(payload, actual_run_id, generation):
        published.append((payload, actual_run_id, generation))
        return "message-7"
    monkeypatch.setattr(main, "repo", repo)
    monkeypatch.setattr(main, "_publish_qstash_message", publish)
    monkeypatch.setattr(main.settings, "qstash_workflow_enabled", True)
    monkeypatch.setattr(main.settings, "inline_execution", False)
    monkeypatch.setattr(main.settings, "database_url", "postgresql://test")
    monkeypatch.setattr(main.settings, "redis_state_enabled", False)

    result = await main.recover_pending_dispatches()

    assert result == {"recovered": 1, "failed": 0, "skipped": 0}
    assert published == [(envelope, run_id, 7)]
    assert repo.dispatches[run_id]["message_id"] == "message-7"
