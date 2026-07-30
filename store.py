"""
Builds the OTLP span tree required by the spec, from stored run state only.
Never called with live objects / never triggers side effects — pure & replayable.

Span tree:
  SERVER   POST /v2/incidents
  └─ INTERNAL invoke_agent incident-response
     ├─ CLIENT   chat incident-plan                 (exactly one)
     ├─ INTERNAL execute_tool <toolName>             (one per logical action)
     │  └─ CLIENT POST tool/<toolName>               (one per physical attempt)
     ├─ INTERNAL incident.join                       (when diagnostics fan out)
     └─ INTERNAL approval_gate                       (when approval is required)
"""

SPAN_KIND_INTERNAL = 1
SPAN_KIND_SERVER = 2
SPAN_KIND_CLIENT = 3

STATUS_UNSET = 0
STATUS_OK = 1
STATUS_ERROR = 2


def _attr(key: str, value):
    if isinstance(value, bool):
        v = {"boolValue": value}
    elif isinstance(value, int):
        v = {"intValue": value}
    elif isinstance(value, float):
        v = {"doubleValue": value}
    else:
        v = {"stringValue": str(value)}
    return {"key": key, "value": v}


def _span(*, trace_id, span_id, parent_span_id, name, kind,
          attrs: dict, status_code: int = STATUS_UNSET,
          links: list[dict] | None = None, trace_state: str | None = None):
    span = {
        "traceId": trace_id,
        "spanId": span_id,
        "parentSpanId": parent_span_id or "",
        "name": name,
        "kind": kind,
        "attributes": [_attr(k, v) for k, v in attrs.items()],
        "status": {"code": status_code},
    }
    if links:
        span["links"] = links
    if trace_state:
        span["traceState"] = trace_state
    return span


def build_otlp(state: dict) -> dict:
    run_id = state["runId"]
    marker = state["publicMarker"]
    trace_id = state["traceId"]
    base_attrs = {"ga5.run.id": run_id, "ga5.public.marker": marker}

    spans = []

    # SERVER root — continues an incoming traceparent's parent span when present,
    # otherwise this is the root of a freshly started trace (parentSpanId "").
    spans.append(_span(
        trace_id=trace_id, span_id=state["serverSpanId"],
        parent_span_id=state.get("incomingParentSpanId") or None,
        name="POST /v2/incidents", kind=SPAN_KIND_SERVER,
        attrs=base_attrs, trace_state=state.get("tracestate"),
    ))

    # INTERNAL invoke_agent
    spans.append(_span(
        trace_id=trace_id, span_id=state["agentSpanId"], parent_span_id=state["serverSpanId"],
        name="invoke_agent incident-response", kind=SPAN_KIND_INTERNAL,
        attrs=base_attrs,
    ))

    # CLIENT chat incident-plan (exactly one)
    spans.append(_span(
        trace_id=trace_id, span_id=state["chatSpanId"], parent_span_id=state["agentSpanId"],
        name="chat incident-plan", kind=SPAN_KIND_CLIENT,
        attrs={
            **base_attrs,
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": state["modelName"],
        },
    ))

    diagnostic_action_spans = []

    for action in state["actions"]:  # one entry per logical action (actionId)
        execute_span_id = action["executeToolSpanId"]
        spans.append(_span(
            trace_id=trace_id, span_id=execute_span_id, parent_span_id=state["agentSpanId"],
            name=f"execute_tool {action['toolName']}", kind=SPAN_KIND_INTERNAL,
            attrs={
                **base_attrs,
                "ga5.action.id": action["actionId"],
                "gen_ai.tool.name": action["toolName"],
                "gen_ai.tool.call.id": action["callId"],
                "gen_ai.operation.name": "execute_tool",
            },
        ))

        if action["phase"] == "diagnostic":
            diagnostic_action_spans.append(execute_span_id)

        for att in action["attempts"]:  # one per physical attempt (1, 2, ...)
            status_code = STATUS_UNSET
            attrs = {
                **base_attrs,
                "ga5.action.id": action["actionId"],
                "ga5.attempt": att["attempt"],
                "ga5.receipt.id": att["receiptId"],
                "ga5.receipt.nonce": att["receiptNonce"],
                "http.request.method": "POST",
                "http.request.resend_count": att["attempt"] - 1,
            }
            if att.get("errorType"):
                attrs["error.type"] = str(att["errorType"])
                status_code = STATUS_ERROR
            elif att["httpStatus"] == 503:
                attrs["error.type"] = "503"
                status_code = STATUS_ERROR
            else:
                attrs["http.response.status_code"] = att["httpStatus"]
                status_code = STATUS_UNSET  # UNSET or OK both fine on success

            spans.append(_span(
                trace_id=trace_id, span_id=att["clientSpanId"], parent_span_id=execute_span_id,
                name=f"POST tool/{action['toolName']}", kind=SPAN_KIND_CLIENT,
                attrs=attrs, status_code=status_code,
            ))

    # INTERNAL incident.join (only when diagnostics fanned out, i.e. >1 diagnostic action)
    if len(diagnostic_action_spans) > 1:
        links = [{"traceId": trace_id, "spanId": sid} for sid in diagnostic_action_spans]
        spans.append(_span(
            trace_id=trace_id, span_id=state["joinSpanId"], parent_span_id=state["agentSpanId"],
            name="incident.join", kind=SPAN_KIND_INTERNAL,
            attrs=base_attrs, links=links,
        ))

    # INTERNAL approval_gate (only when approval was required)
    if state.get("approval"):
        appr = state["approval"]
        spans.append(_span(
            trace_id=trace_id, span_id=state["approvalGateSpanId"], parent_span_id=state["agentSpanId"],
            name="approval_gate", kind=SPAN_KIND_INTERNAL,
            attrs={
                **base_attrs,
                "ga5.approval.id": appr["approvalId"],
                "ga5.approval.receipt.nonce": appr.get("decisionNonce", ""),
            },
        ))

    return {
        "resourceSpans": [{
            "scopeSpans": [{"spans": spans}]
        }]
    }
