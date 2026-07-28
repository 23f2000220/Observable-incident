from __future__ import annotations
from typing import Optional, Literal
from pydantic import BaseModel


# ---------- Incoming request ----------

class Incident(BaseModel):
    incidentId: str
    title: str
    service: str
    severity: str
    transcript: str
    allowedRootCauses: list[str]


class ToolSpec(BaseModel):
    name: str
    description: str
    inputSchema: dict


class Policy(BaseModel):
    maximumDiagnostics: int
    effectTools: list[str]
    approvalRequiredFor: list[str]
    doNotExport: list[str]


class IncidentRequest(BaseModel):
    profile: str
    runId: str
    agentName: str
    publicMarker: str
    sensitive: dict
    incident: Incident
    toolCatalog: list[ToolSpec]
    policy: Policy


# ---------- Outgoing response ----------

class Diagnosis(BaseModel):
    rootCause: str
    evidence: list[str]


class Dispatch(BaseModel):
    actionId: str
    callId: str
    phase: Literal["diagnostic", "effect"]
    toolName: str
    arguments: dict
    evidence: list[str]
    attempt: int
    traceparent: str
    # only present on an approved effect dispatch
    approvalId: Optional[str] = None
    approvalNonce: Optional[str] = None


class Approval(BaseModel):
    approvalId: str
    actionId: str
    toolName: str
    argumentsDigest: str


class ReceiptLogEntry(BaseModel):
    receiptId: str
    actionId: Optional[str] = None
    callId: Optional[str] = None
    attempt: Optional[int] = None
    status: Optional[int] = None
    resultClass: Optional[str] = None
    approvalId: Optional[str] = None
    decision: Optional[str] = None
    nonce: str


class IncidentResponse(BaseModel):
    runId: str
    status: Literal["waiting", "completed", "failed"]
    diagnosis: Diagnosis
    dispatches: Optional[list[Dispatch]] = None
    approvals: Optional[list[Approval]] = None
    chosenEffect: Optional[str] = None
    suppressed: Optional[list[str]] = None
    actionLog: Optional[list[Dispatch]] = None
    receiptLog: Optional[list[ReceiptLogEntry]] = None
    otlp: Optional[dict] = None


# ---------- Receipts (grader -> us) ----------

class Outcome(BaseModel):
    actionId: str
    callId: str
    attempt: int
    status: int                        # 200, 503, or 0 (see errorType)
    errorType: Optional[str] = None    # e.g. "timeout"
    resultClass: Optional[str] = None
    nonce: str


class ApprovalDecision(BaseModel):
    approvalId: str
    decision: str                      # "approved" | "denied"
    nonce: str


class ReceiptRequest(BaseModel):
    receiptId: str
    outcomes: Optional[list[Outcome]] = None
    approvals: Optional[list[ApprovalDecision]] = None
