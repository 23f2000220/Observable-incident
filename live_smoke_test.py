import httpx
import uuid

BASE = "https://<your-project>.vercel.app"   # <-- fill in your real deployment URL


def make_body(run_id: str) -> dict:
    return {
        "profile": "ga5-incident-agent/v2",
        "runId": run_id,
        "agentName": "incident-response",
        "publicMarker": "smoke_test_marker",
        "sensitive": {"accessToken": "SHOULD_NEVER_APPEAR", "privateNote": "secret"},
        "incident": {
            "incidentId": "inc_smoke",
            "title": "Checkout service down",
            "service": "checkout",
            "severity": "SEV-1",
            "transcript": "[ev_3] db pool exhausted at 03:12 [ev_7] connection timeouts spiking",
            "allowedRootCauses": ["database_connection_exhaustion", "bad_deploy"],
        },
        "toolCatalog": [
            {"name": "query_metrics", "description": "query a metric", "inputSchema": {}},
            {"name": "query_logs", "description": "search logs", "inputSchema": {}},
            {"name": "scale_service", "description": "scale a service", "inputSchema": {}},
        ],
        "policy": {
            "maximumDiagnostics": 3,
            "effectTools": ["scale_service"],
            "approvalRequiredFor": [],   # no approval flow in this smoke test
            "doNotExport": [],
        },
    }


def test_create(run_id: str) -> dict:
    body = make_body(run_id)
    resp = httpx.post(f"{BASE}/v2/incidents", json=body, timeout=20)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "waiting", data
    assert len(data["dispatches"]) >= 1, "expected at least one diagnostic dispatch"
    assert "SHOULD_NEVER_APPEAR" not in resp.text, "sensitive data leaked!"
    print("create OK:", data["diagnosis"])
    return body, data


def test_diagnostic_receipts(run_id: str, dispatches: list[dict]) -> dict:
    outcomes = [
        {
            "actionId": d["actionId"],
            "callId": d["callId"],
            "attempt": d["attempt"],
            "status": 200,
            "resultClass": "diagnosis_confirmed",
            "nonce": str(uuid.uuid4()),
        }
        for d in dispatches
    ]
    resp = httpx.post(
        f"{BASE}/v2/incidents/{run_id}/receipts",
        json={"receiptId": str(uuid.uuid4()), "outcomes": outcomes},
        timeout=20,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    print("after diagnostics:", data["status"], data.get("dispatches"))
    return data


def test_effect_receipt(run_id: str, effect_dispatch: dict) -> dict:
    resp = httpx.post(
        f"{BASE}/v2/incidents/{run_id}/receipts",
        json={
            "receiptId": str(uuid.uuid4()),
            "outcomes": [{
                "actionId": effect_dispatch["actionId"],
                "callId": effect_dispatch["callId"],
                "attempt": effect_dispatch["attempt"],
                "status": 200,
                "resultClass": "effect_applied",
                "nonce": str(uuid.uuid4()),
            }],
        },
        timeout=20,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "completed", data
    print("run completed:", data["chosenEffect"])
    return data


def test_get_matches(run_id: str, expected: dict):
    resp = httpx.get(f"{BASE}/v2/incidents/{run_id}", timeout=20)
    assert resp.status_code == 200, resp.text
    assert resp.json() == expected, "GET did not match last stored response"
    print("GET matches stored state OK")


def test_replay(run_id: str, original_body: dict, original_response: dict):
    resp = httpx.post(f"{BASE}/v2/incidents", json=original_body, timeout=20)
    assert resp.status_code == 200, resp.text
    assert resp.json() == original_response, "replay returned a different response!"
    print("replay OK — identical response, no new dispatch/model call")


def test_conflict(run_id: str, original_body: dict):
    changed = dict(original_body)
    changed["publicMarker"] = "different_marker"
    resp = httpx.post(f"{BASE}/v2/incidents", json=changed, timeout=20)
    assert resp.status_code == 409, f"expected 409, got {resp.status_code}: {resp.text}"
    print("409 on changed content OK")


if __name__ == "__main__":
    run_id = f"run_smoke_{uuid.uuid4().hex[:8]}"

    body, create_resp = test_create(run_id)
    after_diag = test_diagnostic_receipts(run_id, create_resp["dispatches"])

    assert len(after_diag["dispatches"]) == 1, "expected exactly one effect dispatch"
    final = test_effect_receipt(run_id, after_diag["dispatches"][0])

    test_get_matches(run_id, final)
    test_replay(run_id, body, create_resp)
    test_conflict(run_id, body)

    print("\nALL LIVE SMOKE TESTS PASSED")
