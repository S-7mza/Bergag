"""Pydantic v2 contract for Mostachar Analysis Engine v3.0 (schema_version='3.0')."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field

VerdictV3 = Literal["GO", "GO_WITH_CONDITIONS", "STUDY", "NO_GO"]
PriorityTierV3 = Literal["P1", "P2", "P3", "P4"]
ConfidenceV3 = Literal["HIGH", "MEDIUM", "LOW", "INSUFFICIENT"]
SubmissionReadinessV3 = Literal["READY", "READY_WITH_CONDITIONS", "NOT_READY", "NOT_VERIFIED"]
TechnicalStatusV3 = Literal["COMPLIANT", "PARTIALLY_COMPLIANT", "NON_COMPLIANT", "UNKNOWN", "NOT_APPLICABLE"]
RequirementStatusV3 = Literal[
    "MANDATORY_AT_SUBMISSION",
    "CONDITIONALLY_REQUIRED_AT_SUBMISSION",
    "REQUIRED_AFTER_AWARD",
    "REQUIRED_FOR_DELIVERY",
    "REQUIRED_FOR_ACCEPTANCE",
    "REQUIRED_FOR_PAYMENT",
    "INTERNAL_ONLY",
    "RECOMMENDED_NOT_MANDATORY",
    "NOT_SPECIFIED",
    "REFERENCED_BUT_MISSING",
    "NOT_APPLICABLE",
    "UNKNOWN",
]
EvidenceStatusV3 = Literal[
    "PROVIDED_AND_VALID",
    "PROVIDED_BUT_EXPIRED",
    "PROVIDED_BUT_INCOMPLETE",
    "PROVIDED_BUT_SCOPE_MISMATCH",
    "NOT_PROVIDED",
    "NOT_VERIFIED",
    "NOT_APPLICABLE",
]
FeasibilityV3 = Literal["FEASIBLE", "INFEASIBLE", "UNKNOWN", "NEEDS_CONFIRMATION"]


class TableColumnV3(BaseModel):
    key: str
    label: str


class ReportTableV3(BaseModel):
    table_id: str
    title: str
    columns: List[TableColumnV3] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)


class DocumentItemV3(BaseModel):
    document_id: str
    document_name: str
    document_category: str
    requirement_status: RequirementStatusV3 = "UNKNOWN"
    evidence_status: EvidenceStatusV3 = "NOT_PROVIDED"
    mandatory_reason: Optional[str] = None
    applicable_scope: Optional[str] = None
    related_lot_or_line: Optional[str] = None
    source_document: Optional[str] = None
    source_page: Optional[str] = None
    legal_article: Optional[str] = None
    issuing_authority: Optional[str] = None
    responsible_party: Optional[str] = None
    who_should_request_it: Optional[str] = None
    submission_stage: Optional[str] = None
    required_format: Optional[str] = None
    validity_period: Optional[str] = None
    signature_or_stamp_requirement: Optional[str] = None
    consequence_if_missing: Optional[str] = None
    priority: Optional[str] = None
    deadline: Optional[str] = None
    next_action: Optional[str] = None
    verification_notes: Optional[str] = None


class RiskItemV3(BaseModel):
    risk_id: str
    category: str
    description: str
    likelihood: str = "UNKNOWN"
    impact: str = "UNKNOWN"
    severity: str = "UNKNOWN"
    evidence: List[str] = Field(default_factory=list)
    mitigation: Optional[str] = None
    owner: Optional[str] = None
    deadline: Optional[str] = None
    decision_impact: Optional[str] = None


class QuestionAnswerV3(BaseModel):
    question_id: str
    question: str
    short_answer: str
    detailed_answer: str
    evidence: List[str] = Field(default_factory=list)
    confidence: ConfidenceV3 = "MEDIUM"
    related_section: str = "executive_decision"


class ReportSectionV3(BaseModel):
    section_id: str
    title: str
    display_order: int
    visibility: str = "VISIBLE"
    short_answer: Optional[str] = None
    explanation: Optional[str] = None
    key_findings: List[str] = Field(default_factory=list)
    tables: List[ReportTableV3] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    recommendations: List[str] = Field(default_factory=list)
    evidence_references: List[str] = Field(default_factory=list)


class BergagReportV3(BaseModel):
    meta: Dict[str, Any]
    decision: Dict[str, Any]
    executive_summary: Dict[str, Any]
    source_inventory: List[Dict[str, Any]] = Field(default_factory=list)
    opportunity: Dict[str, Any] = Field(default_factory=dict)
    buyer_requirements: Dict[str, Any] = Field(default_factory=dict)
    procurement_compliance: Dict[str, Any] = Field(default_factory=dict)
    eligibility: Dict[str, Any] = Field(default_factory=dict)
    technical_compliance: Dict[str, Any] = Field(default_factory=dict)
    documentation: Dict[str, Any] = Field(default_factory=dict)
    sourcing: Dict[str, Any] = Field(default_factory=dict)
    delivery_execution: Dict[str, Any] = Field(default_factory=dict)
    commercial_analysis: Dict[str, Any] = Field(default_factory=dict)
    competition: Dict[str, Any] = Field(default_factory=dict)
    risk_register: List[Dict[str, Any]] = Field(default_factory=list)
    submission_checklist: List[Dict[str, Any]] = Field(default_factory=list)
    action_plan: Dict[str, Any] = Field(default_factory=dict)
    questions_and_answers: List[Dict[str, Any]] = Field(default_factory=list)
    full_report: Dict[str, Any] = Field(default_factory=dict)
    sources: List[Dict[str, Any]] = Field(default_factory=list)
    open_questions: List[str] = Field(default_factory=list)
    analysis_limitations: List[str] = Field(default_factory=list)
