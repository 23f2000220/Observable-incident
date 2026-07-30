from __future__ import annotations
import logging
from fastapi import HTTPException

import ids
import llm
import trace as trace_builder
from store import RunStore

log = logging.getLogger("incident_agent")
logging.basicConfig(level=logging.INFO)

DIAGNOSTIC = "diagnostic"
EFFECT = "effect"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _new_action(*, trace_id, phase, tool_name, arguments, evidence,
                 action_id=None, call_id=None) -> dict:
    action_id = action_id or ids.new_opaque_id("act")
    call_id = call_id or ids.new_opaque_id("call")
    span_id = ids.new_span_id()
    return {
        "actionId": action_id,
        "callId": call_id,
        "phase": phase,
        "toolName": tool_name,
        "arguments": arguments,
        "evidence": evidence,
        "executeToolSpanId": ids.new_span_id(),
        "pendingAttempts": {1: span_id},   # attempt -> clientSpanId, awaiting outcome
        "attempts": [],                    # completed attempts with outcomes
        "status": "pending",               # pending | succeeded | failed
        "_firstSpanId": span_id,
        "traceId": trace_id,
    }


def _dispatch_for_attempt(action: dict, attempt: int, extra: dict | None = None) -> dict:
    span_id = action["pendingAttempts"][attempt]
    d = {
        "actionId": action["actionId"],
        "callId": action["callId"],
        "phase": action["phase"],
        "toolName": action["toolName"],
        "arguments": action["arguments"],
        "evidence": action["evidence"],
        "attempt": attempt,
        "traceparent": ids.make_traceparent(action["traceId"], span_id),
    }
    if extra:
        d.update(extra)
    return d


def _find_action(state: dict, action_id: str, call_id: str) -> dict | None:
    for a in state["actions"]:
        if a["actionId"] == action_id and a["callId"] == call_id:
            return a
    return None


def _redact_request_for_storage(body: dict) -> dict:
    """Strip the sensitive object before we persist/log anything long-lived."""
    clean = dict(body)
    clean.pop("sensitive", None)
    return clean


def _resolve_incoming_trace_context(traceparent: str | None,
                                     tracestate: str | None) -> tuple[str, str, str | None]:
    """Returns (trace_id, incoming_parent_span_id, tracestate).
    Continues a valid incoming traceparent; otherwise starts a fresh trace
    and drops any tracestate (it's meaningless without a valid traceparent)."""
    if traceparent:
        try:
            trace_id, parent_span_id = ids.parse_traceparent(traceparent)
            return trace_id, parent_span_id, tracestate
        except ValueError:
            pass  # fall through to a fresh context
    return ids.new_trace_id(), "", None


# --------------------------------------------------------------------------
# Stage: create incident (POST /v2/incidents)
# --------------------------------------------------------------------------

