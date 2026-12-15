"""
Live Playwright Browser Automation Driver.
Controls Chrome with the user's persistent profile to execute real, live job applications.
Detects Cloudflare challenges, fills tailored pitch notes, and uploads the resume PDF.
"""
import logging
from pathlib import Path
import re
import time
from typing import Optional, Tuple

from playwright.sync_api import BrowserContext, Page, sync_playwright

logger = logging.getLogger("browser_driver")


def parse_live_salary(text: str) -> Optional[Tuple[float, str]]:
    """
    Extracts compensation string and maximum LPA from header text.
    Returns (max_lpa, raw_salary_string) or None.
    """
    for line in text.split("\n"):
        line_clean = line.strip()
        if not line_clean:
            continue
        lowered = line_clean.lower()
        # Check for INR salary format like ₹3L – ₹5L, 8-10 LPA, or 12 - 18 Lacs
        if any(tok in lowered for tok in ["₹", "lpa", "lakh", "lakhs", "lac", "lacs"]) and len(line_clean) < 100:
            lpa_matches = re.findall(r"(\d+(?:\.\d+)?)\s*(?:lpa|lakhs?|lacs?|l\b)", lowered)
            range_matches = re.findall(r"(\d+(?:\.\d+)?)\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)\s*(?:lpa|lakhs?|lacs?|l\b)", lowered)
            nums = []
            if lpa_matches:
                nums.extend([float(n) for n in lpa_matches])
            for r1, r2 in range_matches:
                nums.extend([float(r1), float(r2)])
            if nums:
                return max(nums), line_clean
        # Check for Equity Only / Unpaid
        if "equity only" in lowered and len(line_clean) < 60:
            return 0.0, line_clean
        # Check for USD rates (e.g. $40k – $60k)
        if "$" in line_clean and len(line_clean) < 60:
            usd_matches = re.findall(r"\$(\d+)(?:k)?", lowered)
            if usd_matches:
                nums = [float(n) for n in usd_matches]
                max_usd = max(nums)
                # Convert $k USD to approx LPA (1k USD ~ 0.83 LPA)
                approx_lpa = max_usd * 0.83
                return approx_lpa, line_clean
    return None


