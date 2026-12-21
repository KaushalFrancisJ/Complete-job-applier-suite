"""Semi-automated Human-in-the-Loop (HITL) career portal form extractor and submitter."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.error_log import log_error
from src.llm.agy_chat_model import get_chat_model
from src.state.state_manager import JobRecord

logger = logging.getLogger(__name__)
ROOT_DIR = Path(__file__).resolve().parents[1]

CAPTCHA_MARKERS = (
    "recaptcha",
    "hcaptcha",
    "cf-turnstile",
    "verify you are human",
    "i am not a robot",
    "security check",
)


def _candidate_defaults(config: Dict[str, Any], record: JobRecord) -> Dict[str, str]:
    cand = config.get("candidate", {})
    full_name = str(cand.get("name", "Kaushal Francis J")).strip()
    parts = full_name.split()
    first_name = parts[0] if parts else full_name
    last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
    pdf_path = record.tailored_pdf_path or str(
        (ROOT_DIR / cand.get("base_resume_pdf", "templates/resume_base.pdf")).resolve()
    )
    return {
        "full_name": full_name,
        "first_name": first_name,
        "last_name": last_name,
        "email": str(cand.get("email", "")),
        "phone": str(cand.get("phone", "")),
        "location": str(cand.get("current_location", "Chennai, India")),
        "linkedin": str(cand.get("linkedin", "")),
        "github": str(cand.get("github", "")),
        "company": str(cand.get("current_company", "")),
        "role": str(cand.get("current_role", "")),
        "current_ctc": f"{cand.get('current_ctc_lpa', 4.75)} LPA",
        "expected_ctc": f"{cand.get('expected_ctc_lpa', 11.0)} LPA",
        "notice_period": str(cand.get("notice_period", "1 Month")),
        "experience": str((cand.get("experience_years") or {}).get("total", 1.75)),
        "university": str((cand.get("academics") or {}).get("university", "")),
        "degree": str((cand.get("academics") or {}).get("degree", "")),
        "resume_pdf": pdf_path,
        "pitch": record.pitch_note or record.outreach_message or "",
    }


def _match_field_value(label: str, field_type: str, defaults: Dict[str, str]) -> str:
    l = label.lower()
    if field_type == "file" or any(k in l for k in ("resume", "cv", "curriculum vitae")):
        return defaults["resume_pdf"]
    if "email" in l or field_type == "email":
        return defaults["email"]
    if any(k in l for k in ("phone", "mobile", "contact number")) or field_type == "tel":
        return defaults["phone"]
    if "first name" in l or "given name" in l:
        return defaults["first_name"]
    if "last name" in l or "family name" in l or "surname" in l:
        return defaults["last_name"]
    if "full name" in l or re.search(r"\bname\b", l):
        return defaults["full_name"]
    if "linkedin" in l:
        return defaults["linkedin"]
    if "github" in l or "portfolio" in l or "website" in l:
        return defaults["github"]
    if "current company" in l or "employer" in l:
        return defaults["company"]
    if "current role" in l or "current title" in l:
        return defaults["role"]
    if "notice" in l:
        return defaults["notice_period"]
    if "current ctc" in l or "current salary" in l:
        return defaults["current_ctc"]
    if "expected ctc" in l or "expected salary" in l or "compensation" in l:
        return defaults["expected_ctc"]
    if "experience" in l or "years" in l:
        return defaults["experience"]
    if "location" in l or "city" in l or "address" in l:
        return defaults["location"]
    if "university" in l or "college" in l or "school" in l:
        return defaults["university"]
    if "degree" in l or "education" in l:
        return defaults["degree"]
    if any(k in l for k in ("why", "cover", "about yourself", "summary", "note", "message")):
        return defaults["pitch"]
    return ""


def _draft_unknown_answers(
    fields: List[Dict[str, Any]],
    record: JobRecord,
    config: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Use LLM (or pitch fallback) to pre-fill unanswered open-ended questions."""
    missing = [f for f in fields if not f.get("value") and f.get("field_type") in ("text", "textarea")]
    if not missing:
        return fields
    try:
        model = get_chat_model(config)
        cand = config.get("candidate", {})
        qs = "\n".join(f"- {f['label']}" for f in missing[:10])
        prompt = (
            f"Candidate: {cand.get('name')} ({cand.get('current_role')} at {cand.get('current_company')}, "
            f"{(cand.get('experience_years') or {}).get('total', 1.75)} YOE, {cand.get('current_location')}, "
            f"Expected CTC {cand.get('expected_ctc_lpa')} LPA, Notice {cand.get('notice_period')}).\n"
            f"Target Role: {record.title} at {record.company}.\n"
            f"Draft concise, truthful 1-2 sentence answers for these form questions (one per line as 'LABEL :: ANSWER'):\n{qs}"
        )
        resp = model.invoke(prompt)
        text = getattr(resp, "content", str(resp))
        for line in text.splitlines():
            if "::" in line:
                lbl, ans = line.split("::", 1)
                lbl_l = lbl.strip(" -*").lower()
                for f in missing:
                    if not f["value"] and (lbl_l in f["label"].lower() or f["label"].lower() in lbl_l):
                        f["value"] = ans.strip()
    except Exception as exc:
        logger.debug("LLM form draft fallback: %s", exc)
    return fields