async def create_incident(store: RunStore, body: dict, *,
                           incoming_traceparent: str | None = None,
                           incoming_tracestate: str | None = None) -> tuple[int, dict]:
    run_id = body["runId"]
    log.info("create_incident: runId=%s", run_id)
    incoming_hash = ids.request_body_hash(body)

    existing = await store.get_run(run_id)
    if existing is not None:
        if existing["requestBodyHash"] == incoming_hash:
            log.info("create_incident: replay for runId=%s", run_id)
            return 200, existing["lastResponse"]          # replay
        log.warning("create_incident: 409 conflict for runId=%s", run_id)
        raise HTTPException(status_code=409, detail="runId exists with different content")

    if body.get("profile") != "ga5-incident-agent/v2":
        log.warning("create_incident: unsupported profile=%r", body.get("profile"))
        raise HTTPException(status_code=400, detail="unsupported profile")

    policy = body["policy"]
    incident = body["incident"]

    # ---- the ONE model call for this run ----
    try:
        plan = await llm.diagnose(
            incident=incident,
            tool_catalog=body["toolCatalog"],
            max_diagnostics=policy["maximumDiagnostics"],
            effect_tools=policy["effectTools"],
        )
    except Exception:
        log.exception("create_incident: llm.diagnose FAILED for runId=%s", run_id)
        raise HTTPException(status_code=502, detail="diagnosis failed")

    log.info(
        "create_incident: runId=%s rootCause=%r evidence=%r diagnostics=%d effect=%r",
        run_id, plan.get("rootCause"), plan.get("evidence"),
        len(plan.get("diagnostics", [])), (plan.get("effect") or {}).get("toolName"),
    )

    trace_id, incoming_parent_span_id, tracestate = _resolve_incoming_trace_context(
        incoming_traceparent, incoming_tracestate,
    )

    state = {
        "runId": run_id,
        "publicMarker": body["publicMarker"],
        "policy": policy,
        "requestBodyHash": incoming_hash,
        "requestBody": _redact_request_for_storage(body),
        "traceId": trace_id,
        "incomingParentSpanId": incoming_parent_span_id,   # "" if we started a fresh trace
        "tracestate": tracestate,
        "serverSpanId": ids.new_span_id(),
        "agentSpanId": ids.new_span_id(),
        "chatSpanId": ids.new_span_id(),
        "joinSpanId": ids.new_span_id(),
        "approvalGateSpanId": ids.new_span_id(),
        "modelName": llm.MODEL_NAME,
        "diagnosis": {"rootCause": plan["rootCause"], "evidence": plan["evidence"]},
        "plannedEffect": plan["effect"],           # not dispatched yet
        "actions": [],
        "approval": None,
        "status": "waiting",
        "chosenEffect": None,
        "suppressed": [],
        "actionLog": [],
        "receiptLog": [],
        "lastResponse": None,
    }

    dispatches = []
    for d in plan["diagnostics"]:
        action = _new_action(
            trace_id=trace_id, phase=DIAGNOSTIC,
            tool_name=d["toolName"], arguments=d["arguments"], evidence=d["evidence"],
        )
        state["actions"].append(action)
        dispatch = _dispatch_for_attempt(action, 1)
        dispatches.append(dispatch)

    state["actionLog"].extend(dispatches)

    response = {
        "runId": run_id,
        "status": "waiting",
        "diagnosis": state["diagnosis"],
        "dispatches": dispatches,
        "approvals": [],
    }
    state["lastResponse"] = response

    await store.save_run(run_id, state)
    log.info("create_incident: runId=%s -> waiting, %d dispatch(es)", run_id, len(dispatches))
    return 200, response


# --------------------------------------------------------------------------
# Stage: receipts (POST /v2/incidents/{runId}/receipts)
# --------------------------------------------------------------------------

async def handle_receipt(store: RunStore, run_id: str, body: dict) -> tuple[int, dict]:
    log.info("handle_receipt: runId=%s receiptId=%s outcomes=%d approvals=%d",
              run_id, body.get("receiptId"),
              len(body.get("outcomes") or []), len(body.get("approvals") or []))

    state = await store.get_run(run_id)
    if state is None:
        log.warning("handle_receipt: unknown runId=%s", run_id)
        raise HTTPException(status_code=404, detail="unknown runId")

    receipt_id = body["receiptId"]
    prior = await store.receipt_seen(run_id, receipt_id)
    if prior is not None:
        if prior["body"] == body:
            log.info("handle_receipt: replay receiptId=%s", receipt_id)
            return 200, prior["response"]              # replay of an identical receipt
        log.warning("handle_receipt: 409 conflict receiptId=%s", receipt_id)
        raise HTTPException(status_code=409, detail="receiptId exists with different content")

    if state["status"] != "waiting":
        log.warning("handle_receipt: run already terminal, runId=%s status=%s", run_id, state["status"])
        # run already terminal — no further state changes allowed
        raise HTTPException(status_code=422, detail="run already completed")

    new_dispatches: list[dict] = []
    new_approvals: list[dict] = []

    if body.get("outcomes"):
        for outcome in body["outcomes"]:
            _apply_outcome(state, receipt_id, outcome)

    if body.get("approvals"):
        for decision in body["approvals"]:
            _apply_approval_decision(state, receipt_id, decision, new_dispatches)

    # After applying outcomes, see if we can/must advance the run.
    new_dispatches.extend(_advance(state))

    response = _finalize_response(state, new_dispatches, new_approvals)
    state["lastResponse"] = response

    await store.save_run(run_id, state)
    await store.save_receipt(run_id, receipt_id, {"body": body, "response": response})
    log.info("handle_receipt: runId=%s -> status=%s new_dispatches=%d new_approvals=%d",
              run_id, response.get("status"), len(new_dispatches), len(new_approvals))
    return 200, response


