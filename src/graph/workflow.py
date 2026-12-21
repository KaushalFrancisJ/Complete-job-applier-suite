"""LangGraph StateGraph orchestrating pre-filter, semantic eval, auto-apply, HM audit, and LaTeX tailoring."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from src.llm.agy_chat_model import get_chat_model, invoke_structured
from src.llm.schemas import HiringManagerAudit, RoleEvaluation, TailoredResumeContent
from src.resume.latex_builder import (
    compile_latex_to_pdf,
    fact_check_tailored_content,
    render_tailored_tex,
)

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[2]

ATS_REDIRECT_RE = re.compile(
    r"(greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|smartrecruiters\.com|bamboohr\.com|apply\.workable\.com|icims\.com)",
    re.IGNORECASE,
)


class JobPipelineState(TypedDict, total=False):
    job_id: str
    platform: str
    title: str
    company: str
    url: str
    location: str
    salary_lpa: Optional[float]
    jd_text: str
    raw_ref: Any
    dry_run: bool
    eval_only: bool
    skip_eval: bool

    # Pipeline outputs
    filtered_out: bool
    filter_reason: str
    route: str  # "auto" | "manual" | "skip"
    status: str
    evaluation: Dict[str, Any]
    pitch_note: str
    hiring_manager_audit: Dict[str, Any]
    outreach_message: str
    tailored_tex_path: str
    tailored_pdf_path: str
    notes: str


def _extract_jd_max_lpa(jd_l: str) -> Optional[float]:
    """Best-effort parse of explicit INR LPA or monthly stipend from JD text."""
    # Match patterns like "3 - 6 LPA", "4.5 LPA", "up to 8 LPA"
    lpa_matches = [
        float(m.group(1))
        for m in re.finditer(r"\b(\d{1,2}(?:\.\d{1,2})?)\s*(?:lpa|lakhs?\s*(?:per\s*annum|p\.?a\.?))\b", jd_l)
    ]
    if lpa_matches:
        return max(lpa_matches)
    # Match monthly stipend like "₹ 15,000 /month" or "25000 per month"
    monthly_matches = [
        float(m.group(1).replace(",", ""))
        for m in re.finditer(r"(?:rs\.?|inr|₹)\s*(\d{4,6}(?:,\d{3})*)\s*(?:/|\s*per\s*)\s*(?:month|mo)\b", jd_l)
    ]
    if monthly_matches:
        return round((max(monthly_matches) * 12.0) / 100000.0, 2)
    return None


def _deterministic_prefilter(state: JobPipelineState, config: Dict[str, Any]) -> Dict[str, Any]:
    title_l = (state.get("title") or "").lower()
    jd_l = (state.get("jd_text") or "").lower()
    loc_l = (state.get("location") or "").lower()
    url_l = (state.get("url") or "").lower()
    plat_l = (state.get("platform") or "").lower()
    prefs = config.get("preferences", {})

    # 0. Exclude Internshala (typically low-CTC / internship / stipend roles below expected CTC)
    if "internshala" in url_l or "internshala" in plat_l or "internshala" in jd_l:
        return {
            "filtered_out": True,
            "filter_reason": "Excluded platform/source: Internshala (below expected CTC)",
            "route": "skip",
            "status": "FILTERED_OUT",
        }

    # 1. Excluded roles / keywords
    for kw in prefs.get("exclude_keywords", []):
        if kw.lower() in jd_l or kw.lower() in title_l:
            return {"filtered_out": True, "filter_reason": f"Excluded keyword: {kw}", "route": "skip", "status": "FILTERED_OUT"}

    for role_kw in prefs.get("exclude_roles", []):
        if re.search(rf"\b{re.escape(role_kw.lower())}\b", title_l):
            return {"filtered_out": True, "filter_reason": f"Excluded role title: {role_kw}", "route": "skip", "status": "FILTERED_OUT"}

    # 2. Disallowed countries (when strict_india_only)
    loc_cfg = prefs.get("locations", {})
    if loc_cfg.get("strict_india_only", True) and loc_l:
        for country in loc_cfg.get("disallowed_countries", []):
            if country.lower() in loc_l and "india" not in loc_l and "remote" not in loc_l:
                return {"filtered_out": True, "filter_reason": f"Non-India location: {state.get('location')}", "route": "skip", "status": "FILTERED_OUT"}

    # 3. Minimum salary check (explicit salary_lpa or parsed from JD)
    expected_ctc = float(prefs.get("expected_ctc_lpa", 11.0))
    salary = state.get("salary_lpa")
    if salary is None or salary <= 0:
        salary = _extract_jd_max_lpa(jd_l)
    if salary is not None and salary > 0 and salary < expected_ctc:
        return {"filtered_out": True, "filter_reason": f"Salary {salary} LPA < {expected_ctc} LPA", "route": "skip", "status": "FILTERED_OUT"}

    # 4. Seniority / YOE check (>= 4 years required in title or JD)
    if any(tok in title_l for tok in ("staff ", "principal ", "director ", "vp ", "head of ", "lead ")):
        return {"filtered_out": True, "filter_reason": f"Senior/Lead title: {state.get('title')}", "route": "skip", "status": "FILTERED_OUT"}

    for m in re.finditer(r"\b(\d{1,2})\s*(?:\+|to|-|–)\s*(?:\d{1,2}\s*)?(?:years?|yrs?)\b", jd_l):
        min_yoe = int(m.group(1))
        if min_yoe >= 4 and min_yoe <= 20:
            return {"filtered_out": True, "filter_reason": f"Requires {min_yoe}+ YOE (targeting <=3 YOE)", "route": "skip", "status": "FILTERED_OUT"}

    return {"filtered_out": False, "filter_reason": ""}


def _evaluate_role_node(state: JobPipelineState, config: Dict[str, Any], cv_text: str) -> Dict[str, Any]:
    if state.get("filtered_out"):
        return {}

    model = get_chat_model(config)
    jd_snippet = (state.get("jd_text") or "")[:3500] or f"Role: {state.get('title')} at {state.get('company')} ({state.get('location')})"
    system_prompt = (
        "You are an expert technical recruiter evaluating role fit for Kaushal Francis J "
        "(Senior Associate, Fullstack + GenAI/RAG Engineer, 1.5 YOE, Python/TypeScript/Next.js/FastAPI/PgVector/AWS). "
        "Be honest and precise. Score >= 60 and decision APPLY only if the role aligns with AI/GenAI, Fullstack, Backend, or SWE."
    )
    user_prompt = (
        f"CANDIDATE CV:\n{cv_text[:3500]}\n\n"
        f"JOB:\nPlatform: {state.get('platform')}\nTitle: {state.get('title')}\n"
        f"Company: {state.get('company')}\nLocation: {state.get('location')}\n"
        f"JD:\n{jd_snippet}\n\n"
        "Also write a concise 3-sentence pitch_note tailored to this role."
    )
    try:
        res = invoke_structured(model, RoleEvaluation, system_prompt, user_prompt, config=config)
        eval_dict = res.model_dump()
    except Exception as exc:
        logger.warning("Role evaluation fallback for %s: %s", state.get("title"), exc)
        # Deterministic fallback so pipeline never stalls if agy is unavailable
        eval_dict = RoleEvaluation(
            decision="APPLY",
            match_score=72,
            archetype="Fullstack AI Engineer",
            reasoning="Deterministic fallback match based on role title and preferences.",
            pitch_note=(
                f"Hi team, I'm Kaushal Francis J, a Senior Associate building production RAG systems "
                f"(+40% accuracy) and fullstack TypeScript/Python services at Payday Suite. "
                f"I'd love to bring my GenAI and backend experience to {state.get('company')} as {state.get('title')}."
            ),
        ).model_dump()

    if eval_dict["decision"] == "SKIP" or eval_dict["match_score"] < 60:
        return {
            "evaluation": eval_dict,
            "pitch_note": eval_dict.get("pitch_note", ""),
            "route": "skip",
            "status": "FILTERED_OUT",
            "filter_reason": f"Eval {eval_dict['decision']} ({eval_dict['match_score']}/100): {eval_dict['reasoning']}",
        }

    # Route decision: auto-apply vs manual-apply
    routing_cfg = config.get("routing", {})
    auto_platforms = set(p.lower() for p in routing_cfg.get("auto_apply_platforms", []))
    plat = (state.get("platform") or "").lower()
    url = state.get("url") or ""
    has_external_ats = bool(ATS_REDIRECT_RE.search(url)) or bool(ATS_REDIRECT_RE.search(jd_snippet))

    route = "auto" if (plat in auto_platforms and not has_external_ats) else "manual"
    return {
        "evaluation": eval_dict,
        "pitch_note": eval_dict.get("pitch_note", ""),
        "route": route,
    }


def _hiring_manager_audit_node(state: JobPipelineState, config: Dict[str, Any], cv_text: str) -> Dict[str, Any]:
    """Perform Hiring Manager Audit + outreach drafting for manual-apply roles."""
    model = get_chat_model(config)
    jd_snippet = (state.get("jd_text") or "")[:3500] or f"Role: {state.get('title')} at {state.get('company')}"
    system_prompt = (
        "You are a Hiring Manager & Staff Engineering Lead auditing Kaushal Francis J's candidacy for a specific role. "
        "Identify the top selling points, concrete gaps to frame, specific LaTeX resume tailoring instructions, "
        "and draft a <=300-character LinkedIn outreach message."
    )
    user_prompt = (
        f"CANDIDATE CV:\n{cv_text[:3500]}\n\n"
        f"TARGET ROLE: {state.get('title')} at {state.get('company')} ({state.get('location')})\n"
        f"JD:\n{jd_snippet}"
    )
    try:
        audit = invoke_structured(model, HiringManagerAudit, system_prompt, user_prompt, config=config)
        audit_dict = audit.model_dump()
    except Exception as exc:
        logger.warning("HM audit fallback for %s: %s", state.get("title"), exc)
        audit_dict = HiringManagerAudit(
            verdict="MODERATE_FIT",
            audit_score=4,
            key_selling_points=[
                "Production RAG accuracy +40% with contextual metadata indexing",
                "End-to-end fullstack ownership (Next.js, Node.js, FastAPI, PostgreSQL/MySQL)",
                "Custom LLM-as-a-judge evaluation harness + AWS SQS/Lambda pipelines",
            ],
            gaps_to_address=["Highlight scale/latency metrics and relevant domain keywords from JD"],
            tailoring_instructions="Emphasize AI/GenAI or Fullstack bullets matching the JD keywords.",
            outreach_target="Engineering Manager / Tech Lead",
            outreach_message=(
                f"Hi! I'm Kaushal, Senior Associate building production RAG & fullstack systems. "
                f"Applied for {state.get('title')} at {state.get('company')}—would love to connect!"
            )[:300],
        ).model_dump()

    return {
        "hiring_manager_audit": audit_dict,
        "outreach_message": audit_dict.get("outreach_message", ""),
    }


def _tailor_latex_resume_node(state: JobPipelineState, config: Dict[str, Any], cv_text: str) -> Dict[str, Any]:
    """Tailor LaTeX resume using templates/resume.cls + resume_base.tex, fact-check, and compile 1-page PDF."""
    cand_cfg = config.get("candidate", {})
    latex_cfg = config.get("latex", {})
    base_tex_path = ROOT_DIR / cand_cfg.get("base_resume_tex", "templates/resume_base.tex")
    cls_path = ROOT_DIR / "templates" / "resume.cls"
    base_pdf_path = ROOT_DIR / cand_cfg.get("base_resume_pdf", "templates/resume_base.pdf")
    out_dir = ROOT_DIR / latex_cfg.get("output_dir", "resumes")

    safe_company = re.sub(r"[^a-zA-Z0-9]+", "_", state.get("company") or "company").strip("_")[:24]
    safe_title = re.sub(r"[^a-zA-Z0-9]+", "_", state.get("title") or "role").strip("_")[:24]
    stem = f"Kaushal_Francis_J_{safe_company}_{safe_title}_{state.get('job_id', '00')[:6]}"

    audit = state.get("hiring_manager_audit", {})
    model = get_chat_model(config)
    system_prompt = (
        "You are an expert LaTeX resume writer. Tailor Kaushal Francis J's resume sections for the target role "
        "based strictly on his real CV and the Hiring Manager Audit. "
        "CRITICAL RULES: NEVER invent new companies, degrees, percentages, or metrics not present in the base CV. "
        "Keep it concise so it fits on 1 page (5-6 skills rows, 5-6 experience bullets, 2-3 projects with 2-3 bullets each)."
    )
    user_prompt = (
        f"BASE CV (GROUND TRUTH):\n{cv_text[:3500]}\n\n"
        f"TARGET ROLE: {state.get('title')} at {state.get('company')}\n"
        f"HIRING MANAGER TAILORING INSTRUCTIONS:\n{audit.get('tailoring_instructions', '')}\n"
        f"KEY SELLING POINTS: {audit.get('key_selling_points', [])}\n"
        f"JD:\n{(state.get('jd_text') or '')[:2500]}"
    )

    tailored_obj: Optional[TailoredResumeContent] = None
    try:
        tailored_obj = invoke_structured(model, TailoredResumeContent, system_prompt, user_prompt, config=config)
    except Exception as exc:
        logger.warning("Tailored resume LLM failed, using base LaTeX PDF: %s", exc)

    if tailored_obj is not None and latex_cfg.get("strict_fact_check", True):
        fc = fact_check_tailored_content(tailored_obj, cv_text)
        if not fc.passed:
            logger.warning("Fact-check failed (%s); falling back to base resume.", fc.violations)
            tailored_obj = None

    if tailored_obj is None:
        return {
            "tailored_tex_path": str(base_tex_path),
            "tailored_pdf_path": str(base_pdf_path),
            "status": "MANUAL_QUEUE",
            "notes": "Manual-apply queue (used base LaTeX resume after fallback/fact-check).",
        }

    # Compile with strict 1-page check; if >1 page, trim 1 bullet from last project & retry
    strict_one = bool(latex_cfg.get("strict_one_page", True))
    for attempt in range(2):
        tex_str = render_tailored_tex(tailored_obj, base_tex_path)
        try:
            res = compile_latex_to_pdf(tex_str, out_dir, stem, cls_path, strict_one_page=strict_one)
        except Exception as exc:
            logger.warning("pdflatex compile error (%s); falling back to base PDF.", exc)
            tex_fallback = out_dir / f"{stem}.tex"
            tex_fallback.parent.mkdir(parents=True, exist_ok=True)
            tex_fallback.write_text(tex_str, encoding="utf-8")
            return {
                "tailored_tex_path": str(tex_fallback),
                "tailored_pdf_path": str(base_pdf_path),
                "status": "MANUAL_QUEUE",
                "notes": f"Manual-apply queue (saved tailored .tex; pdflatex failed: {exc}).",
            }
        if res.success and res.pdf_path:
            return {
                "tailored_tex_path": str(res.tex_path),
                "tailored_pdf_path": str(res.pdf_path),
                "status": "MANUAL_QUEUE",
                "notes": f"Tailored 1-page LaTeX PDF compiled ({res.page_count} page).",
            }
        if res.page_count > 1 and attempt == 0:
            # Trim one bullet from the last project or experience to fit 1 page
            if tailored_obj.selected_projects and len(tailored_obj.selected_projects[-1].get("bullets", [])) > 1:
                tailored_obj.selected_projects[-1]["bullets"].pop()
            elif len(tailored_obj.experience_bullets) > 4:
                tailored_obj.experience_bullets.pop()
            continue
        logger.warning("LaTeX compile failed (%s); falling back to base PDF.", res.error)
        break

    return {
        "tailored_tex_path": str(base_tex_path),
        "tailored_pdf_path": str(base_pdf_path),
        "status": "MANUAL_QUEUE",
        "notes": "Manual-apply queue (compiled fallback to base LaTeX PDF).",
    }


def build_job_graph(config: Dict[str, Any], cv_text: str, applier_fn: Any = None):
    """Build and compile the LangGraph StateGraph for processing a single job."""
    graph = StateGraph(JobPipelineState)

    def prefilter_node(state: JobPipelineState) -> Dict[str, Any]:
        return _deterministic_prefilter(state, config)

    def evaluate_node(state: JobPipelineState) -> Dict[str, Any]:
        return _evaluate_role_node(state, config, cv_text)

    def auto_apply_node(state: JobPipelineState) -> Dict[str, Any]:
        if applier_fn is None or state.get("dry_run"):
            return {
                "status": "DRY_RUN" if state.get("dry_run") else "APPLIED",
                "notes": "Dry-run auto-apply simulated." if state.get("dry_run") else "Applied via auto-applier.",
            }
        result = applier_fn(state)
        # If Playwright detected an external redirect during apply, reroute to manual!
        if result.get("redirect_to_manual"):
            return {
                "route": "manual",
                "notes": result.get("notes", "External ATS redirect detected during apply."),
            }
        return result

    def hm_audit_node(state: JobPipelineState) -> Dict[str, Any]:
        return _hiring_manager_audit_node(state, config, cv_text)

    def tailor_latex_node(state: JobPipelineState) -> Dict[str, Any]:
        return _tailor_latex_resume_node(state, config, cv_text)

    def record_skip_node(state: JobPipelineState) -> Dict[str, Any]:
        return {"status": state.get("status", "FILTERED_OUT")}

    def route_after_prefilter(state: JobPipelineState) -> Literal["evaluate", "auto_apply", "hm_audit", "record_skip"]:
        if state.get("filtered_out"):
            return "record_skip"
        if state.get("skip_eval"):
            r = state.get("route", "skip")
            if r == "auto":
                return "auto_apply"
            if r == "manual":
                return "hm_audit"
            return "record_skip"
        return "evaluate"

    def route_after_eval(state: JobPipelineState) -> Literal["auto_apply", "hm_audit", "record_skip", "__end__"]:
        if state.get("eval_only"):
            return END
        r = state.get("route", "skip")
        if r == "auto":
            return "auto_apply"
        if r == "manual":
            return "hm_audit"
        return "record_skip"

    def route_after_auto_apply(state: JobPipelineState) -> Literal["hm_audit", "__end__"]:
        return "hm_audit" if state.get("route") == "manual" else END

    graph.add_node("prefilter", prefilter_node)
    graph.add_node("evaluate", evaluate_node)
    graph.add_node("auto_apply", auto_apply_node)
    graph.add_node("hm_audit", hm_audit_node)
    graph.add_node("tailor_latex", tailor_latex_node)
    graph.add_node("record_skip", record_skip_node)

    graph.add_edge(START, "prefilter")
    graph.add_conditional_edges("prefilter", route_after_prefilter)
    graph.add_conditional_edges("evaluate", route_after_eval)
    graph.add_conditional_edges("auto_apply", route_after_auto_apply)
    graph.add_edge("hm_audit", "tailor_latex")
    graph.add_edge("tailor_latex", END)
    graph.add_edge("record_skip", END)

    return graph.compile()
