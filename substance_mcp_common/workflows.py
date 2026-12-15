"""Pure stage state machine with host-external monotonic deadlines (R03/C06/S02/§9)."""
import dataclasses
import time
import uuid
from .errors import PreconditionError
from .request_ledger import request_digest
from .workflow_store import WorkflowStore


@dataclasses.dataclass
class StageResult:
    run_id: str
    stage_id: str
    attempt_id: str | None
    state: str  # succeeded | failed | failed_no_effect | blocked_unknown | skipped
    receipt: dict | None = None
    observation: dict | None = None
    error: dict | None = None


@dataclasses.dataclass
class RunResult:
    run_id: str
    state: str  # succeeded | failed | blocked_unknown
    stage_results: list[StageResult]


def execute_ready_stage(store: WorkflowStore, product_adapter, run_id: str, stage: dict, *,
                        owner: str = "orchestrator", deadline_monotonic: float | None = None,
                        poll_interval: float = 0.25) -> StageResult:
    """Execute one stage with durable pre-submit intent and finite external clock."""
    stage_id = stage["stage_id"]
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        return StageResult(
            run_id=run_id, stage_id=stage_id, attempt_id=None, state="blocked_unknown",
            error={"code": "stage_deadline_exceeded", "message": "External stage deadline expired before claiming stage."},
        )
    attempt = store.claim_stage(run_id, stage_id, owner, preconditions=stage.get("preconditions"))
    attempt_id = attempt["attempt_id"]
    request_id = stage.get("request_id") or str(uuid.uuid4())
    operation = stage["operation"]
    args = stage.get("args", {})
    payload_digest = request_digest(operation, args)
    target = stage.get("target") or {}
    session = product_adapter.current_session() if hasattr(product_adapter, "current_session") else None

    # 1. Durable intent commit BEFORE any native submission.
    store.record_intent(attempt_id, request_id, payload_digest, target, native_session=session)

    # 2. Submit within remaining monotonic budget.
    remaining = None if deadline_monotonic is None else max(0.0, deadline_monotonic - time.monotonic())
    if remaining is not None and remaining <= 0:
        store.record_receipt(
            attempt_id,
            {"status": "outcome_unknown", "changes_applied": "unknown",
             "error": {"code": "stage_deadline_exceeded", "message": "External deadline expired after intent commit."}},
            terminal=True, state="blocked_unknown",
        )
        return StageResult(run_id=run_id, stage_id=stage_id, attempt_id=attempt_id, state="blocked_unknown",
                           error={"code": "stage_deadline_exceeded", "message": "External deadline expired after intent commit."})

    try:
        response = product_adapter.submit(
            operation, args, request_id=request_id, deadline_monotonic=deadline_monotonic,
        )
    except Exception as exc:
        receipt = {"status": "outcome_unknown", "changes_applied": "unknown",
                   "error": {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}}
        store.record_receipt(attempt_id, receipt, terminal=True, state="blocked_unknown")
        return StageResult(run_id=run_id, stage_id=stage_id, attempt_id=attempt_id,
                           state="blocked_unknown", receipt=receipt, error=receipt["error"])

    store.record_sub_request(attempt_id, {
        "request_id": request_id, "operation": operation, "digest": payload_digest,
        "status": response.get("status"), "changes_applied": response.get("changes_applied"),
        "job_id": response.get("job_id"),
    })

    # 3. Poll accepted async job bounded by external monotonic clock.
    if response.get("status") == "accepted":
        store.record_receipt(attempt_id, response, terminal=False)
        job_id = response.get("job_id")
        while True:
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                timeout_receipt = {
                    "status": "outcome_unknown", "job_id": job_id, "changes_applied": "unknown",
                    "error": {"code": "external_stage_deadline", "message": "External stage deadline expired while polling job; native fence preserved."},
                }
                store.record_receipt(attempt_id, timeout_receipt, terminal=True, state="blocked_unknown")
                return StageResult(run_id=run_id, stage_id=stage_id, attempt_id=attempt_id,
                                   state="blocked_unknown", receipt=timeout_receipt, error=timeout_receipt["error"])
            poll = product_adapter.poll_job(job_id, deadline_monotonic=deadline_monotonic)
            if poll.get("status") != "success":
                unknown = {"status": "outcome_unknown", "job_id": job_id, "changes_applied": "unknown",
                           "error": poll.get("error") or {"code": "poll_failed", "message": "Job polling did not succeed."}}
                store.record_receipt(attempt_id, unknown, terminal=True, state="blocked_unknown")
                return StageResult(run_id=run_id, stage_id=stage_id, attempt_id=attempt_id,
                                   state="blocked_unknown", receipt=unknown, error=unknown["error"])
            job = poll.get("data") or {}
            job_state = job.get("state")
            if job_state == "succeeded":
                final = {"status": "success", "job_id": job_id, "changes_applied": True, "data": job.get("data")}
                response = final
                break
            if job_state in ("failed", "cancelled", "outcome_unknown"):
                final_state = "blocked_unknown" if job_state == "outcome_unknown" else "failed"
                final = {"status": "outcome_unknown" if job_state == "outcome_unknown" else "error",
                         "job_id": job_id, "changes_applied": "unknown", "data": job, "error": job.get("error")}
                store.record_receipt(attempt_id, final, terminal=True, state=final_state)
                return StageResult(run_id=run_id, stage_id=stage_id, attempt_id=attempt_id,
                                   state=final_state, receipt=final, error=job.get("error"))
            sleep_time = poll_interval
            if deadline_monotonic is not None:
                sleep_time = min(sleep_time, max(0.0, deadline_monotonic - time.monotonic()))
            if sleep_time > 0:
                time.sleep(sleep_time)

    # 4. Optional post-stage observation/verification.
    observation = None
    if response.get("status") == "success" and hasattr(product_adapter, "verify_stage"):
        observation = product_adapter.verify_stage(stage, response)
        store.record_observation(attempt_id, observation)
        if observation and observation.get("verified") is False:
            failed_receipt = {**response, "status": "error", "error": observation.get("error") or {
                "code": "stage_verification_failed", "message": "Post-stage verification did not match contract."}}
            store.record_receipt(attempt_id, failed_receipt, terminal=True, state="failed")
            return StageResult(run_id=run_id, stage_id=stage_id, attempt_id=attempt_id,
                               state="failed", receipt=failed_receipt, observation=observation,
                               error=failed_receipt["error"])

    saved = store.record_receipt(attempt_id, response, terminal=True)
    return StageResult(
        run_id=run_id, stage_id=stage_id, attempt_id=attempt_id, state=saved["state"],
        receipt=response, observation=observation, error=response.get("error"),
    )