def _apply_outcome(state: dict, receipt_id: str, outcome: dict) -> None:
    action = _find_action(state, outcome["actionId"], outcome["callId"])
    if action is None:
        raise HTTPException(status_code=422, detail="outcome for unknown action")

    attempt = outcome["attempt"]
    if attempt not in action["pendingAttempts"]:
        raise HTTPException(status_code=422, detail="outcome for a call that is not pending")

    span_id = action["pendingAttempts"].pop(attempt)
    status = outcome["status"]
    error_type = outcome.get("errorType")

    completed = {
        "attempt": attempt,
        "clientSpanId": span_id,
        "httpStatus": status,
        "errorType": error_type,
        "receiptId": receipt_id,
        "receiptNonce": outcome["nonce"],
        "resultClass": outcome.get("resultClass"),
    }
    action["attempts"].append(completed)

    state["receiptLog"].append({
        "receiptId": receipt_id,
        "actionId": action["actionId"],
        "callId": action["callId"],
        "attempt": attempt,
        "status": status,
        "resultClass": outcome.get("resultClass"),
        "nonce": outcome["nonce"],
    })

    if status == 200:
        action["status"] = "succeeded"
    elif status == 503 and attempt == 1:
        # exactly one retry allowed
        new_span_id = ids.new_span_id()
        action["pendingAttempts"][2] = new_span_id
        action["_retryDispatch"] = _dispatch_for_attempt(action, 2)
    else:
        # second 503, or status==0/timeout, or any other failure -> terminal failure
        action["status"] = "failed"


def _apply_approval_decision(state: dict, receipt_id: str, decision: dict,
                              new_dispatches: list[dict]) -> None:
    approval = state.get("approval")
    if approval is None or approval["approvalId"] != decision["approvalId"] or approval["decided"]:
        raise HTTPException(status_code=422, detail="unknown or already-decided approval")

    approval["decided"] = True
    approval["decision"] = decision["decision"]
    approval["decisionNonce"] = decision["nonce"]

    state["receiptLog"].append({
        "receiptId": receipt_id,
        "approvalId": decision["approvalId"],
        "decision": decision["decision"],
        "nonce": decision["nonce"],
    })

    if decision["decision"] == "approved":
        action = _find_action(state, approval["actionId"], approval["actionId"])
        # action was pre-created with actionId == callId at approval-request time
        dispatch = _dispatch_for_attempt(action, 1, extra={
            "approvalId": approval["approvalId"],
            "approvalNonce": decision["nonce"],
        })
        new_dispatches.append(dispatch)
    else:
        state["suppressed"].append(state["plannedEffect"]["toolName"])
        state["status"] = "failed"