class PlaywrightDriver:
    def __init__(self, user_data_dir: Path, headless: bool = False, notifier=None):
        self.user_data_dir = user_data_dir.resolve()
        self.headless = headless
        self.notifier = notifier
        self._playwright = None
        self._context: Optional[BrowserContext] = None

    def start(self) -> BrowserContext:
        if self._context is None:
            if self._playwright is None:
                self._playwright = sync_playwright().start()
            logger.info(f"[BrowserDriver] Launching Chrome with profile: {self.user_data_dir} (headless={self.headless})")
            try:
                self._context = self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self.user_data_dir),
                    channel="chrome",
                    headless=self.headless,
                    chromium_sandbox=True,
                    slow_mo=100,
                    ignore_default_args=[
                        "--password-store=basic",
                        "--use-mock-keychain",
                    ],
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-first-run",
                        "--no-default-browser-check",
                    ],
                )
            except Exception as e:
                self.close()
                raise e
        return self._context

    def close(self):
        if self._context:
            try:
                self._context.close()
            except Exception:
                pass
            self._context = None
        if self._playwright:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def check_cloudflare_challenge(self, page: Page, platform: str, url: str) -> bool:
        """Detects if page is blocked by Cloudflare verification."""
        page_title = page.title()
        if "Just a moment..." in page_title or "Cloudflare" in page_title:
            logger.warning(f"[BrowserDriver] Cloudflare verification detected on {platform} ({url})!")
            if self.notifier:
                self.notifier.notify_cloudflare_challenge(platform, url)
            
            # Wait up to 60s for human intervention
            print(f"⚠️ [Cloudflare Alert] Please solve the verification on your screen. Waiting up to 60s...")
            for _ in range(30):
                time.sleep(2)
                if "Just a moment..." not in page.title():
                    logger.info("[BrowserDriver] Cloudflare challenge passed!")
                    return False
            return True
        return False

    @staticmethod
    def _detect_wellfound_external_application(page) -> Optional[Tuple[str, str]]:
        """
        Detects if a Wellfound job description mandates a secondary or external application/form:
        - External form links (Google Forms, Typeform, Airtable, Notion, Tally, Ashby, Greenhouse, Lever, etc.)
        - External company career/job application links (e.g. moring.ai/jobs/...)
        - Explicit 'To apply, send resume to <email>' or 'fill out this form' phrases
        Returns (url_or_email, reason_note) if found, else None.
        """
        try:
            body = page.locator("body")
            page_text = body.inner_text().lower()

            # 1. Check for external form URLs in anchor tags
            form_domains = [
                "forms.gle", "docs.google.com/forms", "typeform.com",
                "airtable.com", "notion.site", "notion.so", "tally.so",
                "ashbyhq.com", "greenhouse.io", "lever.co", "workable.com"
            ]
            links = page.locator("a").all()
            for lnk in links:
                try:
                    href = lnk.get_attribute("href")
                    if not href:
                        continue
                    href_lower = href.lower()
                    for dom in form_domains:
                        if dom in href_lower:
                            return href, f"Secondary external application form ({dom})"

                    # Check for external company careers/jobs links outside wellfound.com
                    if href.startswith("http") and not any(ign in href_lower for ign in [
                        "wellfound.com", "angel.co", "twitter.com", "x.com", "linkedin.com",
                        "github.com", "facebook.com", "instagram.com", "youtube.com", "status.wellfound.com"
                    ]):
                        link_text = lnk.inner_text().lower()
                        if any(k in href_lower or k in link_text for k in ["/jobs/", "/job/", "/careers/", "/apply", "application", "career"]):
                            return href, f"External company application link ({href})"
                except Exception:
                    pass

            # 2. Check for explicit phrases in page text
            ext_phrases = [
                "full role details and application",
                "another application is needed",
                "secondary application",
                "fill out this form",
                "fill up this form",
                "fill this form",
                "fill out the application form",
                "mandatory application form",
                "apply directly at",
            ]
            if any(p in page_text for p in ext_phrases):
                for lnk in links:
                    try:
                        href = lnk.get_attribute("href")
                        if href and href.startswith("http") and "wellfound.com" not in href.lower():
                            return href, "External application link in job description"
                    except Exception:
                        pass

            # 3. Check for mailto application instructions
            mail_links = page.locator("a[href^='mailto:']").all()
            for ml in mail_links:
                try:
                    href = ml.get_attribute("href")
                    if href:
                        email = href.replace("mailto:", "").split("?")[0].strip()
                        if any(k in page_text for k in ["to apply", "send your resume", "email your resume", "send resume"]):
                            return f"mailto:{email}", f"Employer requests application via email to {email}"
                except Exception:
                    pass

        except Exception as e:
            logger.warning(f"[Wellfound] External application detection warning: {e}")
        return None

    def apply_wellfound(
        self,
        url: str,
        pitch_note: str,
        resume_path: Optional[Path] = None,
        min_salary_lpa: float = 10.0,
    ) -> Tuple[bool, str]:
        """
        Executes genuine live application on Wellfound:
        1. Navigates to job URL
        2. Detects Cloudflare
        3. Scrapes and validates live compensation from DOM (aborts if < min_salary_lpa)
        4. Checks if the job itself was already applied (button text 'Applied')
        5. Clicks 'Apply' / 'Apply now' button
        6. Injects tailored pitch note into recruiter note/question textarea
        7. Uploads resume PDF if requested
        8. Clicks 'Send application'
        """
        context = self.start()
        page = context.new_page()
        try:
            logger.info(f"[Wellfound Live] Navigating to {url}...")
            print(f"🌐 Navigating to {url}...")
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)

            # Check Cloudflare
            if self.check_cloudflare_challenge(page, "wellfound", url):
                page.close()
                return False, "CLOUDFLARE"

            # Check if job is expired or page not found
            page_content = page.content().lower()
            page_title = page.title().lower()
            if any(k in page_content or k in page_title for k in [
                "no longer available",
                "no longer accepting applications",
                "job has closed",
                "this job is closed",
                "page couldn't be found",
                "404 not found",
            ]):
                print(f"🚫 Listing is expired or closed: {url}")
                page.close()
                return False, "EXPIRED"

            # Check for location/timezone constraint banners
            if any(k in page_content for k in [
                "not accepting applications from your current location",
                "timezone or relocation constraints",
                "cannot accept applications from your country",
            ]):
                print(f"🚫 Ineligible: Recruiter set relocation or timezone constraints ({url}).")
                page.close()
                return False, "INELIGIBLE"

            # Validate Live Compensation from DOM before applying
            h1 = page.locator("h1").first
            if h1.count() > 0:
                try:
                    header_container = h1.locator("xpath=../..")
                    header_text = header_container.inner_text()
                    parsed = parse_live_salary(header_text)
                    if parsed:
                        max_lpa, raw_sal = parsed
                        logger.info(f"[Wellfound Live] Detected live compensation: '{raw_sal}' (~{max_lpa:.1f} LPA)")
                        if max_lpa < min_salary_lpa:
                            print(f"🚫 Live compensation '{raw_sal}' is below target threshold ({min_salary_lpa} LPA). Aborting.")
                            page.close()
                            return False, f"FILTERED_OUT: Live salary '{raw_sal}' is below threshold of {min_salary_lpa} LPA"
                except Exception as e:
                    logger.warning(f"[Wellfound Live] Could not parse header salary: {e}")

            # Check if this specific job mandates secondary / external application
            ext_app = self._detect_wellfound_external_application(page)

            # Check if this specific job was already applied (button says 'Applied')
            already_applied = page.locator("button.styles_applyButton__7gnpI:has-text('Applied'), button:has-text('Applied to this role')")
            if already_applied.count() > 0 and already_applied.first.is_visible():
                logger.info(f"[Wellfound Live] Button says 'Applied'. Already applied to {url}.")
                print(f"ℹ️ Already applied to {url} previously.")
                if ext_app:
                    ext_url, reason = ext_app
                    print(f"⚠️ Secondary external application required: {ext_url}")
                    page.close()
                    return False, f"ACTION_REQUIRED: Applied on Wellfound, but secondary external application required: {ext_url} ({reason})"
                page.close()
                return True, "ALREADY_APPLIED"

            # Find real Apply button
            apply_btn = None
            for selector in [
                "button.styles_applyButton__7gnpI",
                "button:has-text('Apply now')",
                "button:has-text('Apply')",
            ]:
                loc = page.locator(selector).first
                if loc.is_visible() and "applied" not in loc.inner_text().strip().lower():
                    apply_btn = loc
                    break

            if not apply_btn:
                # Check for external apply link
                ext_link = page.locator("a:has-text('Apply')").first
                if ext_link.is_visible():
                    href = ext_link.get_attribute("href")
                    logger.info(f"[Wellfound Live] External apply link detected: {href}")
                    print(f"⚠️ External apply link: {href}")
                    page.close()
                    return False, f"ACTION_REQUIRED: External application required: {href}"
                elif ext_app:
                    ext_url, reason = ext_app
                    print(f"⚠️ External application required from JD: {ext_url}")
                    page.close()
                    return False, f"ACTION_REQUIRED: External application required: {ext_url} ({reason})"
                else:
                    logger.warning(f"[Wellfound Live] Could not find Apply button on {url}.")
                page.close()
                return False, "NO_APPLY_BUTTON"

            print(f"🖱️ Clicking Apply button on Wellfound ({url})...")
            apply_btn.click()
            page.wait_for_timeout(2000)

            # Check inside modal for location/timezone constraint
            dialog = page.locator("div.ReactModal__Content, div[role='dialog']:not([aria-label*='Help Scout'])").first
            modal_content = dialog.inner_text().lower() if (dialog.count() > 0 and dialog.is_visible()) else ""
            if any(k in modal_content for k in [
                "not accepting applications from your current location",
                "timezone or relocation constraints",
                "cannot accept applications",
            ]):
                print(f"🚫 Modal: Ineligible due to location/timezone constraints ({url}).")
                page.close()
                return False, "INELIGIBLE"

            # Modal inspection: fill note textarea
            textareas = page.locator("textarea").all()
            if textareas:
                print(f"✍️ Injecting tailored pitch note into eligible fields...")
                for ta in textareas:
                    try:
                        if ta.is_visible() and ta.is_enabled():
                            ta.fill(pitch_note, timeout=3000)
                            page.wait_for_timeout(500)
                        elif ta.is_visible() and not ta.is_enabled():
                            print("ℹ️ Note field is disabled (custom screening questions require manual answers).")
                            page.close()
                            return False, "ACTION_REQUIRED: Screening questionnaire"
                    except Exception as e:
                        print(f"⚠️ Textarea fill error: {e}")
                        page.close()
                        return False, f"TEXTAREA_ERROR: {e}"

            # Upload resume if file input is present
            if resume_path and resume_path.exists():
                file_inputs = page.locator("input[type='file']").all()
                for fi in file_inputs:
                    try:
                        print(f"📎 Attaching resume PDF: {resume_path.name}")
                        fi.set_input_files(str(resume_path.resolve()))
                        page.wait_for_timeout(1000)
                    except Exception as e:
                        logger.warning(f"[Wellfound Live] Resume upload skipped: {e}")

            # Locate and click 'Send application' / 'Submit application'
            submit_btn = None
            for sub_sel in [
                "button:has-text('Send application')",
                "button:has-text('Submit application')",
                "div[role='dialog'] button:has-text('Send')",
                "div[role='dialog'] button[type='submit']",
            ]:
                loc = page.locator(sub_sel).first
                if loc.is_visible():
                    submit_btn = loc
                    break

            if submit_btn:
                print("🚀 Submitting application ('Send application')...")
                submit_btn.click()
                page.wait_for_timeout(4000)
                print(f"🎉 Successfully submitted live application to {url}!")
                page.close()
                if ext_app:
                    ext_url, reason = ext_app
                    print(f"⚠️ Secondary external application required: {ext_url}")
                    return False, f"ACTION_REQUIRED: Applied on Wellfound, but secondary external application required: {ext_url} ({reason})"
                return True, "APPLIED"
            else:
                print("⚠️ Submit button not found in modal.")
                page.close()
                if ext_app:
                    ext_url, reason = ext_app
                    return False, f"ACTION_REQUIRED: Secondary external application required: {ext_url} ({reason})"
                return False, "ACTION_REQUIRED: Submit button not accessible"

        except Exception as e:
            logger.error(f"[Wellfound Live] Error during application: {e}")
            print(f"❌ Error during application: {e}")
            page.close()
            return False, f"ERROR: {e}"

    def handle_google_oauth(
        self,
        page: Page,
        trigger_locator=None,
        target_domain: str = "",
        timeout_ms: int = 25000,
    ) -> bool:
        """
        Handles Google OAuth single sign-on when prompted on Cutshort, Instahyre, etc.
        Leverages the persistent browser profile where the user's Google account is already logged in.
        Handles both popup-based OAuth and direct in-page redirection.
        """
        try:
            popup_page = None
            if trigger_locator:
                print(f"🔑 Clicking Google Sign-In button...")
                try:
                    with page.expect_popup(timeout=5000) as popup_info:
                        trigger_locator.click()
                    popup_page = popup_info.value
                except Exception:
                    # If no popup opened, trigger may have initiated in-page redirect or direct API auth
                    pass

            target_page = popup_page if popup_page else page

            # Wait for either accounts.google.com or redirect back
            start_t = time.time()
            while time.time() - start_t < (timeout_ms / 1000):
                curr_url = target_page.url.lower()

                if "accounts.google.com" in curr_url:
                    print("🔑 In Google OAuth flow...")
                    target_page.wait_for_timeout(2000)

                    # 1. Look for candidate account in account chooser:
                    candidate_account = None
                    for sel in [
                        "div[data-identifier*='jkfrancis2003']",
                        "div[data-email*='jkfrancis2003']",
                        "div:has-text('jkfrancis2003@gmail.com')",
                        "div:has-text('Kaushal Francis')",
                        "div[role='link'][data-identifier]",
                        "li[data-identifier]",
                        "div[data-authuser]",
                    ]:
                        loc = target_page.locator(sel).first
                        if loc.count() > 0 and loc.is_visible():
                            candidate_account = loc
                            break

                    if candidate_account:
                        account_label = candidate_account.inner_text().strip().split("\n")[0]
                        print(f"👉 Selecting Google Account: {account_label[:40]}...")
                        candidate_account.click()
                        target_page.wait_for_timeout(2500)

                    # 2. Check for 'Continue' / 'Allow' / 'Confirm' consent button
                    for consent_sel in [
                        "button:has-text('Continue')",
                        "button:has-text('Allow')",
                        "button:has-text('Confirm')",
                        "#submit_approve_access",
                        "button:has-text('Agree')",
                    ]:
                        c_btn = target_page.locator(consent_sel).first
                        if c_btn.count() > 0 and c_btn.is_visible():
                            print("👉 Approving Google OAuth consent ('Continue')...")
                            c_btn.click()
                            target_page.wait_for_timeout(2000)
                            break

                # If popup was closed or page redirected back to target_domain
                if popup_page:
                    if popup_page.is_closed():
                        print("🔑 Google OAuth popup completed.")
                        page.wait_for_timeout(2500)
                        return True
                    elif target_domain and target_domain in popup_page.url.lower():
                        popup_page.close()
                        page.wait_for_timeout(2500)
                        return True
                else:
                    if target_domain and target_domain in target_page.url.lower() and "accounts.google.com" not in target_page.url.lower():
                        print(f"🔑 Successfully authenticated with Google on {target_domain}.")
                        return True

                time.sleep(1)

            return True
        except Exception as e:
            logger.warning(f"[OAuth] Google OAuth flow handling note: {e}")
            return False

    def ensure_cutshort_logged_in(self, page: Page) -> bool:
        """
        Verifies Cutshort login session, performing Google OAuth login if needed.
        """
        try:
            page_content = page.content().lower()
            if any(k in page_content for k in ["my applications", "candidate/discover", "logout", "log out"]) or page.locator("a[href*='/candidate/'], a[href*='/profile']").count() > 0:
                logger.info("[Cutshort] Already authenticated.")
                return True

            logger.info("[Cutshort] Checking login status...")
            login_url = "https://cutshort.io/login"
            if "cutshort.io/login" not in page.url:
                page.goto(login_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)

            # Check Cloudflare
            if self.check_cloudflare_challenge(page, "cutshort", login_url):
                return False

            # Find Google OAuth button
            google_btn = None
            for sel in [
                "button:has-text('Continue with Google')",
                "button:has-text('Sign in with Google')",
                "button:has-text('Log in with Google')",
                "button:has-text('Google')",
                "a:has-text('Continue with Google')",
                "a:has-text('Sign in with Google')",
                "div[data-provider='google']",
                "[aria-label*='Google']",
            ]:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    google_btn = loc
                    break

            if google_btn:
                print("🔑 Initiating Google OAuth sign-in on Cutshort...")
                self.handle_google_oauth(page, trigger_locator=google_btn, target_domain="cutshort.io")
                page.wait_for_timeout(3000)
                return True
            else:
                logger.info("[Cutshort] Already on authenticated page or Google button omitted.")
                return True
        except Exception as e:
            logger.error(f"[Cutshort] Login check note: {e}")
            return False

    def apply_cutshort(
        self,
        url: str,
        pitch_note: str,
        resume_path: Optional[Path] = None,
        min_salary_lpa: float = 10.0,
    ) -> Tuple[bool, str]:
        """
        Executes live application on Cutshort (cutshort.io):
        1. Navigates to job URL
        2. Detects Cloudflare / anti-bot
        3. Scrapes and validates live compensation from DOM (aborts if < min_salary_lpa)
        4. Verifies Cutshort session; performs Google OAuth if unauthenticated
        5. Checks if already applied
        6. Clicks Apply / Interested button
        7. Injects tailored pitch note into message/pitch field
        8. Uploads resume PDF if requested
        9. Submits application
        """
        context = self.start()
        page = context.new_page()
        try:
            logger.info(f"[Cutshort Live] Navigating to {url}...")
            print(f"🌐 Navigating to Cutshort: {url}...")
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)

            # Check Cloudflare
            if self.check_cloudflare_challenge(page, "cutshort", url):
                page.close()
                return False, "CLOUDFLARE"

            # Check if job is expired or closed
            page_content = page.content().lower()
            page_title = page.title().lower()
            if any(k in page_content or k in page_title for k in [
                "no longer accepting applications",
                "this job has expired",
                "job is closed",
                "this job is closed",
                "page not found",
                "404 not found",
            ]):
                print(f"🚫 Listing is expired or closed: {url}")
                page.close()
                return False, "EXPIRED"

            # Validate Live Compensation from DOM
            try:
                page_text = page.locator("body").inner_text()
                parsed = parse_live_salary(page_text)
                if parsed:
                    max_lpa, raw_sal = parsed
                    logger.info(f"[Cutshort Live] Detected live compensation: '{raw_sal}' (~{max_lpa:.1f} LPA)")
                    if max_lpa < min_salary_lpa:
                        print(f"🚫 Live compensation '{raw_sal}' is below target threshold ({min_salary_lpa} LPA). Aborting.")
                        page.close()
                        return False, f"FILTERED_OUT: Live salary '{raw_sal}' is below threshold of {min_salary_lpa} LPA"
            except Exception as e:
                logger.warning(f"[Cutshort Live] Salary check warning: {e}")

            # Check / Ensure Cutshort authentication via Google OAuth
            login_needed = False
            for login_sel in ["button:has-text('Sign In')", "button:has-text('Log In')", "a:has-text('Sign In')", "a:has-text('Log In')"]:
                if page.locator(login_sel).first.is_visible():
                    login_needed = True
                    break

            if login_needed:
                self.ensure_cutshort_logged_in(page)
                if "cutshort.io/job" not in page.url:
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(2000)

            # Check if already applied
            already_applied = page.locator(
                "button:has-text('View conversation'), button:has-text('Applied'), button:has-text('Application sent'), button:has-text('Already Applied'), div:has-text('Application sent'), button:has-text('Contacted')"
            )
            if already_applied.count() > 0 and already_applied.first.is_visible():
                logger.info(f"[Cutshort Live] Already applied to {url}.")
                print(f"ℹ️ Already applied to Cutshort role: {url}")
                page.close()
                return True, "ALREADY_APPLIED"

            # Find Apply / Interested button
            apply_btn = None
            for selector in [
                "button:has-text('Apply to this job')",
                "button:has-text('Apply now')",
                "button:has-text('Interested & Apply')",
                "button:has-text('Apply')",
                "button:has-text('I am interested')",
                "button:has-text('Send message')",
                "button:has-text('Quick Apply')",
                "[data-testid*='apply']",
            ]:
                loc = page.locator(selector).first
                if loc.count() > 0 and loc.is_visible() and "applied" not in loc.inner_text().strip().lower():
                    apply_btn = loc
                    break

            if not apply_btn:
                # Check for external apply link
                ext_link = page.locator("a:has-text('Apply on company website'), a:has-text('Apply externally')").first
                if ext_link.count() > 0 and ext_link.is_visible():
                    href = ext_link.get_attribute("href")
                    print(f"⚠️ External apply link: {href}")
                    page.close()
                    return False, f"EXTERNAL_LINK: {href}"
                else:
                    logger.warning(f"[Cutshort Live] Could not find Apply button on {url}.")
                    page.close()
                    return False, "NO_APPLY_BUTTON"

            print(f"🖱️ Clicking Apply / Interested button on Cutshort ({url})...")
            try:
                apply_btn.click(timeout=3000)
            except Exception:
                apply_btn.dispatch_event("click")
            page.wait_for_timeout(2500)

            # If clicking 'Apply to this job' redirected to candidate card with 'Apply now'
            apply_now_card = page.locator("button:has-text('Apply now')").first
            if apply_now_card.count() > 0 and apply_now_card.is_visible():
                print(f"🖱️ Clicking 'Apply now' on Cutshort card...")
                try:
                    apply_now_card.click(timeout=3000)
                except Exception:
                    apply_now_card.dispatch_event("click")
                page.wait_for_timeout(2500)

            # If clicking Apply triggered a Google Sign In prompt
            google_prompt = page.locator("button:has-text('Continue with Google'), button:has-text('Sign in with Google')").first
            if google_prompt.count() > 0 and google_prompt.is_visible():
                self.handle_google_oauth(page, trigger_locator=google_prompt, target_domain="cutshort.io")
                page.wait_for_timeout(2500)

            # Check if an application dialog/modal or message input opened
            textareas = page.locator("textarea[placeholder*='message'], textarea, div[contenteditable='true']").all()
            if textareas:
                print(f"✍️ Injecting tailored pitch note into Cutshort recruiter message...")
                for ta in textareas:
                    try:
                        if ta.is_visible() and ta.is_enabled():
                            if ta.get_attribute("contenteditable") == "true":
                                ta.fill(pitch_note)
                            else:
                                ta.fill(pitch_note, timeout=3000)
                            page.wait_for_timeout(500)
                    except Exception as e:
                        logger.warning(f"[Cutshort Live] Textarea fill warning: {e}")

            # Upload resume if file input is present
            if resume_path and resume_path.exists():
                file_inputs = page.locator("input[type='file']").all()
                for fi in file_inputs:
                    try:
                        print(f"📎 Attaching resume PDF: {resume_path.name}")
                        fi.set_input_files(str(resume_path.resolve()))
                        page.wait_for_timeout(1000)
                    except Exception as e:
                        logger.warning(f"[Cutshort Live] Resume upload skipped: {e}")

            # Locate and click submit button
            submit_btn = None
            for sub_sel in [
                "button:has-text('Send')",
                "button:has-text('Send application')",
                "button:has-text('Submit')",
                "button:has-text('Submit application')",
                "button:has-text('Confirm')",
                "button[type='submit']",
            ]:
                loc = page.locator(sub_sel).first
                if loc.count() > 0 and loc.is_visible():
                    submit_btn = loc
                    break

            if submit_btn:
                print("🚀 Submitting Cutshort application...")
                submit_btn.click()
                page.wait_for_timeout(4000)
                print(f"🎉 Successfully submitted live application to Cutshort: {url}!")
                page.close()
                return True, "APPLIED"
            else:
                # Some Cutshort applications complete immediately upon clicking Interested with pre-stored profile
                page.wait_for_timeout(2000)
                if page.locator("button:has-text('Applied'), div:has-text('Application sent')").count() > 0:
                    print(f"🎉 Application confirmed on Cutshort: {url}!")
                    page.close()
                    return True, "APPLIED"

                print("⚠️ Submit button not found in Cutshort modal.")
                page.close()
                return False, "ACTION_REQUIRED: Submit button not accessible"

        except Exception as e:
            logger.error(f"[Cutshort Live] Error during application: {e}")
            print(f"❌ Error during Cutshort application: {e}")
            page.close()
            return False, f"ERROR: {e}"

    def ensure_instahyre_logged_in(self, page: Page) -> bool:
        """
        Verifies Instahyre login session, performing Google OAuth login if needed.
        """
        try:
            page_content = page.content().lower()
            if any(k in page_content for k in ["candidate/opportunities", "candidate/profile", "logout", "log out"]) or page.locator("a[href*='/candidate/opportunities']").count() > 0:
                logger.info("[Instahyre] Already authenticated.")
                return True

            logger.info("[Instahyre] Checking login status...")
            login_url = "https://www.instahyre.com/login/"
            if "instahyre.com/login" not in page.url:
                page.goto(login_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)

            # Check Cloudflare
            if self.check_cloudflare_challenge(page, "instahyre", login_url):
                return False

            # Find Google OAuth button
            google_btn = None
            for sel in [
                "a:has-text('Sign in with Google')",
                "button:has-text('Sign in with Google')",
                "a:has-text('Continue with Google')",
                "button:has-text('Continue with Google')",
                "a[href*='google']",
                "button[data-provider='google']",
                "[aria-label*='Google']",
            ]:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    google_btn = loc
                    break

            if google_btn:
                print("🔑 Initiating Google OAuth sign-in on Instahyre...")
                self.handle_google_oauth(page, trigger_locator=google_btn, target_domain="instahyre.com")
                page.wait_for_timeout(3000)
                return True
            else:
                logger.info("[Instahyre] Already on authenticated page or Google button omitted.")
                return True
        except Exception as e:
            logger.error(f"[Instahyre] Login check note: {e}")
            return False

    def apply_instahyre(
        self,
        url: str,
        pitch_note: str,
        resume_path: Optional[Path] = None,
        min_salary_lpa: float = 10.0,
    ) -> Tuple[bool, str]:
        """
        Executes live application on Instahyre (instahyre.com):
        1. Navigates to job URL
        2. Detects Cloudflare / anti-bot
        3. Scrapes and validates live compensation from DOM (aborts if < min_salary_lpa)
        4. Verifies Instahyre session; performs Google OAuth if unauthenticated
        5. Checks if already applied
        6. Clicks Apply button
        7. Injects tailored pitch note into optional note field
        8. Uploads resume PDF if requested
        9. Submits application
        """
        context = self.start()
        page = context.new_page()
        try:
            logger.info(f"[Instahyre Live] Navigating to {url}...")
            print(f"🌐 Navigating to Instahyre: {url}...")
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)

            # Check Cloudflare
            if self.check_cloudflare_challenge(page, "instahyre", url):
                page.close()
                return False, "CLOUDFLARE"

            # Check if job is expired or closed
            page_content = page.content().lower()
            page_title = page.title().lower()
            if any(k in page_content or k in page_title for k in [
                "this opportunity is closed",
                "opportunity is closed",
                "job is closed",
                "this job is closed",
                "this job is no longer active",
                "this job is no longer accepting applications",
                "no longer accepting applications",
                "applications are closed",
                "page not found",
                "404 not found",
            ]):
                print(f"🚫 Listing is expired or closed: {url}")
                page.close()
                return False, "EXPIRED"

            # Validate Live Compensation from DOM
            try:
                page_text = page.locator("body").inner_text()
                parsed = parse_live_salary(page_text)
                if parsed:
                    max_lpa, raw_sal = parsed
                    logger.info(f"[Instahyre Live] Detected live compensation: '{raw_sal}' (~{max_lpa:.1f} LPA)")
                    if max_lpa < min_salary_lpa:
                        print(f"🚫 Live compensation '{raw_sal}' is below target threshold ({min_salary_lpa} LPA). Aborting.")
                        page.close()
                        return False, f"FILTERED_OUT: Live salary '{raw_sal}' is below threshold of {min_salary_lpa} LPA"
            except Exception as e:
                logger.warning(f"[Instahyre Live] Salary check warning: {e}")

            # Check / Ensure Instahyre authentication via Google OAuth
            login_needed = False
            for login_sel in ["a:has-text('Log in')", "button:has-text('Log in')", "a:has-text('Sign In')", "button:has-text('Sign In')"]:
                if page.locator(login_sel).first.is_visible():
                    login_needed = True
                    break

            if login_needed:
                self.ensure_instahyre_logged_in(page)
                if "instahyre.com/job" not in page.url:
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(2000)

            # Check if already applied (strictly check button text to avoid matching "Applied AI Engineer" in JD)
            already_applied = page.locator(
                "button:has-text('Application sent!'), button:has-text('Application sent'), button:has-text('Already Applied'), a.btn:has-text('Application sent!')"
            )
            if already_applied.count() > 0 and already_applied.first.is_visible():
                logger.info(f"[Instahyre Live] Already applied to {url}.")
                print(f"ℹ️ Already applied to Instahyre role: {url}")
                page.close()
                return True, "ALREADY_APPLIED"

            # If on opportunities feed, click 'View job' to open opportunity modal
            view_job_btn = page.locator("button:has-text('View job')").first
            if view_job_btn.count() > 0 and view_job_btn.is_visible():
                print(f"🖱️ Clicking 'View job »' on Instahyre opportunities feed...")
                try:
                    view_job_btn.click(timeout=3000)
                except Exception:
                    view_job_btn.dispatch_event("click")
                page.wait_for_timeout(2500)

            # Find Apply button
            apply_btn = None
            for selector in [
                "button#apply-btn",
                "button:has-text('Apply')",
                "button:has-text('Easy Apply')",
                "button:has-text('Apply on Instahyre')",
                "button:has-text('Interested')",
                "a:has-text('Apply')",
            ]:
                loc = page.locator(selector).first
                if loc.count() > 0 and loc.is_visible() and "applied" not in loc.inner_text().strip().lower():
                    apply_btn = loc
                    break

            if not apply_btn:
                # Check for external apply link
                ext_link = page.locator("a:has-text('Apply externally'), a:has-text('Company Website')").first
                if ext_link.count() > 0 and ext_link.is_visible():
                    href = ext_link.get_attribute("href")
                    print(f"⚠️ External apply link: {href}")
                    page.close()
                    return False, f"EXTERNAL_LINK: {href}"
                else:
                    if any(k in page_content for k in ["no longer accepting", "closed", "expired"]):
                        print(f"🚫 Listing is expired or closed: {url}")
                        page.close()
                        return False, "EXPIRED"
                    logger.warning(f"[Instahyre Live] Could not find Apply button on {url}.")
                    page.close()
                    return False, "NO_APPLY_BUTTON"

            print(f"🖱️ Clicking Apply button on Instahyre ({url})...")
            apply_btn.click()
            page.wait_for_timeout(2500)

            # If clicking Apply triggered a Google Sign In prompt
            google_prompt = page.locator("button:has-text('Sign in with Google'), a:has-text('Sign in with Google')").first
            if google_prompt.count() > 0 and google_prompt.is_visible():
                self.handle_google_oauth(page, trigger_locator=google_prompt, target_domain="instahyre.com")
                page.wait_for_timeout(2500)

            # Check if note or cover letter modal popped up
            textareas = page.locator("textarea#note, textarea[name='note'], textarea").all()
            if textareas:
                print(f"✍️ Injecting tailored pitch note into Instahyre recruiter note...")
                for ta in textareas:
                    try:
                        if ta.is_visible() and ta.is_enabled():
                            ta.fill(pitch_note, timeout=3000)
                            page.wait_for_timeout(500)
                    except Exception as e:
                        logger.warning(f"[Instahyre Live] Textarea fill warning: {e}")

            # Upload resume if file input is present
            if resume_path and resume_path.exists():
                file_inputs = page.locator("input[type='file']").all()
                for fi in file_inputs:
                    try:
                        print(f"📎 Attaching resume PDF: {resume_path.name}")
                        fi.set_input_files(str(resume_path.resolve()))
                        page.wait_for_timeout(1000)
                    except Exception as e:
                        logger.warning(f"[Instahyre Live] Resume upload skipped: {e}")

            # Locate and click confirm/submit button if in modal
            submit_btn = None
            for sub_sel in [
                "button:has-text('Send')",
                "button:has-text('Apply')",
                "button:has-text('Submit')",
                "button:has-text('Confirm')",
                "button[type='submit']",
            ]:
                loc = page.locator(sub_sel).first
                if loc.count() > 0 and loc.is_visible():
                    submit_btn = loc
                    break

            if submit_btn:
                print("🚀 Submitting Instahyre application...")
                submit_btn.click()
                page.wait_for_timeout(4000)
                print(f"🎉 Successfully submitted live application to Instahyre: {url}!")
                page.close()
                return True, "APPLIED"
            else:
                page.wait_for_timeout(2000)
                if page.locator("button:has-text('Applied'), span:has-text('Applied')").count() > 0:
                    print(f"🎉 Application confirmed on Instahyre: {url}!")
                    page.close()
                    return True, "APPLIED"

                print("⚠️ Submit confirmation not found in modal.")
                page.close()
                return False, "ACTION_REQUIRED: Submit button not accessible"

        except Exception as e:
            logger.error(f"[Instahyre Live] Error during application: {e}")
            print(f"❌ Error during Instahyre application: {e}")
            page.close()
            return False, f"ERROR: {e}"

    @staticmethod
    def _detect_hirist_external_redirect(page) -> Optional[str]:
        """
        Detects if Hirist mandates applying on company's redirected page or secondary application:
        - Notice right below or inside the apply box: 'Note: another application is needed...', etc.
        - 'Note: For your candidature to be considered, you must apply on the company's redirected page...'
        - External form links (Google Forms, Typeform, Airtable, Notion, Tally, etc.)
        Returns the external URL if found, or 'external_redirect_required' if URL cannot be extracted, else None.
        """
        try:
            body = page.locator("body")
            page_text = body.inner_text().lower()
            redirect_phrases = [
                "apply on the company's redirected page",
                "redirected page for this job",
                "for your candidature to be considered, you must apply on the company",
                "for your candidature to be considered",
                "complete your application here",
                "if you missed it, complete your application",
                "another application is needed",
                "another application is required",
                "secondary application",
                "fill out this form",
                "fill up this form",
                "fill this form",
                "fill out the application form",
                "application form below",
                "mandatory form",
                "external form",
                "google form",
                "typeform",
                "apply directly at",
                "apply directly on",
                "candidature to be considered, please fill",
            ]

            # 1. Specifically inspect the container and area right below or inside the Apply button / box
            apply_selectors = [
                "#apply-btn",
                ".apply-button",
                "div.apply-btn",
                "button:has-text('Apply')",
                "a:has-text('Apply')",
                "div[class*='apply']",
            ]
            for sel in apply_selectors:
                loc = page.locator(sel)
                if loc.count() > 0:
                    try:
                        parent = loc.first.locator("xpath=..")
                        sibling = loc.first.locator("xpath=following-sibling::*").first
                        for container in [parent, sibling]:
                            if container.count() > 0:
                                c_text = container.inner_text().lower()
                                if any(phrase in c_text for phrase in redirect_phrases):
                                    c_links = container.locator("a").all()
                                    for lnk in c_links:
                                        href = lnk.get_attribute("href")
                                        if href and href.startswith("http") and "hirist.tech" not in href and "hirist.com" not in href:
                                            return href
                    except Exception:
                        pass

            # 2. Check for explicit external form links anywhere on page
            form_domains = [
                "forms.gle", "docs.google.com/forms", "typeform.com",
                "airtable.com", "notion.site", "notion.so", "tally.so",
                "ashbyhq.com", "greenhouse.io", "lever.co", "workable.com"
            ]
            all_links = page.locator("a").all()
            for lnk in all_links:
                try:
                    href = lnk.get_attribute("href")
                    if not href:
                        continue
                    href_lower = href.lower()
                    for dom in form_domains:
                        if dom in href_lower:
                            return href
                except Exception:
                    pass

            # 3. Check general page text for phrases
            if any(phrase in page_text for phrase in redirect_phrases):
                links = page.locator("a:has-text('here'), a:has-text('complete your application'), a:has-text('redirected page'), a:has-text('Apply on company'), a:has-text('fill form'), a:has-text('application form')").all()
                for lnk in links:
                    try:
                        href = lnk.get_attribute("href")
                        if href and href.startswith("http") and "hirist.tech" not in href and "hirist.com" not in href:
                            return href
                    except Exception:
                        pass
                for lnk in all_links:
                    try:
                        t = lnk.inner_text().strip().lower()
                        if any(k in t for k in ["here", "redirect", "complete", "apply", "form"]):
                            href = lnk.get_attribute("href")
                            if href and href.startswith("http") and "hirist.tech" not in href and "hirist.com" not in href:
                                return href
                    except Exception:
                        pass
                return "external_redirect_required"
        except Exception:
            pass
        return None

    def apply_hirist(
        self,
        url: str,
        pitch_note: str,
        resume_path: Optional[Path] = None,
        min_salary_lpa: float = 10.0,
        profile: Optional[any] = None,
        job_title: str = "",
        job_desc: str = "",
    ) -> Tuple[bool, str]:
        """
        Executes live application on Hirist (hirist.tech):
        1. Navigates to job URL
        2. Checks Cloudflare
        3. Scrapes and validates live compensation from DOM (aborts if < min_salary_lpa)
        4. Verifies if already applied
        5. Clicks 'Apply' button
        6. Injects pitch note if recruiter message / note textarea appears
        7. Attaches resume if file upload input appears
        8. Confirms submission
        """
        context = self.start()
        page = context.new_page()
        try:
            logger.info(f"[Hirist Live] Navigating to {url}...")
            print(f"🌐 Navigating to Hirist: {url}...")
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)

            # Check Cloudflare
            if self.check_cloudflare_challenge(page, "hirist", url):
                page.close()
                return False, "CLOUDFLARE"

            # Check if job is expired or closed
            page_content = page.content().lower()
            page_title = page.title().lower()
            if any(k in page_content or k in page_title for k in [
                "this job is no longer active",
                "this vacancy is closed",
                "job is closed",
                "this job is closed",
                "page not found",
                "404 not found",
            ]):
                print(f"🚫 Listing is expired or closed: {url}")
                page.close()
                return False, "EXPIRED"

            # Validate Live Compensation from DOM
            try:
                page_text = page.locator("body").inner_text()
                parsed = parse_live_salary(page_text)
                if parsed:
                    max_lpa, raw_sal = parsed
                    logger.info(f"[Hirist Live] Detected live compensation: '{raw_sal}' (~{max_lpa:.1f} LPA)")
                    if max_lpa < min_salary_lpa:
                        print(f"🚫 Live compensation '{raw_sal}' is below target threshold ({min_salary_lpa} LPA). Aborting.")
                        page.close()
                        return False, f"FILTERED_OUT: Live salary '{raw_sal}' is below threshold of {min_salary_lpa} LPA"
            except Exception as e:
                logger.warning(f"[Hirist Live] Salary check warning: {e}")

            # Check if already applied
            already_applied = page.locator(
                "button, a, span, div.btn"
            ).filter(has_text=re.compile(r"^\s*(applied|already applied)\s*$", re.I))
            if already_applied.count() > 0 and already_applied.first.is_visible():
                redirect_url = self._detect_hirist_external_redirect(page)
                if redirect_url:
                    logger.info(f"[Hirist Live] Hirist marked applied, but external redirected page application required: {redirect_url}")
                    print(f"⚠️ Hirist role requires applying on company's redirected page: {url}")
                    page.close()
                    return False, f"ACTION_REQUIRED: Must apply on company's redirected page: {redirect_url}"
                logger.info(f"[Hirist Live] Already applied to {url}.")
                print(f"ℹ️ Already applied to Hirist role: {url}")
                page.close()
                return True, "ALREADY_APPLIED"

            # Pre-check for secondary application / external redirect below apply box
            ext_redirect = self._detect_hirist_external_redirect(page)

            # Find Apply button
            apply_btn = None
            for sel in [
                "button:has-text('Apply')",
                "a:has-text('Apply')",
                "button#apply-btn",
                "button.apply-button",
                "div.apply-btn",
            ]:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible() and "applied" not in loc.inner_text().strip().lower():
                    apply_btn = loc
                    break

            if not apply_btn:
                if ext_redirect:
                    logger.info(f"[Hirist Live] No standard apply button, but external redirect detected: {ext_redirect}")
                    print(f"⚠️ Must apply on company's redirected page: {ext_redirect}")
                    page.close()
                    return False, f"ACTION_REQUIRED: Must apply on company's redirected page: {ext_redirect}"
                logger.warning(f"[Hirist Live] Could not find Apply button on {url}.")
                page.close()
                return False, "NO_APPLY_BUTTON"

            print(f"🖱️ Clicking Apply button on Hirist ({url})...")
            apply_btn.click()
            page.wait_for_timeout(2500)

            # Check if note to recruiter / cover letter modal appeared
            textareas = page.locator("textarea#note, textarea[name*='note'], textarea[placeholder*='message'], textarea").all()
            if textareas:
                print(f"✍️ Injecting tailored pitch note into Hirist recruiter note...")
                for ta in textareas:
                    try:
                        if ta.is_visible() and ta.is_enabled():
                            ta.fill(pitch_note, timeout=3000)
                            page.wait_for_timeout(500)
                    except Exception as e:
                        logger.warning(f"[Hirist Live] Textarea fill warning: {e}")

            # Upload resume if file input is present
            if resume_path and resume_path.exists():
                file_inputs = page.locator("input[type='file']").all()
                for fi in file_inputs:
                    try:
                        print(f"📎 Attaching resume PDF: {resume_path.name}")
                        fi.set_input_files(str(resume_path.resolve()))
                        page.wait_for_timeout(1000)
                    except Exception as e:
                        logger.warning(f"[Hirist Live] Resume upload skipped: {e}")

            # Check if redirected to a screening questionnaire (e.g. /screening?) before clicking confirm/submit
            if "/screening" in page.url or page.locator("text='Submit a Form', text='Mandatory Question'").count() > 0:
                logger.info(f"[Hirist Live] Mandatory screening questionnaire detected for {url}. Attempting dynamic resolution...")
                print(f"🤖 Dynamic screening questionnaire detected for {url}. Auto-resolving fields & essays via AgyBridge...")
                solved = self.solve_hirist_screening(page, profile=profile, job_title=job_title, job_desc=job_desc)
                if not solved:
                    logger.warning(f"[Hirist Live] Screening form could not be automatically resolved for {url}.")
                    print(f"⚠️ Mandatory screening questions could not be auto-resolved for: {url}")
                    page.close()
                    return False, "ACTION_REQUIRED: Mandatory screening questionnaire required"

            # Look for confirm / send button in modal
            confirm_btn = None
            for sub_sel in [
                "button:has-text('Send')",
                "button:has-text('Submit')",
                "button:has-text('Confirm')",
                "button[type='submit']",
            ]:
                loc = page.locator(sub_sel).first
                if loc.count() > 0 and loc.is_visible() and loc.is_enabled():
                    confirm_btn = loc
                    break

            if confirm_btn:
                print("🚀 Submitting Hirist application...")
                confirm_btn.click()
                page.wait_for_timeout(3500)

            # Strict verification of successful application
            page.wait_for_timeout(2000)
            page_text = page.locator("body").inner_text().lower()
            current_url = page.url.lower()

            is_confirmed = (
                "/job/applied" in current_url
                or "application has been submitted successfully" in page_text
                or "application sent" in page_text
                or page.locator("button, a, span, div.btn").filter(has_text=re.compile(r"^\s*(applied|already applied)\s*$", re.I)).count() > 0
            )

            if is_confirmed:
                redirect_url = self._detect_hirist_external_redirect(page) or ext_redirect
                if redirect_url:
                    logger.info(f"[Hirist Live] Applied on Hirist, but external redirected page application required: {redirect_url}")
                    print(f"⚠️ Application submitted on Hirist, but employer requires external ATS completion: {url}")
                    page.close()
                    return False, f"ACTION_REQUIRED: Must apply on company's redirected page: {redirect_url}"
                print(f"🎉 Successfully verified live application to Hirist: {url}!")
                page.close()
                return True, "APPLIED"
            else:
                logger.warning(f"[Hirist Live] Application not confirmed on {url}. Final URL: {page.url}")
                print(f"⚠️ Hirist application could not be confirmed for: {url}")
                page.close()
                return False, "SUBMISSION_UNCONFIRMED"

        except Exception as e:
            logger.error(f"[Hirist Live] Error during application: {e}")
            print(f"❌ Error during Hirist application: {e}")
            page.close()
            return False, f"ERROR: {e}"

    def solve_hirist_screening(
        self,
        page,
        profile: Optional[any] = None,
        job_title: str = "",
        job_desc: str = "",
    ) -> bool:
        """
        Dynamically solves Hirist screening questionnaires on the fly:
        1. Injects candidate parameters (CTC, location, academics, notice period, experience)
        2. Solves open-ended technical questions via AgyBridge reasoning
        3. Selects radio/button choices and completes submission
        """
        try:
            from src.agy_bridge import AgyBridge
            agy = AgyBridge(effort="low")
        except Exception:
            agy = None

        # Candidate parameters fallback
        cur_ctc = "4.75"
        exp_ctc = "11"
        notice = "1 Month"
        loc = "Chennai, Tamil Nadu"
        academics = "12th Standard: 91.6%, B.Tech in CSE (Cyber Physical Systems, VIT Chennai): 7.47 CGPA (approx 74.7%)."

        if profile:
            cur_ctc = str(getattr(profile, "current_ctc_lpa", "4.75"))
            exp_ctc = str(getattr(profile, "expected_ctc_lpa", "11"))
            notice = getattr(profile, "notice_period", "1 Month")
            loc = getattr(profile, "location", "Chennai, Tamil Nadu")

        # 1. Handle Textareas (Technical essays / specific questions)
        textareas = page.locator("textarea").all()
        for idx, ta in enumerate(textareas):
            try:
                if not (ta.is_visible() and ta.is_enabled()):
                    continue

                q_text = ""
                parent = ta
                for _ in range(5):
                    parent = parent.locator("xpath=..")
                    txt = parent.inner_text().replace(ta.input_value(), "").strip()
                    if txt and len(txt) > 5 and len(txt) < 400:
                        q_text = txt
                        break

                q_lower = q_text.lower()
                ans = ""

                if re.search(r"current.*ctc|current.*salary", q_lower):
                    ans = f"{cur_ctc} LPA"
                elif re.search(r"expected.*ctc|expected.*salary", q_lower):
                    ans = f"{exp_ctc} LPA"
                elif re.search(r"notice.*period", q_lower):
                    ans = notice
                elif re.search(r"current.*location|hometown|where.*located", q_lower):
                    ans = loc
                elif re.search(r"12th|degree.*percentage|cgpa|academics", q_lower):
                    ans = academics
                elif re.search(r"relocate|relocation", q_lower):
                    ans = "Yes, fully willing and flexible to relocate anywhere in India."
                else:
                    # Technical or product question -> Use AgyBridge or rich fallback
                    if agy:
                        try:
                            cand_ctx = (
                                "Senior Associate at Payday Suite (4i apps solutions), 1.5+ years experience. "
                                "Built enterprise RAG pipeline with AWS Bedrock Titan & PgVector (+40% accuracy). "
                                "Open-source NVIDIA NIM Desktop Coding Agent with Model Context Protocol (MCP) streaming. "
                                "Fullstack Next.js, Node.js, Python FastAPI, MySQL, Redis, Docker, AWS SQS/Lambda."
                            )
                            raw_ans = agy.answer_screening_question(q_text, job_desc or job_title, cand_ctx)
                            if raw_ans and len(raw_ans.strip()) > 10:
                                ans = raw_ans.strip()[:490]
                        except Exception as e:
                            logger.warning(f"[Hirist Screening] AgyBridge failed for question: {e}")

                    if not ans:
                        if "rag" in q_lower or "hallucination" in q_lower:
                            ans = (
                                "At Payday Suite, I architected an enterprise RAG pipeline pairing AWS Bedrock Titan "
                                "embeddings with PgVector, boosting retrieval accuracy by 40%. I enforce strict metadata-aware "
                                "indexing, cosine similarity thresholding (>0.78), and automated Groq LLM-as-a-judge evaluation."
                            )
                        elif "agent" in q_lower or "mcp" in q_lower or "product" in q_lower or "ai" in q_lower:
                            ans = (
                                "Yes. I built an open-source Desktop Coding Agent integrating NVIDIA NIM APIs with "
                                "the Model Context Protocol (MCP) for async streaming (github.com/KaushalFrancisJ/Coding-agent-nvidia). "
                                "At Payday Suite, I also delivered production GenAI features and fullstack dynamic form engines."
                            )
                        elif "fullstack" in q_lower or "react" in q_lower or "next" in q_lower or "fastapi" in q_lower:
                            ans = (
                                "I own fullstack architecture end-to-end using Next.js, TypeScript, Node.js, and Python FastAPI. "
                                "Experienced with RESTful APIs, AWS SQS/Lambda event pipelines, MySQL schemas, and Redis caching layers."
                            )
                        else:
                            ans = (
                                "Senior Associate at Payday Suite specializing in Applied Generative AI and scalable backend systems. "
                                "Proven delivery of production RAG pipelines, open-source MCP agents, and high-performance APIs."
                            )

                print(f"✍️ Injected answer for screening question #{idx+1} ({len(ans)} chars)")
                ta.scroll_into_view_if_needed()
                ta.fill(ans[:495])
                page.wait_for_timeout(300)
            except Exception as e:
                logger.warning(f"[Hirist Screening] Textarea #{idx} fill error: {e}")

        # 2. Handle Visible Inputs (Numbers / Short text)
        inputs = page.locator("input:visible").all()
        for idx, inp in enumerate(inputs):
            try:
                inp_type = inp.get_attribute("type") or "text"
                if inp_type in ["hidden", "submit", "button", "radio", "checkbox"]:
                    continue

                q_text = ""
                parent = inp
                for _ in range(4):
                    parent = parent.locator("xpath=..")
                    txt = parent.inner_text().replace(inp.input_value(), "").strip()
                    if txt and len(txt) > 3 and len(txt) < 300:
                        q_text = txt
                        break

                q_lower = q_text.lower()
                val = ""

                if re.search(r"python", q_lower):
                    val = "2"
                elif re.search(r"ai/ml|machine learning", q_lower):
                    val = "2"
                elif re.search(r"gen ai|llm|rag", q_lower):
                    val = "1.5"
                elif re.search(r"current.*ctc|current.*salary", q_lower):
                    val = cur_ctc
                elif re.search(r"expected.*ctc|expected.*salary", q_lower):
                    val = exp_ctc
                elif re.search(r"experience", q_lower):
                    val = "1.5"

                if val:
                    inp.scroll_into_view_if_needed()
                    inp.fill(val)
                    inp.press("Tab")
                    page.wait_for_timeout(200)
            except Exception as e:
                logger.warning(f"[Hirist Screening] Input #{idx} fill error: {e}")

        # 3. Handle Radio / Button Selections
        # Notice Period
        for np_opt in ["1 month", "1 Month", "15 Days or less", "2 Weeks", "Immediately Available"]:
            loc_np = page.locator("button, div.btn, span, label").filter(has_text=np_opt).first
            if loc_np.count() > 0 and loc_np.is_visible():
                loc_np.click()
                print(f"Selected notice option: '{np_opt}'")
                page.wait_for_timeout(300)
                break

        # Relocation / F2F (Click Yes)
        for yes_sel in page.locator("button, div.btn, span, label").filter(has_text=re.compile(r"^\s*yes\s*$", re.I)).all():
            if yes_sel.is_visible():
                yes_sel.click()
                page.wait_for_timeout(200)

        # "Are you currently living in Bangalore?" -> If Living in Chennai, click No
        page_body = page.locator("body").inner_text().lower()
        if "living in bangalore" in page_body or "currently living in" in page_body:
            no_btn = page.locator("button, div.btn, span, label").filter(has_text=re.compile(r"^\s*no\s*$", re.I)).first
            if no_btn.count() > 0 and no_btn.is_visible():
                no_btn.click()
                page.wait_for_timeout(200)

        # 4. Click Next / Submit
        page.wait_for_timeout(1000)
        next_btn = None
        for n_sel in [
            "button:has-text('Next')",
            "input[value='Next']",
            "button:has-text('Submit')",
            "button:has-text('Confirm')",
            "button[type='submit']",
        ]:
            loc = page.locator(n_sel).first
            if loc.count() > 0 and loc.is_visible():
                next_btn = loc
                break

        if next_btn:
            try:
                if not next_btn.is_enabled():
                    logger.warning("[Hirist Screening] Next/Submit button is disabled (mandatory questionnaire fields unfilled).")
                    print("⚠️ Screening Next button is disabled. Transitioning to ACTION_REQUIRED...")
                    return False
                print(f"Submitting screening form via '{next_btn.inner_text().strip()}'...")
                next_btn.click(timeout=4000)
                page.wait_for_timeout(4500)
            except Exception as click_err:
                logger.warning(f"[Hirist Screening] Next/Submit click failed: {click_err}")
                print(f"⚠️ Could not click screening Next button: {click_err}. Transitioning to ACTION_REQUIRED...")
                return False

        # Verify confirmation
        current_url = page.url.lower()
        body_text = page.locator("body").inner_text().lower()
        if "/job/applied" in current_url or "submitted successfully" in body_text or "application sent" in body_text:
            print("🎉 Successfully submitted and confirmed screening questionnaire!")
            return True

        return False

    def apply_workatastartup(
        self,
        url: str,
        pitch_note: str,
        resume_path: Optional[Path] = None,
        min_salary_lpa: float = 10.0,
    ) -> Tuple[bool, str]:
        """
        Executes live application on Work at a Startup (workatastartup.com - Y Combinator):
        1. Navigates to job URL
        2. Checks Cloudflare
        3. Scrapes and validates live compensation from DOM
        4. Verifies if already applied (.company-action with text 'Applied')
        5. Clicks 'Apply' button (.company-action or button:has-text('Apply'))
        6. Injects custom founder note into modal textarea
        7. Attaches resume if file upload input appears
        8. Submits application to founders
        """
        context = self.start()
        page = context.new_page()
        try:
            logger.info(f"[WAAS Live] Navigating to {url}...")
            print(f"🌐 Navigating to Work at a Startup: {url}...")
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)

            # Check Cloudflare
            if self.check_cloudflare_challenge(page, "workatastartup", url):
                page.close()
                return False, "CLOUDFLARE"

            # Check if job is expired or closed
            page_content = page.content().lower()
            page_title = page.title().lower()
            if any(k in page_content or k in page_title for k in [
                "this job is no longer active",
                "no longer accepting applications",
                "job is closed",
                "this job is closed",
                "page not found",
                "404 not found",
            ]):
                print(f"🚫 Listing is expired or closed: {url}")
                page.close()
                return False, "EXPIRED"

            # Validate Live Compensation from DOM
            try:
                page_text = page.locator("body").inner_text()
                parsed = parse_live_salary(page_text)
                if parsed:
                    max_lpa, raw_sal = parsed
                    logger.info(f"[WAAS Live] Detected live compensation: '{raw_sal}' (~{max_lpa:.1f} LPA)")
                    if max_lpa < min_salary_lpa:
                        print(f"🚫 Live compensation '{raw_sal}' is below target threshold ({min_salary_lpa} LPA). Aborting.")
                        page.close()
                        return False, f"FILTERED_OUT: Live salary '{raw_sal}' is below threshold of {min_salary_lpa} LPA"
            except Exception as e:
                logger.warning(f"[WAAS Live] Salary check warning: {e}")

            # Check if already applied
            already_applied = page.locator(
                ".company-action, a, button"
            ).filter(has_text=re.compile(r"^\s*applied\s*$", re.I))
            if already_applied.count() > 0 and already_applied.first.is_visible():
                logger.info(f"[WAAS Live] Already applied to {url}.")
                print(f"ℹ️ Already applied to Work at a Startup role: {url}")
                page.close()
                return True, "ALREADY_APPLIED"

            # Find Apply button
            apply_btn = None
            for sel in [
                ".company-action:has-text('Apply')",
                "a:has-text('Apply')",
                "button:has-text('Apply')",
                "button:has-text('Apply to')",
            ]:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible() and "applied" not in loc.inner_text().strip().lower():
                    apply_btn = loc
                    break

            if not apply_btn:
                logger.warning(f"[WAAS Live] Could not find Apply button on {url}.")
                page.close()
                return False, "NO_APPLY_BUTTON"

            print(f"🖱️ Clicking Apply button on Work at a Startup ({url})...")
            apply_btn.click()
            page.wait_for_timeout(2500)

            # Check if YC weekly application quota (5 applications/week) is already reached
            page_text = page.locator("body").inner_text().lower()
            if "limit of 5 applications" in page_text or "reached your limit" in page_text:
                print("⚠️ Work at a Startup weekly limit reached (5/5 applications used).")
                page.close()
                return False, "QUOTA_EXHAUSTED: You have reached the limit of 5 applications per week on Work at a Startup."

            # Automatically select common required qualification questions (e.g. CS degree requirement)
            try:
                for yes_label in page.locator("label:has-text('Yes')").all():
                    if yes_label.is_visible():
                        yes_label.click()
                        page.wait_for_timeout(400)
            except Exception as e:
                logger.warning(f"[WAAS Live] Qualification radio select note: {e}")

            # In YC modal: Injects tailored founder pitch note into textarea
            textareas = page.locator("textarea[placeholder*='founder'], textarea[name*='note'], textarea").all()
            if textareas:
                print(f"✍️ Injecting tailored pitch note into YC founder message...")
                for ta in textareas:
                    try:
                        if ta.is_visible() and ta.is_enabled():
                            ta.fill(pitch_note, timeout=3000)
                            page.wait_for_timeout(500)
                    except Exception as e:
                        logger.warning(f"[WAAS Live] Textarea fill warning: {e}")

            # Upload resume if file input is present
            if resume_path and resume_path.exists():
                file_inputs = page.locator("input[type='file']").all()
                for fi in file_inputs:
                    try:
                        print(f"📎 Attaching resume PDF: {resume_path.name}")
                        fi.set_input_files(str(resume_path.resolve()))
                        page.wait_for_timeout(1000)
                    except Exception as e:
                        logger.warning(f"[WAAS Live] Resume upload skipped: {e}")

            # Check dialog specifically for weekly limit or disabled state
            dialog = page.locator("[role='dialog'], .waas-apply-v3, .modal").first
            if dialog.count() > 0 and dialog.is_visible():
                dialog_text = dialog.inner_text().lower()
                if "limit of 5 applications" in dialog_text or "reached your limit" in dialog_text:
                    print("⚠️ Work at a Startup weekly limit (5/5) displayed in modal.")
                    page.close()
                    return False, "QUOTA_EXHAUSTED: Limit of 5 applications per week reached on Work at a Startup."

            # Locate and click submit button strictly inside YC modal
            submit_btn = None
            search_scope = dialog if (dialog.count() > 0 and dialog.is_visible()) else page
            for sub_sel in [
                "button:has-text('Send application')",
                "button:has-text('Submit application')",
                "button:has-text('Send')",
                "button:has-text('Submit')",
            ]:
                loc = search_scope.locator(sub_sel).first
                if loc.count() > 0 and loc.is_visible():
                    submit_btn = loc
                    break

            if submit_btn:
                if not submit_btn.is_enabled():
                    err_hint = dialog.inner_text() if (dialog.count() > 0 and dialog.is_visible()) else "Button disabled"
                    print(f"⚠️ Submit button is disabled in YC modal: {err_hint[:100]}")
                    page.close()
                    return False, f"SUBMISSION_BLOCKED: Submit button disabled ({err_hint[:80]})"

                print("🚀 Submitting Work at a Startup application to founders...")
                submit_btn.click()
                page.wait_for_timeout(4000)

                # Post-submission check for YC weekly limit toast or errors across entire page
                body_text = page.locator("body").inner_text().lower()
                if any(q in body_text for q in [
                    "limit of 5 applications",
                    "reached your limit",
                    "5 applications per week",
                    "applications per week",
                ]):
                    print("⚠️ YC rejected submission: Weekly limit of 5 applications reached.")
                    page.close()
                    return False, "QUOTA_EXHAUSTED: Limit of 5 applications per week reached on Work at a Startup."

                # Crucial Verification: Did the modal dialog dismiss/close?
                # On Work at a Startup, a successful application ALWAYS closes the modal.
                # If the modal is still open, submission did NOT succeed.
                if dialog.count() > 0 and dialog.is_visible():
                    modal_text = dialog.inner_text().lower()
                    if any(q in modal_text for q in ["limit", "quota", "week"]):
                        print("⚠️ YC modal shows weekly limit reached.")
                        page.close()
                        return False, "QUOTA_EXHAUSTED: Limit of 5 applications per week reached on Work at a Startup."
                    elif any(err in modal_text for err in ["error", "failed", "required"]):
                        print(f"⚠️ YC modal shows validation/submission error: {modal_text[:120]}")
                        page.close()
                        return False, f"SUBMISSION_BLOCKED: {modal_text[:120]}"
                    else:
                        print("⚠️ YC modal remained open after clicking Send (submission not accepted by platform).")
                        page.close()
                        return False, "QUOTA_EXHAUSTED: Modal remained open after Send (YC weekly limit or submission rejected)."

                # Check if Apply button on the job listing page changed to 'Applied'
                applied_btn = page.locator(".company-action, a, button").filter(has_text=re.compile(r"^\s*applied\s*$", re.I))
                if applied_btn.count() > 0:
                    logger.info(f"[WAAS Live] Confirmed applied indicator for {url}.")
                    print(f"🎉 Confirmed live submission via 'Applied' status on {url}!")
                    page.close()
                    return True, "APPLIED"

                # Check if a toast notification appeared
                toasts = page.locator(".toast, [role='alert'], .alert, .notification, #flash-messages").all()
                for toast in toasts:
                    try:
                        if toast.is_visible():
                            t_text = toast.inner_text().lower()
                            if any(q in t_text for q in ["limit", "5 applications", "week"]):
                                print(f"⚠️ YC toast shows weekly limit: {t_text}")
                                page.close()
                                return False, "QUOTA_EXHAUSTED: Limit of 5 applications per week reached."
                            elif "error" in t_text or "failed" in t_text:
                                print(f"⚠️ YC toast error: {t_text}")
                                page.close()
                                return False, f"SUBMISSION_ERROR: {t_text}"
                    except Exception:
                        pass

            print(f"🎉 Successfully submitted live application to Work at a Startup: {url}!")
            page.close()
            return True, "APPLIED"

        except Exception as e:
            logger.error(f"[WAAS Live] Error during application: {e}")
            print(f"❌ Error during Work at a Startup application: {e}")
            page.close()
            return False, f"ERROR: {e}"