def _detect_gate(page: Any) -> Optional[str]:
    try:
        html = (page.content() or "").lower()
        for marker in CAPTCHA_MARKERS:
            if marker in html:
                return f"Anti-bot / CAPTCHA gate detected ({marker}); manual completion required."
    except Exception:
        pass
    return None


def _click_apply_trigger_if_needed(page: Any) -> None:
    """Click an initial Apply button on job description pages (Ashby, Greenhouse, SmartRecruiters, Lever)."""
    selectors = [
        "a:has-text('Apply for this job')",
        "button:has-text('Apply for this job')",
        "a:has-text('Apply Now')",
        "button:has-text('Apply Now')",
        "button:has-text('I\\'m interested')",
        "a:has-text('Apply')",
        "button:has-text('Apply')",
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=1000):
                loc.click(timeout=3000)
                page.wait_for_timeout(1500)
                return
        except Exception:
            continue


def prepare_portal_form(record: JobRecord, config: Dict[str, Any]) -> Tuple[bool, List[Dict[str, Any]], str]:
    """Extract career portal form fields and pre-fill values for dashboard HITL review."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        msg = f"Playwright unavailable: {exc}"
        log_error("portal.prepare", msg, job_id=record.id, platform=record.platform, title=record.title, company=record.company, url=record.url, exc=exc)
        return False, [], msg

    defaults = _candidate_defaults(config, record)
    headless = bool(config.get("browser", {}).get("headless", False))
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless)
            context = browser.new_context()
            page = context.new_page()
            page.goto(record.url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)

            gate = _detect_gate(page)
            if gate:
                browser.close()
                log_error("portal.prepare", gate, job_id=record.id, platform=record.platform, title=record.title, company=record.company, url=record.url)
                return False, [], gate

            _click_apply_trigger_if_needed(page)

            raw_fields = page.evaluate(
                """() => {
                  const results = [];
                  const seen = new Set();
                  const els = document.querySelectorAll('input, textarea, select');
                  els.forEach((el, idx) => {
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden') return;
                    const type = (el.getAttribute('type') || el.tagName.toLowerCase()).toLowerCase();
                    if (['hidden', 'submit', 'button', 'reset', 'image'].includes(type)) return;
                    let label = '';
                    if (el.id) {
                      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                      if (lbl) label = lbl.innerText.trim();
                    }
                    if (!label) {
                      const parentLbl = el.closest('label');
                      if (parentLbl) label = parentLbl.innerText.trim();
                    }
                    if (!label) {
                      const container = el.closest('[role="listitem"], .field, .form-group, .application-question, div');
                      if (container) {
                        const heading = container.querySelector('label, [role="heading"], .label, span');
                        if (heading) label = heading.innerText.trim();
                      }
                    }
                    if (!label) label = el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('name') || `Field ${idx + 1}`;
                    label = label.replace(/\\s+/g, ' ').slice(0, 140);
                    let selector = '';
                    if (el.id) selector = `#${CSS.escape(el.id)}`;
                    else if (el.name) selector = `${el.tagName.toLowerCase()}[name="${CSS.escape(el.name)}"]`;
                    else selector = `${el.tagName.toLowerCase()}:nth-of-type(${idx + 1})`;
                    if (seen.has(selector)) return;
                    seen.add(selector);
                    const options = el.tagName.toLowerCase() === 'select'
                      ? Array.from(el.options).map(o => o.text.trim()).filter(Boolean)
                      : [];
                    results.push({
                      selector,
                      label,
                      field_type: type,
                      value: el.value || '',
                      required: Boolean(el.required || el.getAttribute('aria-required') === 'true'),
                      options
                    });
                  });
                  return results;
                }"""
            )
            browser.close()

        if not raw_fields:
            msg = "No fillable form fields detected on portal page (may require login or external redirect)."
            log_error("portal.prepare", msg, job_id=record.id, platform=record.platform, title=record.title, company=record.company, url=record.url)
            return False, [], msg

        for f in raw_fields:
            if not f.get("value"):
                f["value"] = _match_field_value(f["label"], f["field_type"], defaults)
        fields = _draft_unknown_answers(raw_fields, record, config)
        return True, fields, f"Extracted {len(fields)} form fields for review."
    except Exception as exc:
        msg = f"Portal form extraction failed: {exc}"
        log_error("portal.prepare", msg, job_id=record.id, platform=record.platform, title=record.title, company=record.company, url=record.url, exc=exc)
        return False, [], msg


def submit_portal_form(
    record: JobRecord,
    config: Dict[str, Any],
    form_draft: List[Dict[str, Any]],
) -> Tuple[bool, str]:
    """Fill and submit a user-approved form_draft on the career portal via Playwright."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        msg = f"Playwright unavailable: {exc}"
        log_error("portal.submit", msg, job_id=record.id, platform=record.platform, title=record.title, company=record.company, url=record.url, exc=exc)
        return False, msg

    headless = bool(config.get("browser", {}).get("headless", False))
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless)
            context = browser.new_context()
            page = context.new_page()
            page.goto(record.url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)

            gate = _detect_gate(page)
            if gate:
                browser.close()
                log_error("portal.submit", gate, job_id=record.id, platform=record.platform, title=record.title, company=record.company, url=record.url)
                return False, gate

            _click_apply_trigger_if_needed(page)

            for field in form_draft:
                sel = field.get("selector", "")
                val = str(field.get("value", "") or "")
                ftype = field.get("field_type", "text")
                if not sel or not val:
                    continue
                try:
                    loc = page.locator(sel).first
                    if loc.count() == 0:
                        continue
                    if ftype == "file":
                        pdf = Path(val)
                        if pdf.exists():
                            loc.set_input_files(str(pdf))
                    elif ftype == "select":
                        loc.select_option(label=val)
                    elif ftype == "checkbox":
                        if val.lower() in ("true", "1", "yes", "checked"):
                            loc.check()
                    else:
                        loc.fill(val)
                except Exception as field_exc:
                    logger.warning("Could not fill %s (%s): %s", field.get("label"), sel, field_exc)

            gate_after = _detect_gate(page)
            if gate_after:
                browser.close()
                log_error("portal.submit", gate_after, job_id=record.id, platform=record.platform, title=record.title, company=record.company, url=record.url)
                return False, gate_after

            submitted = False
            for btn_sel in (
                "button[type='submit']",
                "input[type='submit']",
                "button:has-text('Submit Application')",
                "button:has-text('Submit')",
                "div[role='button']:has-text('Submit')",
            ):
                try:
                    btn = page.locator(btn_sel).first
                    if btn.count() > 0 and btn.is_visible(timeout=1000):
                        btn.click(timeout=5000)
                        page.wait_for_timeout(3000)
                        submitted = True
                        break
                except Exception:
                    continue

            browser.close()
            if not submitted:
                msg = "Form filled, but Submit button could not be clicked automatically."
                log_error("portal.submit", msg, job_id=record.id, platform=record.platform, title=record.title, company=record.company, url=record.url)
                return False, msg

        return True, "Submitted career portal application after dashboard approval."
    except Exception as exc:
        msg = f"Portal submit failed: {exc}"
        log_error("portal.submit", msg, job_id=record.id, platform=record.platform, title=record.title, company=record.company, url=record.url, exc=exc)
        return False, msg