def resume_run(store: WorkflowStore, product_adapter, run_id: str, *,
               current_inputs=None, current_spec_digest=None, owner: str = "orchestrator",
               deadline_monotonic: float | None = None) -> RunResult:
    """Resume a durable run without ever auto-replaying unknown intents (§9.3)."""
    run = store.get_run(run_id)
    if current_inputs is not None and current_spec_digest is not None:
        store.check_inputs_unchanged(run_id, current_inputs, current_spec_digest)
    plan_by_id = {item["stage_id"]: item for item in run["plan"]}
    results = []
    overall = "succeeded"
    for stage_row in run["stages"]:
        sid = stage_row["stage_id"]
        st = stage_row["state"]
        if st == "succeeded":
            results.append(StageResult(run_id=run_id, stage_id=sid, attempt_id=stage_row["completed_attempt_id"], state="skipped"))
            continue
        if st in ("possibly_submitted", "blocked_unknown"):
            attempt_id = stage_row["active_attempt_id"]
            if attempt_id and hasattr(product_adapter, "reconcile_attempt"):
                observed = product_adapter.reconcile_attempt(store.get_attempt(attempt_id), deadline_monotonic=deadline_monotonic)
                reconciled = store.reconcile(attempt_id, observed)
                if reconciled["state"] == "succeeded":
                    results.append(StageResult(run_id=run_id, stage_id=sid, attempt_id=attempt_id, state="succeeded", receipt=reconciled.get("receipt")))
                    continue
                if reconciled["state"] == "blocked_unknown":
                    results.append(StageResult(run_id=run_id, stage_id=sid, attempt_id=attempt_id, state="blocked_unknown", receipt=reconciled.get("receipt")))
                    overall = "blocked_unknown"
                    break
            else:
                results.append(StageResult(
                    run_id=run_id, stage_id=sid, attempt_id=attempt_id, state="blocked_unknown",
                    error={"code": "unresolved_intent_blocked", "message": "Unresolved prior intent requires explicit reconciliation; automatic replay is disabled."},
                ))
                overall = "blocked_unknown"
                break
        # Safe to execute (not_started or reconciled failed_no_effect)
        res = execute_ready_stage(store, product_adapter, run_id, plan_by_id[sid],
                                  owner=owner, deadline_monotonic=deadline_monotonic)
        results.append(res)
        if res.state != "succeeded":
            overall = "blocked_unknown" if res.state == "blocked_unknown" else "failed"
            break
    return RunResult(run_id=run_id, state=overall, stage_results=results)
