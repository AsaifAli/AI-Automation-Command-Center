# FlowPilot Deployment Readiness

Historical audit snapshot: 15 November 2026. The findings below were superseded by later implementation work.

## Coordinated remediation verification — 22 December 2026

Latest verified `main` code commit: `918c41417e299c9f8e0d697aed7fe3e9bc9d46a6` — bounded Redis recovery paging and clean regression-test imports.

Latest GitHub Actions run: [CI run 50879066602](https://github.com/AsaifAli/AI-Automation-Command-Center/actions/runs/50879066602), successful.

- Ruff: passed.
- Backend tests: **250 passed**, 6 warnings.
- Workflow evaluation suite: passed.
- Python compile check: passed.
- Docker Compose configuration validation: passed.
- Application image build: passed.
- Redis recovery pages through up to 100,000 recent records and returns the oldest active candidates up to the 10,000-run cap; a regression fixture proves it finds old active runs behind terminal history.

Current code-level controls verified in source and regression coverage:

- Run reads and approval decisions are owner-scoped for workspace principals; admin cross-owner access is explicit.
- Approval transitions require the run to be awaiting approval; content drafts are decided individually and duplicate item decisions are rejected.
- Dispatch envelopes and generation IDs are persisted before queue publication. Startup recovery re-enqueues missing RQ jobs using the same generation, skips jobs still in an active queue state, and does not replay terminal jobs.
- Claimed RQ runs whose job disappeared or reached a terminal state are marked failed for manual review rather than replayed. QStash claimed runs are left untouched because the service does not independently query QStash delivery state.
- Run creation accepts an optional owner-scoped `Idempotency-Key`; repeated same-payload requests return the original run, changed payload reuse returns HTTP 409, and concurrent Redis creation is atomic.
- Unknown/BYOK token cost is represented as unavailable (`null`), not as a misleading USD 0.00 estimate.

These are repository/CI results, not live Render acceptance.

## Cross-service trust contract update — 22 December 2026

Current FlowPilot main code/test head: 3c2692a9df24c9be79ad84ee713ad448cd259814.
CI: [run 50886163116](https://github.com/AsaifAli/AI-Automation-Command-Center/actions/runs/50886163116) — **passed**.

- FlowPilot now requires a 64-character lowercase hexadecimal `owner_scope` in the Gateway status response. Missing or malformed scope returns a gateway-contract error; the API no longer derives a substitute tenant from the bearer token.
- Regression coverage checks missing, malformed, uppercase and short scopes, and existing RBAC fixtures now carry the authoritative scope.
- The Studio proxy integration was updated in the companion website repository: validated `Idempotency-Key` is forwarded only for FlowPilot `POST /api/v1/runs`; the same request correlation value is forwarded as `X-Request-ID` and `X-Correlation-ID`. See the Frontend Foundation `docs/SESSION-CONTRACT.md` for the browser/BFF contract.

This does not change the existing external gates for production BYOK execution, persistent worker recovery, restore drills, or hosted monitoring. The Studio repository's own quality job is still subject to runner-startup verification.

## Remaining production and external acceptance gates

1. **Outbox/dispatch guarantee — PARTIAL:** generation-scoped persisted dispatch plus startup reconciliation closes the primary enqueue crash window, but there is no single database/queue transaction. RQ claimed-job loss is marked for review without replay. QStash claimed deliveries are intentionally not requeued without authoritative remote status. Redis recovery pages through up to 100,000 recent run records to find the oldest up to 10,000 queued/running candidates; investigate `dispatch_recovery_redis_scan_limit_reached` and startup recovery counts before declaring all historical runs reconciled.
2. **Spend controls — OPEN:** usage metadata now distinguishes unknown cost from zero cost, but hard per-workspace budgets, concurrent inference ceilings and provider spend enforcement are not implemented or live-accepted. The shared Gateway now supports optional UTC-day token allowances via `DAILY_TOKEN_BUDGET_PER_OWNER` and `DAILY_TOKEN_BUDGET_PER_SESSION`; both default to disabled and must be explicitly configured. These are token quotas, not USD spend ceilings or provider billing enforcement.
3. **Live Gateway/BYOK — EXTERNAL:** project-bound handoff, encrypted job credential storage and worker consumption have repository tests, but a real Studio → Gateway → API → worker → provider acceptance run has not been captured.
4. **Durability/restore — EXTERNAL:** hosted PostgreSQL/Redis configuration, backup policy, restore drill, RPO/RTO and rollback have not been demonstrated against production.
5. **Monitoring — PARTIAL/EXTERNAL:** telemetry and local instrumentation exist; the selected hosted deployment must be verified for traces, metrics, alert delivery and on-call paging.
6. **Branch governance — OPEN:** GitHub reports `main` as unprotected. Enable required CI checks and prohibit force-pushes through repository settings; the source connector cannot apply this account-level setting.
7. **No production certification:** do not label this deployment production-ready until the live acceptance checklist and external gates above have evidence attached.

## Historical verification record — superseded

Latest commit: `c8bad65` — `fix: organize smoke test imports`.

Latest inspected GitHub Actions run: [CI #28](https://github.com/AsaifAli/AI-Automation-Command-Center/actions/runs/43744181012), successful.

- Ruff: all checks passed.
- Automated tests: 85 passed, 3 non-blocking deprecation warnings.
- Workflow evaluations: 4/4 passed.
- Python compile check: passed.
- `docker compose config --quiet`: passed.
- Application Docker image build: passed.

Earlier user-provided local Docker logs also showed the four workflow types completing and an outreach approval being recorded. Those local results are useful evidence, but they are not a live Render acceptance test.

## Historical audit findings — superseded

1. Tenant/session ownership is not enforced on run history or run lookup. The public UI shares a server-side operator credential and reads shared run history. Do not use the public demo for confidential multi-client data until this is fixed.
2. Public live inference has no verified per-session/user quota, concurrency limit, or spend ceiling.
3. Approval endpoint does not currently enforce completed-only decisions or prevent conflicting repeated decisions.
4. Queue dispatch and PostgreSQL run creation are not protected by a transactional outbox; stale `queued`/`running` jobs need recovery/reconciliation.
5. The durable Render Blueprint has not been shown deployed and acceptance-tested in this audit.
6. Production Blueprint sets `OTEL_ENABLED=false`; the local monitoring stack is not provisioned in that Render topology.
7. Database restore, queue restart recovery, and rollback have not been demonstrated against the deployed topology.
8. Shared Gateway project allowlist, live one-time BYOK handoff, encrypted credential persistence, worker consumption, and real model output still need live acceptance.
9. Root README was previously an internal smoke-test patch note and should be replaced by the bundled project README.
10. `main` branch protection is disabled. Require CI checks before merging/releasing.

## Deployment modes

### `render.yaml`

Two web services: API and UI. It uses inline execution and ephemeral run state. No Render PostgreSQL, persistent Key Value, RQ worker, or scheduler is provisioned. Treat it as a controlled portfolio demo, not a durable production service.

### `render.production.yaml`

Paid durable topology: API, UI, worker, scheduler, PostgreSQL, and persistent Key Value. It requires resource/cost review, secrets configuration, shared Gateway allowlist configuration, monitoring plan, backup plan, and all live acceptance tests in `docs/PRODUCTION_ACCEPTANCE.md`.

## Status language

Use **CI passing** for the current code state. Do not describe FlowPilot as a fully validated production deployment until the P0/P1 blockers in `docs/PRODUCTION_GAP_REGISTER.md` are closed and the live acceptance tests have evidence attached.
