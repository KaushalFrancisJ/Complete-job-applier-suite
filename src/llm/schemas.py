"""Pydantic schemas for LangGraph evaluation, hiring-manager audit, and LaTeX tailoring."""

from typing import List, Literal, Optional
from pydantic import BaseModel, Field


class RoleEvaluation(BaseModel):
    """Structured semantic fit evaluation returned by the evaluator node."""

    decision: Literal["APPLY", "SKIP"] = Field(description="Whether to pursue this role")
    match_score: int = Field(ge=0, le=100, description="0-100 role fit score")
    archetype: str = Field(default="Fullstack AI Engineer", description="Detected role archetype")
    reasoning: str = Field(description="Concise 1-2 sentence explanation")
    matched_skills: List[str] = Field(default_factory=list)
    missing_skills: List[str] = Field(default_factory=list)
    red_flags: List[str] = Field(default_factory=list)
    pitch_note: str = Field(default="", description="3-sentence tailored pitch note")


class HiringManagerAudit(BaseModel):
    """Hiring Manager & Recruiter audit for manual-apply roles."""

    verdict: Literal["STRONG_FIT", "MODERATE_FIT", "STRETCH"] = Field(
        description="Hiring manager verdict on candidate competitiveness"
    )
    audit_score: int = Field(ge=1, le=5, description="1-5 hiring manager score (career-ops scale)")
    key_selling_points: List[str] = Field(
        default_factory=list,
        description="Top 3-4 candidate strengths to highlight for this specific role",
    )
    gaps_to_address: List[str] = Field(
        default_factory=list,
        description="Specific JD requirements the candidate should frame carefully",
    )
    tailoring_instructions: str = Field(
        description="Concrete instructions for tailoring the LaTeX resume sections"
    )
    outreach_target: str = Field(
        default="Hiring Manager / Engineering Lead",
        description="Best persona to reach out to on LinkedIn",
    )
    outreach_message: str = Field(
        default="",
        description="<=300 char LinkedIn connection/outreach note",
    )


class TailoredResumeContent(BaseModel):
    """Structured content slots injected into templates/resume_base.tex."""

    skills_rows: List[tuple[str, str]] = Field(
        description="List of (Category, comma-separated skills) rows for the SKILLS table"
    )
    experience_bullets: List[str] = Field(
        description="4-6 tailored experience bullets for Payday Suite (plain text with **bold** markers)"
    )
    selected_projects: List[dict] = Field(
        description="2-3 projects from base CV with tailored bullets (keys: title, url, github, stack, bullets)"
    )


class FactCheckResult(BaseModel):
    """Result of verifying tailored LaTeX content against base cv.md."""

    passed: bool
    violations: List[str] = Field(default_factory=list)
    checked_claims: int = 0