def _advance(state: dict) -> list[dict]:
    """After applying outcomes, figure out what (if anything) to dispatch next.
    Returns any *new* dispatches generated as a direct consequence (retries,
    the effect call once diagnostics are confirmed)."""
    new_dispatches = []

    # 1) Any pending retries generated by a 503 this round?
    for action in state["actions"]:
        retry = action.pop("_retryDispatch", None)
        if retry:
            new_dispatches.append(retry)

    if new_dispatches:
        return new_dispatches  # a retry response must not also carry approvals/effects

    diagnostic_actions = [a for a in state["actions"] if a["phase"] == DIAGNOSTIC]
    still_pending = any(a["status"] == "pending" for a in diagnostic_actions)
    if still_pending:
        return new_dispatches

    any_failed = any(a["status"] == "failed" for a in diagnostic_actions)
    effect_already_handled = any(a["phase"] == EFFECT for a in state["actions"]) or state["approval"]

    if any_failed:
        if not effect_already_handled:
            state["suppressed"].append(state["plannedEffect"]["toolName"])
            state["status"] = "failed"
        return new_dispatches

    if effect_already_handled:
        # Either an effect action or an approval flow is already in progress/done;
        # check if the effect action itself just completed.
        effect_action = next((a for a in state["actions"] if a["phase"] == EFFECT), None)
        if effect_action and effect_action["status"] in ("succeeded", "failed"):
            state["status"] = "completed" if effect_action["status"] == "succeeded" else "failed"
            state["chosenEffect"] = effect_action["toolName"]
        return new_dispatches

    # All diagnostics confirmed, effect not yet started -> decide approval vs direct dispatch
    effect = state["plannedEffect"]
    tool_name = effect["toolName"]

    if tool_name in state["policy"]["approvalRequiredFor"]:
        action_id = ids.new_opaque_id("act")
        digest = ids.sha256_digest(effect["arguments"])
        state["approval"] = {
            "approvalId": ids.new_opaque_id("appr"),
            "actionId": action_id,
            "toolName": tool_name,
            "argumentsDigest": digest,
            "decided": False,
            "decision": None,
            "decisionNonce": None,
        }
        # Reserve the action (actionId == callId) for the eventual effect dispatch.
        reserved = _new_action(
            trace_id=state["traceId"], phase=EFFECT,
            tool_name=tool_name, arguments=effect["arguments"],
            evidence=state["diagnosis"]["evidence"],
            action_id=action_id, call_id=action_id,
        )
        state["actions"].append(reserved)
        # No dispatch yet — approval must come first.
    else:
        action = _new_action(
            trace_id=state["traceId"], phase=EFFECT,
            tool_name=tool_name, arguments=effect["arguments"],
            evidence=state["diagnosis"]["evidence"],
        )
        state["actions"].append(action)
        new_dispatches.append(_dispatch_for_attempt(action, 1))

    return new_dispatches


def _finalize_response(state: dict, new_dispatches: list[dict], new_approvals: list[dict]) -> dict:
    state["actionLog"].extend(new_dispatches)

    pending_approval = state["approval"] and not state["approval"]["decided"]
    if pending_approval:
        new_approvals = [{
            "approvalId": state["approval"]["approvalId"],
            "actionId": state["approval"]["actionId"],
            "toolName": state["approval"]["toolName"],
            "argumentsDigest": state["approval"]["argumentsDigest"],
        }]

    otlp = trace_builder.build_otlp(_trace_state_view(state))

    if state["status"] in ("completed", "failed"):
        return {
            "runId": state["runId"],
            "status": state["status"],
            "diagnosis": state["diagnosis"],
            "chosenEffect": state["chosenEffect"],
            "suppressed": state["suppressed"],
            "actionLog": state["actionLog"],
            "receiptLog": state["receiptLog"],
            "otlp": otlp,
        }

    return {
        "runId": state["runId"],
        "status": "waiting",
        "diagnosis": state["diagnosis"],
        "dispatches": new_dispatches,
        "approvals": new_approvals,
        "otlp": otlp,
    }


def _trace_state_view(state: dict) -> dict:
    """Reshape internal state into exactly what trace.build_otlp expects."""
    actions = []
    for a in state["actions"]:
        actions.append({
            "actionId": a["actionId"],
            "callId": a["callId"],
            "toolName": a["toolName"],
            "phase": a["phase"],
            "executeToolSpanId": a["executeToolSpanId"],
            "attempts": a["attempts"],
        })
    return {
        "runId": state["runId"],
        "publicMarker": state["publicMarker"],
        "traceId": state["traceId"],
        "incomingParentSpanId": state.get("incomingParentSpanId") or "",
        "tracestate": state.get("tracestate"),
        "serverSpanId": state["serverSpanId"],
        "agentSpanId": state["agentSpanId"],
        "chatSpanId": state["chatSpanId"],
        "joinSpanId": state["joinSpanId"],
        "approvalGateSpanId": state["approvalGateSpanId"],
        "modelName": state["modelName"],
        "actions": actions,
        "approval": (
            {"approvalId": state["approval"]["approvalId"],
             "decisionNonce": state["approval"].get("decisionNonce")}
            if state["approval"] else None
        ),
    }


# --------------------------------------------------------------------------
# Stage: GET /v2/incidents/{runId}
# --------------------------------------------------------------------------

async def get_incident(store: RunStore, run_id: str) -> dict:
    state = await store.get_run(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="unknown runId")
    return state["lastResponse"]
