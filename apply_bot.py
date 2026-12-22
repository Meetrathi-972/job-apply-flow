"""
Internship auto-apply bot
-------------------------
1. Reads the SimplifyJobs Summer2027-Internships README
   (Software Engineering + Data Science/AI/ML sections)
2. Clicks each Apply button (opens in a new tab)
3. Runs your Jobright flow: custom resume -> apply now -> account/sign-in -> autofill -> continue loop -> submit
4. Goes back to the list tab, clicks "Yes, I applied", moves on to the next job

Usage (Windows, from this folder):
    pip install playwright
    python apply_bot.py setup            # ONE TIME: opens Chrome so you log into Google + Jobright
    python apply_bot.py list             # just print the jobs it found
    python apply_bot.py run --limit 2 --dry-run   # test: goes through everything but does NOT press Submit
    python apply_bot.py run --limit 20   # real run

Retryable stalls are revisited up to three times after the rest of the batch;
use --revisit-attempts N to change that. Applicant-only answers, consent and
CAPTCHAs remain open for the applicant instead of being guessed or bypassed.

Password is never stored in this file: set APPLY_PASSWORD env var or type it when asked.
"""
import argparse, getpass, html, json, os, re, socket, subprocess, sys, time, urllib.request
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

# ----------------------------- CONFIG ---------------------------------------
RAW_README = "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/README.md"
LIST_URL = ("https://github.com/SimplifyJobs/Summer2027-Internships/blob/dev/README.md"
            "#-data-science-ai--machine-learning-internship-roles")
SECTIONS = ["Software Engineering Internship Roles",
            "Data Science, AI & Machine Learning Internship Roles"]

CANDIDATE_CONFIG_FILE = Path("candidate.json")
try:
    CANDIDATE = json.loads(CANDIDATE_CONFIG_FILE.read_text(encoding="utf-8-sig"))
except FileNotFoundError:
    CANDIDATE = {}
except (json.JSONDecodeError, OSError) as exc:
    raise SystemExit(f"Could not read {CANDIDATE_CONFIG_FILE}: {exc}")

EMAIL = str(CANDIDATE.get("email", "")).strip()
FIRST_NAME = str(CANDIDATE.get("first_name", "")).strip()
LAST_NAME = str(CANDIDATE.get("last_name", "")).strip()
PHONE = str(CANDIDATE.get("phone", "")).strip()
RESUME_PREFIX = str(CANDIDATE.get("resume_prefix", "")).strip()
# Dedicated Chrome profile folder for the bot (Chrome blocks automation on your everyday profile).
BOT_PROFILE_DIR = str(Path.home() / "chrome-job-bot-profile")
DEBUG_PORT = 9222

RESUME_RULES = [
    (r"computer vision|image processing|visual perception", "COMPUTER_VISION_Engineer"),
    (r"data engineer|data platform|data infrastructure|data pipeline|\betl\b|database", "Data_Engineering"),
    (r"machine learning|deep learning|robot learning|reinforcement learning|\bml\b|\bai\b|artificial intelligence|\bllm\b|generative", "AI_ML_Engineer"),
    (r"data scien|analytics|data analy|statistic|business intelligence|\bbi\b", "DataScience"),
    (r"software|\bswe\b|backend|full.?stack|front.?end|developer|application technology|automation", "SDE"),
]

MAX_FORM_STEPS = 25        # max "continue" pages per application
MAX_REVISITS = 3            # retries after the initial attempt, after other jobs get a turn
OTP_SENDERS = {
    "icfcjb.fa.ocs.oraclecloud.com": "noreply@honeywellaerospace.com",
    "ejko.fa.us2.oraclecloud.com": "ejko.fa.sender.2@workflow.mail.us2.cloud.oracle.com",
    "egup.fa.us2.oraclecloud.com": "egup.fa.sender.1@workflow.email.us-phoenix-1.ocs.oraclecloud.com",
    "hdow.fa.us6.oraclecloud.com": "hdow.fa.sender@workflow.email.us-ashburn-1.ocs.oraclecloud.com",
}
STATE_FILE = Path("applied.json")
RUN_LOG = Path("application-run.log")
DEBUG_DIR = Path("debug")
REVISITABLE_STATUSES = {
    "autofill_timeout", "autofill_unavailable", "continue_disabled",
    "continue_no_progress", "custom_resume_not_ready", "custom_resume_unavailable",
    "no_apply_now", "no_jobright_panel", "portal_error", "portal_outage",
    "required_answers_needed", "session_keepalive_required", "stuck", "submit_disabled",
}
RECHECK_IN_PLACE_STATUSES = {
    "autofill_timeout", "continue_disabled", "continue_no_progress",
    "portal_error", "portal_outage", "session_keepalive_required", "stuck",
    "submit_disabled",
}


def retryable_autofill_intercept(status):
    """Recognize Jobright's progress overlay blocking an Autofill retry."""
    lowered = str(status).casefold()
    return (lowered.startswith("error:") and "autofill" in lowered
            and "intercepts pointer events" in lowered)


def retryable_transient_error(status):
    """Retry browser/extension timing failures instead of treating them as final."""
    lowered = str(status).casefold()
    return lowered.startswith("error:") and any(token in lowered for token in (
        "timeout", "frame was detached", "target page, context or browser has been closed",
        "intercepts pointer events", "failed to open a new tab", "target.createtarget",
    ))


HELD_STATUSES = {"captcha_required", "consent_required", "email_verification_required",
                 "account_signin_required", "portal_access_denied"}


def should_retry(record, review_held=False):
    """Decide whether a recorded (or missing) attempt can safely be tried again."""
    status = record.get("status")
    last_status = record.get("last_status", status)
    if status in ("applied", "already_applied", "applied?"):
        return False
    current = last_status if status == "retry_pending" else status
    return (current is None or current in REVISITABLE_STATUSES
            or retryable_autofill_intercept(current) or retryable_transient_error(current)
            or (review_held and last_status in HELD_STATUSES))


def needs_work_authorization_review(job):
    """Hold listings whose every location is in Canada or the UK (outside the U.S. work scope)."""
    places = [p.strip() for p in str(job.get("location", "")).split(";") if p.strip()]
    outside = re.compile(
        r"\b(?:canada|uk|united kingdom|england|scotland|wales|northern ireland)$|"
        r"^(?:toronto, on|montreal, qc|vancouver, bc|calgary, ab|london)$", re.I)
    return bool(places) and all(outside.search(place) for place in places)


def filter_terms(value):
    """Split a comma-separated filter into lowercase terms."""
    return [term.strip().casefold() for term in (value or "").split(",") if term.strip()]


def matches_any(text, terms):
    """Match whole words or phrases, so "AI" does not match "Maintenance"."""
    return any(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text.casefold()) for term in terms)


def job_allowed(job, args):
    """Apply the --title/--location/--company style filters to one listing."""
    for field in ("title", "location", "company"):
        wanted = filter_terms(getattr(args, field))
        blocked = filter_terms(getattr(args, f"exclude_{field}"))
        if wanted and not matches_any(job[field], wanted):
            return False
        if blocked and matches_any(job[field], blocked):
            return False
    host = (urlsplit(job["url"]).hostname or "").casefold()
    if any(site in host for site in filter_terms(args.skip_sites)):
        return False
    return args.include_canada_uk or not needs_work_authorization_review(job)


ANSWERS_FILE = Path("candidate-confirmed.json")
ANSWER_TYPES = {
    "school": str, "highest_completed_degree": str, "gpa": (str, int, float),
    "current_city": str, "summer_2027_start_date": str,
    "willing_to_relocate_boston": bool, "currently_holds_opt": bool,
    "active_interviews_or_offers_affecting_timeline": bool,
    "listed_export_regions_citizen_or_permanent_resident": bool,
    "spouse_or_child_government_employment_last_5_years": bool,
    "tesla_summer_2027_duration_months": int, "tesla_summer_2027_full_time": bool,
    "tesla_summer_2027_thesis_required": bool,
}


def load_confirmed_answers():
    """Read the applicant's optional answers; null and blank mean "not answered"."""
    if not ANSWERS_FILE.exists():
        return {}
    data = json.loads(ANSWERS_FILE.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return {key: value for key, value in data.items()
            if value is not None and not (isinstance(value, str) and not value.strip())}


def answer_problems(facts):
    """Describe answers the bot would ignore or misuse."""
    problems = []
    for key, value in facts.items():
        expected = ANSWER_TYPES.get(key)
        if expected is None:
            problems.append(f"{key}: unknown setting")
        elif expected is bool and not isinstance(value, bool):
            problems.append(f"{key}: use true, false or null without quotes")
        elif expected is not bool and (isinstance(value, bool) or not isinstance(value, expected)):
            problems.append(f"{key}: use " + ("a whole number" if expected is int else "text in quotes"))
        elif key == "tesla_summer_2027_duration_months" and not 1 <= value <= 7:
            problems.append(f"{key}: use 1 to 7 (7 means 7 or more)")
        elif key == "summer_2027_start_date":
            try:
                date.fromisoformat(value)
            except ValueError:
                problems.append(f"{key}: use YYYY-MM-DD, for example 2027-05-24")
    return problems
# ----------------------------------------------------------------------------


class Tee:
    """Write run progress to the console and a persistent UTF-8 log."""
    def __init__(self, *streams):
        self.streams = streams

    def write(self, value):
        for stream in self.streams:
            stream.write(value)
            stream.flush()
        return len(value)

    def flush(self):
        for stream in self.streams:
            stream.flush()

    def isatty(self):
        return any(getattr(stream, "isatty", lambda: False)() for stream in self.streams)


# ============================ JOB LIST PARSING ================================
def fetch_jobs():
    md = urllib.request.urlopen(RAW_README, timeout=60).read().decode("utf-8")
    parts = re.split(r"\n## ", md)
    jobs = []
    for sec in SECTIONS:
        body = next((p for p in parts if sec in p.split("\n", 1)[0]), None)
        if body is None:
            print(f"[warn] section not found: {sec}")
            continue
        last_company = ""
        for row in re.findall(r"<tr>(.*?)</tr>", body, re.S):
            tds = re.findall(r"<td>(.*?)</td>", row, re.S)
            if len(tds) < 5:
                continue
            strip = lambda s: html.unescape(re.sub(r"<[^>]+>", "", s)).strip()
            company = re.sub(r"[^\w\s&.,'()-]", "", strip(tds[0])).strip()
            if "↳" in tds[0] or not company:
                company = last_company
            last_company = company
            if "🔒" in row:                       # closed posting
                continue
            links = [html.unescape(h) for h in re.findall(r'href="([^"]+)"', tds[3])
                     if "simplify.jobs" not in h]
            if not links:
                continue
            # Multi-location cells use <br> inside <details>; keep them separate.
            places = re.sub(r"<summary>.*?</summary>", "", tds[2], flags=re.S)
            places = re.split(r"<br\s*/?>", places)
            jobs.append(dict(section=sec, company=company, title=strip(tds[1]),
                             location="; ".join(p for p in map(strip, places) if p), age=strip(tds[4]), url=links[0]))
    return jobs


def load_state():
    return json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}


def save_state(state):
    temp = STATE_FILE.with_suffix('.tmp')
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(STATE_FILE)


# ============================ CHROME / PLAYWRIGHT =============================
def chrome_path():
    for p in [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
              r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
              str(Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe"),
              "/usr/bin/google-chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]:
        if os.path.exists(p):
            return p
    sys.exit("Chrome not found - edit chrome_path() in the script.")


def port_open():
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", DEBUG_PORT)) == 0


def launch_chrome(debug=True):
    args = [chrome_path(), f"--user-data-dir={BOT_PROFILE_DIR}", "--no-first-run"]
    if debug:
        args.append(f"--remote-debugging-port={DEBUG_PORT}")
    subprocess.Popen(args)


# ============================ UI HELPERS ======================================
def snap(page, name):
    DEBUG_DIR.mkdir(exist_ok=True)
    stamp = f"{time.time_ns()}_{re.sub(r'[^a-z0-9]+', '_', name.lower())[:120]}"
    try:
        if page is None or page.is_closed() or urlsplit(page.url).hostname in {"mail.google.com", "accounts.google.com"}:
            return None
        page.screenshot(path=str(DEBUG_DIR / f"{stamp}.png"), timeout=4000,
                        mask=[page.locator('input[type="password"], input[autocomplete="one-time-code"], input[id^="pin-code-"]')])
        # Save a structural copy for debugging without executable scripts or stored field values.
        dom = page.evaluate("""() => {
            const doc=document.documentElement.cloneNode(true);
            doc.querySelectorAll('script,template,meta,iframe,link').forEach(e=>e.remove());
            doc.querySelectorAll('*').forEach(e=>{
                for(const a of [...e.attributes]) if(!/^(id|name|class|role|type|required|disabled|readonly|for|placeholder|aria-label|aria-hidden|aria-required|aria-invalid|data-automation-id)$/.test(a.name)) e.removeAttribute(a.name);
                if(e.matches('textarea')) e.textContent='';
            });
            return doc.outerHTML;
        }""")
        (DEBUG_DIR / f"{stamp}.html").write_text(dom, encoding="utf-8")
        return stamp
    except Exception as exc:
        print(f"    Could not save full page evidence ({type(exc).__name__})")
        return stamp if (DEBUG_DIR / f"{stamp}.png").exists() else None


def clear_jobright_intercept(page):
    """Remove Jobright's known click shield from an employer page before an action.

    The extension injects this fixed overlay when switching tabs. Playwright can
    see the real form control, but a normal click is intercepted by the shield.
    Only remove the extension-owned overlay; never force clicks through arbitrary
    employer dialogs or consent screens.
    """
    try:
        return page.evaluate("""() => {
          const nodes = [...document.querySelectorAll('.bring-to-foreground-overlay[data-jobright-helper-page-fixed="true"]')];
          nodes.forEach(node => node.remove());
          return nodes.length;
        }""")
    except Exception:
        return 0


def accept_authorized_cookie_prompt(page):
    """Accept the known site cookie dialog the applicant already reviewed."""
    for frame in page.frames:
        try:
            button = frame.locator("#consent_prompt_submit:visible").first
            if button.count() and button.is_visible():
                button.click(timeout=5000)
                page.wait_for_timeout(500)
                print("    accepted reviewed cookie prompt", flush=True)
                return True
        except Exception:
            continue
    return False


FORWARD_ACTION = r"^\s*(?:(?:save\s*(?:and|&)\s*)?(?:continue(?: to (?:the )?next (?:page|step))?|next(?: step| page)?|review(?: (?:my |your )?application)?))\s*(?:[▶►›»→❯]+)?\s*$"
SUBMIT_ACTION = r"^\s*(?:submit(?: (?:your |my )?application)?(?: now)?|send (?:your |my )?application)\s*(?:[▶►›»→❯]+)?\s*$"


def find(page, pattern, timeout=8, roles=("button", "link"), match_text=True, include_disabled=False):
    """Find first visible element whose accessible name / text matches regex, in the page AND all iframes
    (extension panels are often iframes / shadow DOM; Playwright pierces open shadow DOM)."""
    rx = re.compile(pattern, re.I)
    end = time.time() + timeout
    while True:
        for fr in page.frames:
            try:
                cands = [fr.get_by_role(r, name=rx) for r in roles]
                if match_text:
                    cands.append(fr.get_by_text(rx))
                for loc in cands:
                    for i in range(loc.count()):
                        el = loc.nth(i)
                        if el.is_visible() and (include_disabled or not _disabled_for_action(el)):
                            return el
            except Exception:
                pass
            # Some ATS pages render a visible, clickable control without an ARIA
            # role or accessible name. Check the rendered label of common control
            # elements as a fallback; keep normal Playwright actionability checks.
            try:
                controls = fr.locator(
                    'button, input[type="button"], input[type="submit"], '
                    'input[type="reset"], a[href], [role="button"], [role="link"], '
                    '[role="menuitem"], [onclick], summary')
                visible = controls.evaluate_all("""els => els.map((e, i) => ({i,
                    visible: !!(e.getClientRects().length) && getComputedStyle(e).visibility !== 'hidden',
                    disabled: !!e.disabled || e.getAttribute('aria-disabled') === 'true',
                    names: [e.getAttribute('aria-label'), e.getAttribute('title'),
                        e.tagName === 'INPUT' ? e.value : '', e.innerText].filter(Boolean)
                        .map(label => label.replace(/\\s+/g,' ').trim())
                })).filter(x => x.visible && !x.disabled)""")
                for item in visible:
                    if any(rx.search(label) for label in item['names']):
                        return controls.nth(item['i'])
            except Exception:
                pass
        if time.time() >= end:
            return None
        time.sleep(0.5)


def _disabled_for_action(locator):
    try:
        return (locator.is_disabled() or
                locator.get_attribute("aria-disabled") == "true")
    except Exception:
        return False


def _visible_action_labels(page, limit=12):
    labels = []
    selector = ('button, input[type="button"], input[type="submit"], a[href], '
                '[role="button"], [role="link"], [role="menuitem"], [onclick]')
    for frame in page.frames:
        try:
            controls = frame.locator(selector)
            visible = controls.evaluate_all("""els => els.filter(e =>
                !!(e.getClientRects().length) && getComputedStyle(e).visibility !== 'hidden'
            ).map(e => (e.getAttribute('aria-label') || e.getAttribute('title') || e.value ||
                e.innerText || e.textContent || '').replace(/\\s+/g,' ').trim())""")
            for label in visible:
                if label and label not in labels:
                    labels.append(label[:100])
                    if len(labels) >= limit:
                        return labels
        except Exception:
            continue
    return labels


def click(page, pattern, timeout=8, label=None):
    el = find(page, pattern, timeout)
    if not el:
        print(f"    click target not found: {label or pattern}; visible controls: "
              f"{_visible_action_labels(page)}", flush=True)
        return False
    try:
        el.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        pass
    clear_jobright_intercept(page)
    try:
        el.click(timeout=5000)
    except Exception as first_error:
        # Retry only after clearing Jobright's known injected shield. A generic
        # force click can silently bypass an employer modal or confirmation.
        clear_jobright_intercept(page)
        try:
            el.click(timeout=5000)
        except Exception as retry_error:
            # Text matching can identify a nested span inside a custom button.
            # Escalate only to its nearest explicit interactive ancestor and
            # still use Playwright's normal visibility/hit-target checks.
            try:
                ancestor = el.locator(
                    'xpath=ancestor-or-self::*[self::button or self::a or '
                    '@role="button" or @role="link" or @role="menuitem" or @onclick][1]')
                if ancestor.count() and ancestor.is_visible() and not _disabled_for_action(ancestor):
                    ancestor.click(timeout=5000)
                else:
                    raise retry_error
            except Exception as ancestor_error:
                print(f"    click failed: {label or pattern}; "
                      f"first={type(first_error).__name__}: {first_error}; "
                      f"retry={type(retry_error).__name__}: {retry_error}; "
                      f"ancestor={type(ancestor_error).__name__}: {ancestor_error}; "
                      f"visible controls: {_visible_action_labels(page)}", flush=True)
                raise
    print(f"    clicked: {label or pattern}")
    return True


def check_all_checkboxes(page):
    n = 0
    for fr in page.frames:
        try:
            boxes = fr.get_by_role("checkbox")
            for i in range(boxes.count()):
                b = boxes.nth(i)
                if b.is_visible() and not b.is_checked():
                    b.check(force=True, timeout=2000)
                    n += 1
        except Exception:
            pass
    print(f"    checkboxes ticked: {n}")


def has_text(page, pattern, timeout=1):
    return find(page, pattern, timeout, roles=()) is not None


# ============================ FLOW STEPS ======================================
def jobright_resume_selector(tab, timeout=0):
    """Find Jobright's resume dropdown in the extension iframe or page."""
    deadline = time.monotonic() + timeout
    while True:
        for frame in tab.frames:
            try:
                selector = frame.locator(".ant-select-selector:visible").filter(
                    has_text="Your resume")
                if not selector.count() and RESUME_PREFIX:
                    selector = frame.locator(".ant-select-selector:visible").filter(
                        has_text=re.compile(re.escape(RESUME_PREFIX) + r".*SkillBank", re.I))
                    if selector.count() != 1:
                        continue
                if selector.count() and selector.first.is_visible():
                    return frame, selector.first
            except Exception:
                continue
        if time.monotonic() >= deadline:
            return None, None
        tab.wait_for_timeout(250)


def select_base_resume(tab, job):
    """Pick and verify a named resume in Jobright's resume editor."""
    # The editor often opens as a background tab with a zero-sized viewport.
    # Bring it forward before interacting with the resume selector.
    tab.bring_to_front()
    tab.wait_for_timeout(250)
    title = job["title"]
    track = next((name for pattern, name in RESUME_RULES if re.search(pattern, title, re.I)), None)
    if track is None:
        track = "DataScience" if job["section"].startswith("Data Science") else "SDE"
    if not RESUME_PREFIX:
        raise RuntimeError("Set resume_prefix in candidate.json to match your Jobright resume names")
    filename = f"{RESUME_PREFIX}{track}_SkillBank"
    # A completed editor and a base-resume picker are alternative states.
    # CoStar and Starkey rendered the completed editor during this wait.
    deadline = time.monotonic() + 45
    while True:
        frame, selector = jobright_resume_selector(tab)
        if selector is not None:
            break
        if tailored_resume_ready(tab, job):
            return False
        if time.monotonic() >= deadline:
            break
        tab.wait_for_timeout(350)
    if selector is None:
        raise TimeoutError("Jobright resume selector did not appear in any frame")
    if filename not in selector.inner_text():
        option = frame.locator(".ant-select-item-option:visible").filter(has_text=filename)
        if not option.count() or not option.first.is_visible():
            selector.click(timeout=5000)
            option.wait_for(state="visible", timeout=10000)
        option.first.click(timeout=5000)
    # Locators are lazy: `selector` may still be filtered on the "Your resume"
    # placeholder, which disappears once a resume is chosen. Query again.
    frame.locator(".ant-select-selector:visible").filter(has_text=filename).first.wait_for(
        state="visible", timeout=30000)
    print(f"    Selected base resume: {filename}")
    return True


def tailored_resume_ready(tab, job):
    """Recognize Jobright's completed, job-specific tailored-resume handoff."""
    if not find(tab, r"continue to autofill", timeout=0,
                roles=(), match_text=True):
        return False
    chunks = []
    for frame in tab.frames:
        try:
            chunks.append(frame.locator("body").inner_text(timeout=1500))
        except Exception:
            continue
    try:
        chunks.append(tab.title())
    except Exception:
        pass
    text = " ".join(chunks)
    words = [word for word in re.findall(r"[a-z0-9]+", job["title"].casefold())
             if len(word) > 3 and word not in {"intern", "internship", "summer", "fall", "spring"}]
    if not words:
        return False
    normalized_text = re.sub(r"[^a-z0-9]+", " ", text.casefold())
    matched = sum(bool(re.search(rf"\b{re.escape(word)}\b", normalized_text))
                  for word in words)
    return matched >= min(2, len(words))


JOBRIGHT_EDITOR_RE = r"add a new job for this page|job details are ready to review"


def jobright_editor_open(tab):
    if has_text(tab, JOBRIGHT_EDITOR_RE, timeout=0):
        return True
    # The extension sometimes puts this editor in an isolated shadow frame;
    # its Save button is visible to Playwright while the frame text is not.
    save_button = find(tab, r"^\s*save\s*$", timeout=0,
                       roles=("button",), match_text=False)
    if not save_button:
        return False
    try:
        panel_text = save_button.evaluate(
            "e => (e.parentElement?.parentElement?.innerText || '') + ' ' + "
            "(e.getRootNode()?.host?.innerText || '')")
        return bool(re.search(JOBRIGHT_EDITOR_RE, panel_text, re.I))
    except Exception:
        return False


def dismiss_jobright_survey(tab):
    """Close Jobright's optional survey modal when it blocks the resume handoff."""
    for frame in tab.frames:
        try:
            survey = frame.locator(".ant-modal-wrap:visible").filter(
                has_text=re.compile(r"make turbo even better|take 2 minutes to share your thoughts", re.I))
            if not survey.count():
                continue
            close_button = survey.get_by_role("button", name=re.compile(r"^close$", re.I))
            if close_button.count() and close_button.first.is_visible():
                close_button.first.click(timeout=3000)
                tab.wait_for_timeout(250)
                print("    Dismissed optional Jobright survey modal")
                return True
        except Exception:
            continue
    return False


def save_jobright_editor(tab, timeout=12):
    """Save Jobright's parsed listing editor when its review panel is open."""
    save_button = find(tab, r"^\s*save\s*$", timeout=timeout,
                       roles=("button",), match_text=False)
    if not save_button or not jobright_editor_open(tab):
        return False
    try:
        save_button.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass
    clear_jobright_intercept(tab)
    save_button.click(timeout=10000)
    print("    clicked: Save Jobright listing", flush=True)
    tab.wait_for_timeout(600)
    return True


def refresh_jobright(page):
    """Finish Jobright's downloaded update before using this application page."""
    for frame in list(page.frames):
        if frame.is_detached():
            continue
        button = frame.locator('button.jobright-version-modal-primary:visible').filter(
            has_text=re.compile(r'^\s*Refresh Autofill\s*$', re.I))
        if not button.count():
            continue
        try:
            with page.expect_navigation(wait_until='domcontentloaded', timeout=8000):
                button.first.click(timeout=4000)
        except Exception:
            if not frame.is_detached() and button.count():
                raise
            page.wait_for_load_state('domcontentloaded', timeout=10000)
        print('    Clicked Jobright Refresh Autofill; rechecking the reloaded page', flush=True)
        return True
    return False


def jobright_generate_button(tab):
    """Make the add/save/retry path explicit before giving up on Jobright."""
    deadline = time.monotonic() + 12
    last_action = None
    retried_analysis = False
    refreshed = False
    while time.monotonic() < deadline:
        if refresh_jobright(tab):
            last_action = None
            deadline = time.monotonic() + 12
            if refreshed:
                raise RuntimeError('Jobright repeatedly requested a refresh during resume preparation')
            refreshed = True
        if has_text(tab, r'^failed to analyze job$', timeout=0):
            if retried_analysis:
                print("    Jobright analysis failed again after Back and retry")
                return None
            panel = tab.locator('#jobright-helper-root, #jobright-helper-id')
            back = panel.get_by_role('button', name=re.compile(r'^back$', re.I))
            if not back.count():
                return None
            back.first.click(timeout=4000)
            print("    Clicked Back on Jobright analysis failure")
            retried_analysis = True
            tab.get_by_text(re.compile(r'^failed to analyze job$', re.I)).first.wait_for(
                state='hidden', timeout=4000)
            last_action = None
            deadline = time.monotonic() + 15
            continue
        if jobright_editor_open(tab):
            if last_action != 'save':
                if not save_jobright_editor(tab, timeout=3):
                    return None
                last_action = 'save'
                deadline = time.monotonic() + 45
        else:
            add = find(tab, r'^\s*\+?\s*add this job(?: in one click)?\s*$', timeout=0,
                       roles=('button','link'), match_text=False)
            prompt = has_text(tab, r'^add this job first$', timeout=0)
            generate = find(tab, r'generate custom resume', timeout=0, match_text=True)
            if generate and not prompt:
                return generate
            if add and last_action != 'add':
                add.click(timeout=4000)
                print("    clicked: Add This Job")
                last_action = 'add'
                deadline = time.monotonic() + 35
        tab.wait_for_timeout(350)
    return None


def jobright_resume_flow(tab, job):
    """Generate a resume and return the tab running the resume flow."""
    existing_pages = set(tab.context.pages)
    click(tab, r"^\s*(decline all|reject all|reject optional cookies)\s*$", timeout=2)
    generate = jobright_generate_button(tab)
    if not generate:
        # If analysis failed, one Back-and-retry pass is handled by
        # jobright_generate_button. Never continue toward Submit without a
        # completed Jobright resume.
        if not any(frame.locator('#jobright-helper-root, #jobright-helper-id').count()
                   for frame in tab.frames if not frame.is_detached()):
            print("    No Jobright panel on this page. Check that the extension is installed, enabled and "
                  "signed in inside the bot's Chrome profile (python apply_bot.py setup).")
        snap(tab, "no_generate_custom_resume")
        return None
    generate.click(timeout=12000)
    print("    clicked: Generate Custom Resume", flush=True)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        resume_tab = next((page for page in tab.context.pages if page not in existing_pages
                           and page.url.startswith("https://jobright.ai/jobs/info/")), None)
        if resume_tab:
            tab = resume_tab
            break
        if has_text(tab, r"^add this job first$", timeout=0) or jobright_resume_selector(tab)[1] is not None:
            break
        tab.wait_for_timeout(250)
    # The extension can render its Add This Job prompt after the first
    # Generate click. Catch that delayed state here, save the listing, then
    # reopen Generate Custom Resume before looking for the resume selector.
    delayed_add_prompt = find(tab, r"^\s*\+?\s*add this job(?: in one click)?\s*$", timeout=0,
                              roles=("button", "link"), match_text=False)
    if delayed_add_prompt:
        print("    Jobright requested Add This Job after opening Generate", flush=True)
        delayed_add_prompt.click(timeout=4000)
        print("    clicked: Add This Job")
        generate = jobright_generate_button(tab)
        if not generate:
            snap(tab, "jobright_add_job_not_ready")
            return None
        existing_pages = set(tab.context.pages)
        generate.click(timeout=12000)
        print("    clicked: Generate Custom Resume after adding job", flush=True)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            resume_tab = next((page for page in tab.context.pages if page not in existing_pages
                               and page.url.startswith("https://jobright.ai/jobs/info/")), None)
            if resume_tab:
                tab = resume_tab
                break
            tab.wait_for_timeout(250)
    tab.bring_to_front()
    if jobright_resume_selector(tab)[1] is None and not tailored_resume_ready(tab, job):
        action = find(tab, r"^fix my resume now$", timeout=4)
        if action:
            action.click(timeout=5000)

    # Jobright may return directly to a previously generated, job-specific
    # resume. In that state the base-resume selector is intentionally absent;
    # the caller should click Continue to Autofill instead of timing out.
    if tailored_resume_ready(tab, job):
        print("    Jobright has this job's tailored resume ready for Autofill", flush=True)
        return tab

    try:
        if not select_base_resume(tab, job):
            print("    Jobright finished rendering the tailored resume during selection", flush=True)
            return tab
    except Exception as error:
        print(f"    Base resume selection failed: {str(error).splitlines()[0]}")
        snap(tab, "base_resume_selection_failed")
        return None
    if not click(tab, r"improve my resume for this job", timeout=10):
        snap(tab, "jobright_improve_missing")
        return None

    time.sleep(2)
    check_all_checkboxes(tab)
    if not click(tab, r"generate my new resume", timeout=10):
        snap(tab, "jobright_resume_generation_missing")
        return None
    return tab


ACCOUNT_EMAIL = (
    'input[type="email"], input[autocomplete="email"], input[data-automation-id="email"], '
    'input[name*=mail i], input[autocomplete="username"], input[autocomplete="username email"]'
)
ACCOUNT_CREATE = re.compile(r'^\s*(?:create (?:an? )?account|sign up|register)(?:\s*[\u25b6\u25ba\u203a\u00bb\u2192]+)?\s*$', re.I)
ACCOUNT_SIGN_IN = re.compile(r'^\s*(?:sign in|log in)(?:\s*[\u25b6\u25ba\u203a\u00bb\u2192]+)?\s*$', re.I)
ACCOUNT_PANEL_SIGN_IN = re.compile(r'^\s*sign in(?:\s*&\s*autofill)?\s*[\u25b6\u25ba\u203a\u00bb\u2192]*\s*$', re.I)
ACCOUNT_PANEL_CREATE = re.compile(r'^\s*(?:create account|account creation\s*&\s*autofill)\s*[\u25b6\u25ba\u203a\u00bb\u2192]*\s*$', re.I)
ACCOUNT_CONSENT = re.compile(
    r'i (?:have (?:read|reviewed)|accept|agree|consent|acknowledge)|'
    r'by (?:creating (?:an? |this )?account|clicking).{0,200}(?:agree|terms|consent)', re.I | re.S)


def _account_feedback(frame, form):
    # Check for an explicit result on the employer portal. Text from the
    # extension dashboard ("Completed 100%") only describes field completion.
    if frame.is_detached():
        return 'account_advanced'
    verification = frame.get_by_text(re.compile(
        r'(?:check your (?:email|inbox).{0,100}(?:verify|activate|confirm)|'
        r'(?:verification|activation) (?:link|email) (?:was|has been) sent|'
        r'please (?:verify|activate) your (?:email address|account))', re.I))
    if any(x.is_visible() for x in verification.all()):
        return 'email_verification_required'
    errors = frame.locator('[role="alert"]:visible, [data-automation-id*="error" i]:visible')
    for msg in errors.all_text_contents():
        if re.search(r'already (?:exists|registered|in use)|account (?:already )?exists', msg, re.I):
            return 'existing_account'
        if re.search(r'incorrect|invalid|wrong|locked|password|enter (?:an? |your )?email|required', msg, re.I):
            return 'account_signin_required'
    if not form.locator('input[type=password]:visible').count():
        return 'account_advanced'
    return None


def account_step(ctx, page, password, retry_login=False):
    """Operate on the active employer credential form and verify its transition."""
    for frame in list(page.frames):
        if frame.is_detached():
            continue
        if frame.url.startswith('chrome-extension:'):
            continue
        if not frame.locator('input[type=password]:visible').count():
            continue
        forms = frame.locator('form:visible').filter(has=frame.locator('input[type=password]:visible'))
        if forms.count() == 1:
            form = forms.first
        elif not forms.count() and frame.locator('input[type=password]:visible').count() <= 2:
            dialogs = frame.get_by_role('dialog').filter(has=frame.locator('input[type=password]:visible'))
            if dialogs.count() > 1:
                return 'account_signin_required'
            form = dialogs.first if dialogs.count() else frame.locator('body')
        else:
            print('    Multiple visible credential forms; cannot identify the active account action.')
            return 'account_signin_required'

        # A Workday header "Sign In" and a form footer "Already have an
        # account?" are present even while registering. Only select the
        # control associated with the visible employer credential form.
        workday = form.get_attribute('data-automation-id') == 'signInFormo'
        fields = form.locator('input[type=password]:visible')
        registering = fields.count() > 1 or fields.first.get_attribute('autocomplete') == 'new-password'
        if registering and workday and retry_login:
            switch = frame.locator('[data-automation-id="signInLink"]:visible')
            if switch.count() == 1:
                switch.click(timeout=5000)
                print("    Returning applicant: switched to the employer Sign In form")
                return 'account_advanced'
        if re.search(r'reset (?:your )?password|change (?:your )?password', page.title(), re.I):
            return 'account_signin_required'
        if not registering and not form.get_by_role('button', name=ACCOUNT_SIGN_IN).count():
            registering = form.get_by_role('button', name=ACCOUNT_CREATE).count() == 1

        # The extension can precheck these checkboxes. Its choice is not a
        # record that the applicant reviewed that employer's account terms.
        if registering and (form.locator('[data-automation-id="createAccountCheckbox"]').count()
                            or form.get_by_role('checkbox', name=ACCOUNT_CONSENT).count()
                            or ACCOUNT_CONSENT.search(form.inner_text())):
            print('    Employer account creation requires an explicit acknowledgment.')
            return 'consent_required'

        email = form.locator(ACCOUNT_EMAIL).filter(visible=True)
        if email.count() != 1 or not password:
            print('    Credential form is missing an unambiguous email field or a supplied password.')
            return 'account_signin_required'
        try:
            if email.input_value().strip().casefold() != EMAIL.casefold():
                email.fill(EMAIL, timeout=3000)
            if email.input_value().strip().casefold() != EMAIL.casefold():
                return 'account_signin_required'
            for field in fields.all():
                if field.input_value() != password:
                    field.fill(password, timeout=3000)
                if field.input_value() != password:
                    return 'account_signin_required'
        except Exception:
            print('    Employer credential field could not be filled.')
            return 'account_signin_required'

        label = ACCOUNT_CREATE if registering else ACCOUNT_SIGN_IN
        action_name = 'Create Account' if registering else 'Sign In'
        # Workday renders a role=button click_filter wrapper; the native
        # submit inside it has aria-hidden=true and tabindex=-2. Prefer the
        # Jobright dashboard action when visible, then the employer wrapper.
        actions = []
        for pane in page.frames:
            root = pane.locator('#jobright-helper-root, #jobright-helper-id, .job-profile-completion-section')
            for btn in root.get_by_role('button', name=ACCOUNT_PANEL_CREATE if registering else ACCOUNT_PANEL_SIGN_IN).all():
                actions.append(btn)
        if workday:
            actions.extend(form.locator('[data-automation-id="click_filter"]:visible').all())
        actions.extend(form.get_by_role('button', name=label).all())
        clicked = False
        for button in actions:
            try:
                if not button.is_visible() or not button.is_enabled():
                    continue
                clear_jobright_intercept(page)
                button.click(timeout=3500)
                clicked = True
                break
            except Exception:
                # A navigation can detach a clicked element. Inspect the
                # form before issuing another action to avoid a double submit.
                result = _account_feedback(frame, form)
                if result:
                    return 'account_signin_required' if result == 'existing_account' else result
        if not clicked:
            print(f'    No actionable {action_name} control on the active credential form.')
            return 'account_signin_required'
        print(f'    Clicked {action_name} on the active credential form.', flush=True)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = _account_feedback(frame, form)
            if result == 'existing_account':
                if registering and workday:
                    switch = frame.locator('[data-automation-id="signInLink"]:visible')
                    if switch.count() == 1 and switch.is_enabled():
                        switch.click(timeout=3500)
                        frame.locator('[data-automation-id="signInSubmitButton"]').wait_for(
                            state='attached', timeout=5000)
                        return 'account_advanced'
                return 'account_signin_required'
            if result:
                return result
            page.wait_for_timeout(250)
        print(f'    {action_name} was clicked but the employer still shows the credential form.')
        return 'account_signin_required'
    return None


def complete_email_verification(ctx, page):
    """Complete a fresh employer sign-in challenge using a known sender."""
    location = urlsplit(page.url)
    if location.hostname == 'careers.withwaymo.com':
        field = page.get_by_role('textbox', name='Please enter your validation code:', exact=True)
        if field.count() and field.is_visible():
            mail = ctx.new_page()
            try:
                query = quote('from:waymo.mail.clinchtalent.com subject:"Candidate Verification" newer_than:1h')
                mail.goto('https://mail.google.com/mail/u/0/#search/' + query,
                          wait_until='domcontentloaded', timeout=20000)
                mail.wait_for_timeout(4000)
                if EMAIL.lower() not in mail.title().lower():
                    return False
                rows = mail.locator('tr.zA').filter(has_text='Candidate Verification')
                if rows.count() != 1:
                    return False
                rows.first.click(timeout=8000)
                mail.wait_for_timeout(1000)
                code = re.search(r'Waymo careers website\.\s*([A-Z0-9]{5,8})\b', mail.locator('body').inner_text())
                if not code:
                    return False
                page.bring_to_front()
                field.fill(code[1])
                page.get_by_role('button', name='Verify', exact=True).click(timeout=8000)
                field.wait_for(state='hidden', timeout=15000)
                return True
            finally:
                mail.close()
    oracle_frame = None
    for frame in page.frames:
        try:
            if frame.locator('input[id^="pin-code-"]:visible').count() == 6:
                oracle_frame = frame
                break
        except Exception:
            continue
    oracle_frame_host = urlsplit(oracle_frame.url).hostname if oracle_frame else None
    sender = OTP_SENDERS.get(location.hostname) or OTP_SENDERS.get(oracle_frame_host)
    oracle_text = ""
    if oracle_frame:
        try:
            oracle_text = oracle_frame.locator('body').inner_text(timeout=1500)
        except Exception:
            pass
    oracle_hcm = bool(oracle_frame and re.search(
        r"verify it.s you|verification code|one-time pass code", oracle_text, re.I))
    if oracle_hcm and not sender:
        return False
    oracle = bool(sender and ("/apply/email" in location.path or oracle_hcm))
    qualcomm = location.hostname == "careers.qualcomm.com" and location.path == "/careers/apply"
    if not oracle and not qualcomm:
        return None

    if oracle:
        subject = "Confirm your identity"
        code_pattern = r"one-time pass code\s*:\s*(\d{6})\b"
        otp_page = oracle_frame or page
        email_input = otp_page.locator('input[name="primary-email"][type="email"]:visible')
        fields = otp_page.locator('input[id^="pin-code-"]:visible')
        request_button, verify_button = r"^next$", r"^verify$"
    else:
        if not has_text(page, r"^check your email$|^sign in$", timeout=0):
            return None
        sender = "confirm@eightfold.ai"
        subject = "Verify your email"
        code_pattern = r"complete the verification process:\s*(\d{6})\b"
        email_input = page.locator('input[type="email"][name="email"]:visible')
        fields = page.locator('input[type="text"][autocomplete="off"]:visible')
        request_button, verify_button = r"^continue$", r"^submit$"

    requested_at = int(time.time())
    if email_input.count() == 1:
        if not email_input.input_value():
            email_input.fill(EMAIL)
        if email_input.input_value().strip().lower() != EMAIL.lower():
            return False
        if not click(page, request_button, timeout=5, label="Request employer verification"):
            return False
    else:
        requested_at -= 180

    try:
        fields.first.wait_for(state="visible", timeout=10000)
    except Exception:
        return True if oracle and "/apply/email" not in urlsplit(page.url).path else False
    if fields.count() != 6:
        return False

    query_text = f'to:{EMAIL} subject:"{subject}" after:{requested_at}'
    if sender:
        query_text = f'from:{sender} ' + query_text
    query = quote(query_text)
    mail = ctx.new_page()
    try:
        mail.goto(f"https://mail.google.com/mail/u/0/#search/{query}", wait_until="domcontentloaded", timeout=15000)
        deadline = time.monotonic() + 60
        code = None
        while time.monotonic() < deadline:
            if EMAIL.lower() in mail.title().lower():
                messages = mail.locator("tr.zA").filter(has_text=re.compile(re.escape(subject), re.I))
                matches = re.findall(code_pattern, "\n".join(messages.all_text_contents()), re.I)
                if not matches and messages.count() == 1:
                    messages.first.click(timeout=5000)
                    mail.wait_for_timeout(500)
                    matches = re.findall(code_pattern, mail.locator('body').inner_text(), re.I)
                if matches:
                    if len(set(matches)) != 1:
                        return False
                    code = matches[0]
                    break
            mail.wait_for_timeout(3000)
            mail.reload(wait_until="domcontentloaded", timeout=15000)
        if not code:
            return False
        page.bring_to_front()
        if oracle:
            for index, digit in enumerate(code, 1):
                otp_page.locator(f"#pin-code-{index}").fill(digit)
        else:
            fields.first.click(timeout=5000)
            page.keyboard.type(code, delay=90)
        if fields.count() and not click(page, verify_button, timeout=5, label="Verify employer email code"):
            return False
        fields.first.wait_for(state="hidden", timeout=15000)
        print("    Employer email verification completed")
        return True
    except Exception:
        return False
    finally:
        mail.close()


def ukg_google_sign_in(ctx, page):
    """Use the existing Google session on the UKG candidate login screen."""
    location = urlsplit(page.url)
    if location.hostname not in {"signin-us.ultipro.com", "signin-ca.ultipro.com", "signin-ca.ultipro.ca"} or location.path != "/u/login":
        return None
    existing_pages = set(ctx.pages)
    control = find(page, r"^continue with google$", timeout=4, match_text=False)
    if control is None:
        return None
    control.click(timeout=8000)
    print("    Started UKG Google sign-in")
    selected_account = False
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        candidates = [page] + [tab for tab in ctx.pages if tab not in existing_pages]
        for tab in candidates:
            if tab.is_closed():
                continue
            destination = urlsplit(tab.url)
            host = destination.hostname or ""
            if host.startswith("recruiting") and host.endswith((".ultipro.com", ".ultipro.ca")):
                if "/noaccess" in destination.path.casefold() or has_text(tab, r"^permission denied$", timeout=0):
                    print("    UKG denied access after Google sign-in")
                    return False
                print("    Google sign-in returned to the UKG employer portal")
                return tab
            if host != "accounts.google.com" or selected_account:
                continue
            account = tab.locator("[data-identifier]").filter(has_text=re.compile(re.escape(EMAIL), re.I))
            match = next((entry for entry in account.all() if entry.is_visible() and
                          entry.get_attribute("data-identifier").casefold() == EMAIL.casefold()), None)
            if match is not None:
                match.click(timeout=5000)
                selected_account = True
                print("    Selected the existing Google account")
        live_tab = next((tab for tab in candidates if not tab.is_closed()), None)
        if live_tab is None:
            break
        live_tab.wait_for_timeout(500)
    print("    Google sign-in needs attention in the open browser tab")
    return False


def form_errors(page):
    """Return visible validation messages without recording candidate values."""
    messages = []
    for frame in page.frames:
        try:
            errors = frame.locator('[role=alert]:visible, [aria-invalid=true]:visible')
            for el in errors.all()[:20]:
                message = el.get_attribute('aria-label') or el.inner_text() or el.get_attribute('name')
                if not message:
                    message = el.evaluate("e => Array.from(e.labels || []).map(l => l.textContent.trim()).join(' ') || (e.getAttribute('aria-labelledby') || '').split(/\\s+/).map(id => document.getElementById(id)?.textContent || '').join(' ')")
                if message and message.strip():
                    messages.append(message.strip()[:250])
        except Exception:
            continue
    return list(dict.fromkeys(messages))


def missing_required_fields(page):
    """List visible, unanswered required controls so blank autofill cannot pass."""
    missing = []
    radio_checked = {}
    for frame in page.frames:
        try:
            radio_checked.update(frame.locator('input[type=radio]:visible').evaluate_all(
                "els => Object.fromEntries([...new Set(els.map(e => e.name).filter(Boolean))].map(n => [n, els.some(e => e.name === n && e.checked)]))"))
        except Exception:
            pass
        try:
            fields = frame.locator(
                'input:visible[required],select:visible[required],textarea:visible[required],'
                'input:visible[aria-required="true"],select:visible[aria-required="true"],'
                'textarea:visible[aria-required="true"]')
            for field in fields.all()[:60]:
                try:
                    kind = (field.get_attribute('type') or '').lower()
                    name = field.get_attribute('name') or ''
                    if kind == 'file':
                        continue  # Resume attachment is checked separately at Submit.
                    if kind == 'radio' and name and radio_checked.get(name):
                        continue
                    # Greenhouse repeats required on every option in a
                    # multi-choice fieldset, including mutually exclusive dates.
                    if kind == 'checkbox' and name.endswith('[]') and field.evaluate("""e => {
                        const group = e.closest('fieldset[aria-required="true"]');
                        return group && Array.from(group.querySelectorAll('input[type=checkbox]'))
                            .some(x => x.name === e.name && x.checked);
                    }"""):
                        continue
                    value = field.evaluate(
                        "e => (e.type === 'checkbox' || e.type === 'radio') ? e.checked : e.value")
                    if value is not True and not str(value or '').strip():
                        # Greenhouse uses react-select comboboxes whose hidden
                        # input value stays empty even after a real option has
                        # been selected. Read the rendered value container
                        # before reporting the field as missing; otherwise we
                        # retry Jobright Autofill and its completion dashboard
                        # can intercept the retry click despite the form being
                        # complete.
                        selected = field.evaluate("""e => {
                          if (e.getAttribute('role') !== 'combobox' &&
                              !e.classList.contains('select__input')) return '';
                          const box = e.closest('.select__control')?.querySelector('.select__value-container');
                          return box?.querySelector('.select__single-value,.select__multi-value')?.textContent?.trim() || '';
                        }""")
                        if selected:
                            continue
                        label = field.evaluate(
                            "e => e.getAttribute('aria-label') || Array.from(e.labels || []).map(l => l.textContent.trim()).join(' ') || "
                            "(e.getAttribute('aria-labelledby') || '').split(/\\s+/).map(id => "
                            "document.getElementById(id)?.textContent || '').join(' ').trim()")
                        label = label or name or field.get_attribute('placeholder')
                        missing.append((label or 'Required field').strip()[:180])
                except Exception:
                    continue
        except Exception:
            continue
    return list(dict.fromkeys(missing))


def required_consent_missing(page):
    """Do not accept legal/privacy statements for the applicant."""
    patterns = (
        r"terms and conditions|terms of use",
        r"privacy notice|privacy policy|privacy terms|recruitment privacy|data processing consent",
        r"background check|fingerprint",
    )
    for frame in page.frames:
        for pattern in patterns:
            try:
                boxes = frame.get_by_role("checkbox", name=re.compile(pattern, re.I))
                for box in boxes.all():
                    try:
                        required = (box.get_attribute("required") is not None or
                                    box.get_attribute("aria-required") == "true")
                        if required and not box.is_checked():
                            return True
                    except Exception:
                        continue
            except Exception:
                continue
    return False


def application_outcome(page):
    # Read both accessible content and rendered text. Some portals (notably
    # Ashby) expose confirmation in a dialog's accessible label only.
    snapshots = []
    for frame in page.frames:
        if re.search(r'hcaptcha|recaptcha', frame.url):
            continue
        try:
            snapshots.append(frame.locator('body').aria_snapshot(timeout=5000))
            snapshots.append(frame.locator('body').inner_text(timeout=3000))
        except Exception:
            if frame == page.main_frame:
                raise
            # Extension/analytics frames can detach during navigation.
    content = '\n'.join(part for part in snapshots if isinstance(part, str))
    if re.search(r'already received your application|application is on file', content, re.I):
        return 'already_applied'
    if re.search(
            r'close application submitted dialog|application (?:has been|was) (?:successfully )?submitted\b|'
            r'application submitted(?: successfully)?[ \t]*[.!\"]*[ \t]*$|'
            r'application .*submitted successfully|thank you for (?:your application|applying|submitting)|'
            r'we (?:have )?received your application|you have successfully applied', content, re.I | re.M):
        return 'applied'
    if re.search(r'We are sorry\s*,?\s*but something went wrong', content, re.I):
        return 'portal_error'
    for frame in page.frames:
        if re.search(r'hcaptcha|recaptcha', frame.url):
            try:
                if frame.frame_element().is_visible():
                    frame_text = frame.locator('body').inner_text()
                    if (re.search(r'please click|select all|verify you are|please try again|i[’\']?m not a robot',
                                  frame_text, re.I)
                            or re.search(r'please (?:complete|solve) (?:the )?(?:captcha|recaptcha)', content, re.I)):
                        return 'captcha_required'
            except Exception:
                pass
    return None


def claims_applied_on_open_form(page, outcome):
    """Confirmation wording beside a live Submit button is page copy, not a receipt."""
    return outcome == 'applied' and find(
        page, SUBMIT_ACTION, timeout=0, roles=("button",), match_text=False) is not None


def complete_ukg_profile(page):
    if '/AuthCode/Register' not in page.url:
        return False
    for label, value in [('First name', FIRST_NAME), ('Last name', LAST_NAME),
                         ('Phone number', PHONE)]:
        if not value:
            continue
        field = page.get_by_role('textbox', name=label, exact=True)
        if field.count():
            field.fill(value)
    consent = page.get_by_role('checkbox')
    if consent.count() > 1:
        return False
    # UKG's custom element exposes checked="true" but an empty aria-checked.
    # Playwright.check() otherwise clicks successfully and then reports failure.
    if consent.count() == 0:
        pass
    else:
        return False
    page.get_by_role('button', name='Create account', exact=True).click(timeout=8000)
    page.wait_for_timeout(3000)
    return '/AuthCode/Register' not in page.url


def set_internship_start(field, requested):
    """Use the employer's date picker when its displayed input is read-only."""
    display = f'{requested:%B} {requested.day}, {requested.year}'
    accepted = {display, requested.isoformat(), requested.strftime('%m/%d/%Y')}
    if field.input_value().strip() in accepted:
        return
    if field.get_attribute('readonly') is None:
        value = requested.isoformat() if field.get_attribute('type') == 'date' else display
        field.fill(value, timeout=2000)
        field.press('Tab', timeout=1500)
    else:
        # Tesla's read-only input uses an adjacent calendar. Adjacent-month
        # days can have the same numeral in the grid as the requested day.
        group = field.locator('..')
        picker = group.locator('.tds-date-picker')
        if picker.count() != 1:
            print('    Start date uses an unrecognized read-only widget')
            return
        if not picker.is_visible() or group.locator('.tds-tooltip--closed').count():
            group.locator('button:has(svg.tds-icon-calendar)').click(timeout=2000)
        heading = picker.locator('.tds-date-picker-month label')
        for _ in range(25):
            shown = datetime.strptime(heading.inner_text(timeout=1500).strip(), '%B %Y').date()
            delta = (requested.year - shown.year) * 12 + requested.month - shown.month
            if delta == 0:
                day = picker.locator('.tds-day:not(.tds-day--not-this-month)').filter(
                    has_text=re.compile(rf'^\s*{requested.day}\s*$'))
                day.click(timeout=2000)
                break
            year, month = divmod(shown.year * 12 + shown.month - 1 + (1 if delta > 0 else -1), 12)
            label = date(year, month + 1, 1).strftime('%B %Y')
            picker.locator('.tds-date-picker-month').get_by_role(
                'button', name=label, exact=True).click(timeout=2000)
            picker.get_by_text(label, exact=True).wait_for(state='visible', timeout=2000)
    if field.input_value().strip() in accepted:
        print('    Verified confirmed internship start date')
    else:
        print('    Employer did not retain the confirmed internship start date')


def set_tesla_availability(page, facts):
    if urlsplit(page.url).hostname not in {'tesla.com', 'www.tesla.com'}:
        return
    if not re.search(r'summer\s+2027', page.title(), re.I):
        return
    months = facts.get('tesla_summer_2027_duration_months')
    full_time = facts.get('tesla_summer_2027_full_time')
    fields = {}
    if isinstance(months, int) and 1 <= months <= 7:
        fields['job.jobInternshipDuration'] = {1: '1_month', 7: '7_months_or_more'}.get(months, f'{months}_months')
    if isinstance(full_time, bool):
        fields['job.jobInternshipType'] = 'yes' if full_time else 'no'
    for name, value in fields.items():
        control = page.locator(f'select[name="{name}"]:visible')
        if control.count() == 1:
            if control.input_value() != value:
                control.select_option(value=value, timeout=2500)
            if control.input_value() != value:
                raise ValueError(f'Tesla did not retain {name}')
    thesis = facts.get('tesla_summer_2027_thesis_required')
    if isinstance(thesis, bool):
        selected = 'yes' if thesis else 'no'
        radio = page.locator(f'input[name="job.jobInternshipThesis"][value="{selected}"]:visible')
        if radio.count() == 1 and not radio.is_checked():
            radio.check(timeout=2500)
            if not radio.is_checked():
                raise ValueError('Tesla did not retain thesis/report response')


def set_current_city(frame, current_city):
    widget = frame.locator('[data-test="personal-info-location"] spl-autocomplete[label="City"]:visible')
    if widget.count() == 1:
        # SmartRecruiters validates its selected location object. Typing the
        # city alone leaves the component ng-invalid until a suggestion is chosen.
        city = widget.locator('input:visible')
        if city.count() != 1:
            print('    City autocomplete has no accessible input')
            return
        pattern = re.compile(rf'^\s*{re.escape(current_city)}(?:\s*[,(/–-]|\s*$)', re.I)
        if (pattern.search(city.input_value()) and
                'ng-valid' in (widget.get_attribute('class') or '').split()):
            return
        if city.input_value().strip().casefold() == current_city.casefold():
            city.fill('', timeout=2000)
        city.fill(current_city, timeout=2000)
        # Options can render outside the component's shadow root.
        options = frame.get_by_role('option', name=pattern)
        try:
            options.first.wait_for(state='visible', timeout=3500)
        except Exception:
            options = widget.get_by_text(pattern)
        matches = [option for option in options.all() if option.is_visible()]
        if len(matches) != 1:
            print(f'    Found {len(matches)} visible suggestions matching the confirmed city')
            return
        matches[0].click(timeout=2500)
        try:
            widget.locator('xpath=self::*[contains(concat(" ", normalize-space(@class), " "), " ng-valid ")]').wait_for(
                state='visible', timeout=2000)
            print('    Employer accepted confirmed city suggestion')
        except Exception:
            print('    City suggestion clicked but employer validation is unresolved')
        return
    city = frame.get_by_role('textbox', name=re.compile(r'^city\s*\*?$', re.I))
    if not city.count():
        city = frame.locator(
            'input[name*="city" i]:visible, input[id*="city" i]:visible, '
            'input[placeholder*="city" i]:visible, input[aria-label*="city" i]:visible')
    if city.count() == 1 and city.is_visible() and not city.input_value().strip():
        city.fill(current_city, timeout=2000)
        option = frame.get_by_role('option', name=re.compile(re.escape(current_city), re.I))
        if option.count() == 1 and option.is_visible():
            option.click(timeout=2000)
        print('    Filled confirmed current city')


def apply_confirmed_answers(page):
    facts = load_confirmed_answers()
    # Listings in this workflow come from SimplifyJobs, not employee referrals.
    source = page.get_by_role('combobox', name=re.compile(
        r'^how did you hear about this (?:job|opportunity)\??$', re.I))
    if source.count() == 1 and source.is_visible():
        source.click(timeout=5000)
        job_board = page.get_by_role('option', name='Job Board', exact=True)
        if job_board.count():
            job_board.click(timeout=5000)
            details = page.get_by_role('textbox', name=re.compile('^Please specify details from your answer above'))
            if details.count() == 1:
                details.fill('SimplifyJobs Summer2027-Internships on GitHub')
        else:
            source.press('Escape')
    # Lever's TRI form uses a custom radio-card question and may let Autofill
    # choose LinkedIn by default. Correct that to the actual SimplifyJobs source.
    for frame in page.frames:
        try:
            seen = set()
            for radio in frame.locator('input[type="radio"][name^="cards"]').all():
                name = radio.get_attribute('name') or ''
                if not name or name in seen:
                    continue
                seen.add(name)
                group = frame.locator(f'input[type="radio"][name="{name}"]')
                prompt = group.first.evaluate("""el => {
                  for (let n=el, i=0; n && i<9; n=n.parentElement, i++) {
                    const t=(n.innerText||'').trim();
                    if (t.length>30 && /\\?/.test(t)) return t;
                  }
                  return '';
                }""")
                if re.search(r'how did you hear about this internship', prompt, re.I):
                    other = frame.locator(f'input[type="radio"][name="{name}"][value="Other"]')
                    if other.count() and not other.first.is_checked():
                        other.first.check(force=True)
                    detail_name = name.replace('[field0]', '[field1]')
                    detail = frame.locator(f'input[name="{detail_name}"]')
                    if detail.count() == 1 and not detail.first.input_value().strip():
                        detail.first.fill('SimplifyJobs Summer2027-Internships on GitHub')
                if (re.search(r'are you a national, citizen, or permanent resident of', prompt, re.I)
                        and facts.get(
                            'listed_export_regions_citizen_or_permanent_resident') is False):
                    no = frame.locator(f'input[type="radio"][name="{name}"][value="No"]')
                    if no.count() and not no.first.is_checked():
                        no.first.check(force=True)
        except Exception:
            continue
    set_tesla_availability(page, facts)
    confirmed_start = str(facts.get('summer_2027_start_date', '')).strip()
    if confirmed_start.startswith('2027-05-') and urlsplit(page.url).hostname == 'job-boards.greenhouse.io':
        dates = page.locator('fieldset').filter(has=page.locator(
            'input[description="Please identify your target internship dates."]'))
        if dates.count() == 1:
            summer = dates.get_by_role('checkbox', name=re.compile(
                r'^Internship\s*-\s*Summer \(May to August\) 2027$', re.I))
            if summer.count() == 1 and summer.is_visible() and not summer.is_checked():
                summer.check(timeout=3000)
                print('    Selected summer 2027 in the target internship dates group')
    if confirmed_start:
        try:
            parsed_start = date.fromisoformat(confirmed_start)
            for frame in page.frames:
                try:
                    start_field = frame.get_by_label(re.compile(
                        r'^when are you available to start an internship\??$', re.I))
                    if start_field.count() == 1 and start_field.is_visible() and start_field.is_enabled():
                        set_internship_start(start_field, parsed_start)
                        break
                except Exception as exc:
                    print(f'    Could not set internship start date ({type(exc).__name__})')
                    continue
        except ValueError:
            print('    Saved internship start date is not ISO-formatted; leaving date field unchanged')
    current_city = str(facts.get('current_city', '')).strip()
    if current_city:
        for frame in page.frames:
            try:
                set_current_city(frame, current_city)
            except Exception as exc:
                print(f'    Could not complete city widget ({type(exc).__name__})')
                continue
    if PHONE:
        for frame in page.frames:
            try:
                phone = frame.get_by_role('textbox', name=re.compile(r'^phone(?: number)?\s*\*?$', re.I))
                if phone.count() == 1 and phone.is_visible() and not phone.input_value().strip():
                    phone.fill(PHONE)
                    print('    Filled confirmed phone number')
            except Exception:
                continue
    if facts.get('willing_to_relocate_boston') is True:
        boston = page.get_by_role('combobox', name=re.compile('^This role is based out of our Boston, MA office'))
        if boston.count() == 1:
            boston.click(timeout=5000)
            page.get_by_role('option', name='Yes', exact=True).click(timeout=5000)
    # Do not infer sensitive traits when the optional survey is marked required.
    demographics = page.get_by_role('combobox', name='Race/ethnicity (select all that apply)', exact=True)
    if demographics.count() == 1 and demographics.get_attribute('aria-invalid') == 'true':
        demographics.click(timeout=5000)
        decline = page.get_by_role('option', name="I don't wish to answer", exact=True)
        if decline.count():
            decline.click(timeout=5000)
        demographics.press('Escape')
    if facts.get('currently_holds_opt') is True:
        groups = page.locator('spl-radio-group').filter(
            has_text='Do you currently hold Optional Practical Training (OPT) work authorization?')
        if groups.count() == 1:
            groups.get_by_role('radio', name='Yes', exact=True).click(timeout=5000)
    if facts.get('spouse_or_child_government_employment_last_5_years') is False:
        groups = page.locator('spl-radio-group').filter(has_text=re.compile(
            r'D\. Within the past 5 years, has a member of your Immediate Family'))
        if groups.count() == 1:
            groups.get_by_role('radio', name='No', exact=True).click(timeout=5000)
    if facts.get('listed_export_regions_citizen_or_permanent_resident') is False:
        question = page.get_by_role('combobox', name=re.compile(
            r'^Are you a citizen or lawful permanent resident of Cuba, Syria, Iran, North Korea'))
        if question.count() == 1:
            question.click(timeout=5000)
            page.get_by_role('option', name=re.compile(r'^no$', re.I)).click(timeout=5000)
    school = page.get_by_role('combobox', name=re.compile(r'^What school do you currently attend'))
    if school.count() == 1 and facts.get('school'):
        school.click(timeout=5000)
        option = page.get_by_role('option', name=facts['school'], exact=True)
        if option.count():
            option.click(timeout=5000)
        else:
            page.get_by_role('option', name='Other', exact=True).click(timeout=5000)
            other = page.get_by_role('textbox', name=re.compile('please write your school name'))
            if other.count():
                other.fill(facts['school'])
    for frame in page.frames:
        degree = frame.get_by_role('combobox', name='What is your highest level of education completed?', exact=True)
        if degree.count() == 1 and facts.get('highest_completed_degree'):
            degree.click(timeout=5000)
            frame.get_by_role('option', name=facts['highest_completed_degree'], exact=True).click(timeout=5000)
        interviews = frame.get_by_role('combobox', name=re.compile(r'^Are you currently interviewing'))
        if interviews.count() == 1 and facts.get('active_interviews_or_offers_affecting_timeline') is False:
            interviews.click(timeout=5000)
            frame.get_by_role('option', name='No', exact=True).click(timeout=5000)
        gpa = frame.get_by_role('textbox', name=re.compile(r'current G\.?P\.?A\.?', re.I))
        if gpa.count() == 1 and facts.get('gpa'):
            gpa.fill(str(facts['gpa']))


def wait_for_autofill(page, timeout=150):
    """Keep this tab active until the extension is idle for several polls."""
    deadline = time.monotonic() + timeout
    idle_since = None
    while time.monotonic() < deadline:
        busy = any(frame.get_by_role('button', name=re.compile(r'^autofilling[.\s…]*$', re.I))
                   .count() for frame in page.frames if not frame.is_detached())
        if busy:
            idle_since = None
        elif idle_since is None:
            idle_since = time.monotonic()
        elif time.monotonic() - idle_since >= 5:
            return True
        page.wait_for_timeout(500)
    return False


def form_signature(page):
    """Detect a Next click that leaves the same form and errors in place."""
    shapes = []
    for frame in page.frames:
        try:
            shapes.append(frame.locator('input:visible, select:visible, textarea:visible').evaluate_all(
                "els => els.filter(e => !e.closest('#jobright-helper-root')).map(e => [e.name,e.type,e.getAttribute('aria-label'), Array.from(e.labels || [], l=>l.innerText.trim()).join(' ')])"))
            shapes.append(frame.locator('h1:visible,h2:visible,h3:visible,[aria-current=step]:visible').evaluate_all(
                "els => els.filter(e => !e.closest('#jobright-helper-root')).map(e => (e.innerText || e.getAttribute('aria-label') || '').trim().slice(0,180))"))
        except Exception:
            pass
    # Validation text can change when a Continue click is rejected. Do not
    # treat a newly displayed error as a new form step.
    return (page.url, json.dumps(shapes))


def inconsistent_start_date(page):
    title_years = re.findall(r'20\d{2}', page.title())
    if not title_years:
        return False
    job_year = int(title_years[0])
    for frame in page.frames:
        fields = frame.get_by_role('textbox', name=re.compile(r'target start date|when can you start', re.I))
        # Lever's custom textareas have no accessible question label.
        if 'jobs.lever.co' in page.url:
            fields = frame.locator('li').filter(has_text=re.compile(r'^What is your target start date')).get_by_role('textbox')
        for field in fields.all():
            years = re.findall(r'20\d{2}', field.input_value())
            if years and int(years[-1]) > job_year:
                print('    Start date falls after the internship year; user availability required')
                return True
    return False


def application_loop(ctx, page, password, dry_run, job=None):
    """autofill -> continue loop -> submit. Returns 'applied' | 'dry_run' | 'stuck'."""
    page.bring_to_front()
    for step in range(MAX_FORM_STEPS):
        refresh_jobright(page)
        print(f"    {page.title()} | Application form step {step + 1}: checking sign-in and Autofill", flush=True)
        if (urlsplit(page.url).hostname in {"tesla.com","www.tesla.com"}
                and page.get_by_role('checkbox', name=re.compile(r'Tesla.s Arbitration Agreement', re.I)).count()):
            print('    Tesla requires its arbitration agreement on this step. Applicant review is required.')
            return "consent_required"
        outcome = application_outcome(page)
        if outcome and not claims_applied_on_open_form(page, outcome):
            return outcome
        if has_text(page, r"are you still with us|session will (?:end|expire)", timeout=0):
            if click(page, r"^\s*continue working\s*$", timeout=5,
                     label="Continue Working"):
                page.wait_for_timeout(750)
                continue
            return "session_keepalive_required"
        if '/authcode/noaccess' in page.url.lower():
            return 'portal_access_denied'
        if 'Planned Outage' in page.title():
            return 'portal_outage'
        if '/AuthCode/Register' in page.url:
            if complete_ukg_profile(page):
                print('    Completed UKG account profile; checking application resume association')
                return 'custom_resume_recheck_required'
            return 'account_profile_required'
        signed_in = ukg_google_sign_in(ctx, page)
        if signed_in is False:
            return "google_sign_in_required"
        if signed_in is not None:
            page = signed_in
            page.bring_to_front()
        verified = complete_email_verification(ctx, page)
        if verified is False:
            return "email_verification_required"
        retry_login = bool(job and job.get("retry_existing_login"))
        account_result = account_step(ctx, page, password, retry_login)
        if account_result == "account_advanced":
            continue
        if isinstance(account_result, str):
            return account_result
        if account_result is False:
            return "account_signin_required"
        if has_text(page, r"^please review before continuing$", timeout=1):
            print("    employer privacy and interview policy review required")
            return "policy_review_required"

        already_autofilling = bool(find(page, r'^\s*autofilling[.\s…]*$', timeout=0,
                                       roles=('button',), match_text=True))
        if not wait_for_autofill(page):
            return 'autofill_timeout'
        for frame in page.frames:
            expanded = frame.locator('.job-profile-completion-section--open .application-dashboard-title:visible')
            if expanded.count():
                expanded.first.click(timeout=5000)
                print('    Collapsed Jobright progress panel')
        page.bring_to_front()
        clear_jobright_intercept(page)
        autofill = find(page, r'^\s*(?:account creation & )?autofill\s*$', timeout=2,
                        roles=('button',), match_text=False)
        if autofill and autofill.is_enabled() and not already_autofilling:
            autofill.click(timeout=8000)
            print('    clicked: Autofill', flush=True)
            if not wait_for_autofill(page):
                snap(page, 'autofill_timeout')
                return 'autofill_timeout'
            print('    Autofill indicator is clear')
        elif already_autofilling:
            print('    Existing Autofill completed; checking employer navigation')
        else:
            print('    Autofill unavailable; checking employer navigation')

        # Workday can switch from its Apply Manually chooser to Create Account
        # during Autofill. Inspect the resulting screen before scanning for Next.
        if page.locator('input[type=password]:visible').count():
            account_result = account_step(ctx, page, password, retry_login)
            if account_result == "account_advanced":
                continue
            if isinstance(account_result, str):
                return account_result
            if account_result is False:
                return "account_signin_required"

        if refresh_jobright(page):
            continue
        apply_confirmed_answers(page)
        missing = missing_required_fields(page)
        if any(re.search(r"verification code digit|one-time pass code", label, re.I)
               for label in missing):
            verified = complete_email_verification(ctx, page)
            if verified is not True:
                print("    Employer verification code is still unavailable; leaving this application pending")
                snap(page, "email_verification_required")
                return "email_verification_required"
            continue
        if missing and autofill:
            # A visible Autofill button can finish without populating any of
            # the required fields (seen on Lever). Retry once, then leave the
            # tab open with the missing labels instead of advancing blank data.
            print("    Required fields remain blank after Autofill; retrying once:", missing)
            page.bring_to_front()
            clear_jobright_intercept(page)
            for frame in page.frames:
                expanded = frame.locator('.job-profile-completion-section--open .application-dashboard-title:visible')
                if expanded.count():
                    expanded.first.click(timeout=5000)
                    page.wait_for_timeout(250)
                    print("    Collapsed Jobright progress panel before Autofill retry")
            autofill_retry = find(page, r'^\s*(?:account creation & )?autofill\s*$',
                                  timeout=2, roles=('button',), match_text=False)
            if autofill_retry and autofill_retry.is_enabled():
                try:
                    autofill_retry.click(timeout=8000)
                except Exception as error:
                    if "intercepts pointer events" not in str(error).casefold():
                        raise
                    for frame in page.frames:
                        expanded = frame.locator('.job-profile-completion-section--open .application-dashboard-title:visible')
                        if expanded.count():
                            expanded.first.click(timeout=5000)
                    clear_jobright_intercept(page)
                    autofill_retry = find(page, r'^\s*(?:account creation & )?autofill\s*$',
                                          timeout=2, roles=('button',), match_text=False)
                    if not autofill_retry or not autofill_retry.is_enabled():
                        return "autofill_unavailable"
                    autofill_retry.click(timeout=8000)
                print("    clicked: Autofill retry", flush=True)
                if not wait_for_autofill(page):
                    return "autofill_timeout"
                apply_confirmed_answers(page)
                missing = missing_required_fields(page)
        if missing:
            # Probe a usable Continue button before concluding the fields are
            # truly blocking. Some portals permit optional-looking required
            # controls or update validation only after the first attempt.
            forward_probe = find(page, FORWARD_ACTION,
                                 timeout=2, roles=("button", "link"), match_text=False)
            try:
                forward_enabled = bool(forward_probe and forward_probe.is_enabled(timeout=1500))
            except Exception as exc:
                print(f"    Continue control check timed out; keeping this application open for retry: {exc}")
                snap(page, "continue_control_timeout")
                return "continue_disabled"
            if forward_enabled:
                print("    Required fields still look blank after Autofill; trying Continue once before classifying them:", missing)
                before_probe = form_signature(page)
                page.bring_to_front()
                clear_jobright_intercept(page)
                forward_probe.click(timeout=8000)
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline and form_signature(page) == before_probe:
                    page.wait_for_timeout(500)
                probe_outcome = application_outcome(page)
                if probe_outcome == "captcha_required":
                    print("    Employer displayed a CAPTCHA after Continue; leaving the challenge open")
                    snap(page, "captcha_required")
                    return "captcha_required"
                if form_signature(page) != before_probe:
                    print("    Continue advanced despite the initial missing-field check")
                    continue
                missing = missing_required_fields(page)
                print("    Continue did not advance; employer validation:", form_errors(page))
            if missing and required_consent_missing(page):
                print("    Required legal/privacy consent is unchecked; leaving it for the applicant. Blank:", missing)
                snap(page, "consent_required")
                return "consent_required"
            if missing:
                print("    Required answers remain missing after the Continue probe; leaving this application open:", missing)
                snap(page, "required_answers_needed")
                return "required_answers_needed"

        if required_consent_missing(page):
            print("    Required legal/privacy consent is unchecked; leaving it for the applicant")
            snap(page, "consent_required")
            return "consent_required"

        forward = find(page, FORWARD_ACTION,
                       timeout=7, roles=("button", "link"), match_text=False)
        if forward:
            if not forward.is_enabled():
                print('    Continue is disabled. Validation:', form_errors(page))
                return 'continue_disabled'
            before = form_signature(page)
            page.bring_to_front()
            clear_jobright_intercept(page)
            forward.click(timeout=8000)
            print("    clicked: Continue/Next")
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline and form_signature(page) == before:
                page.wait_for_timeout(500)
            if form_signature(page) == before:
                print('    Continue did not advance. Validation:', form_errors(page))
                snap(page, 'continue_no_progress')
                return 'continue_no_progress'
            continue                                   # new page -> loop again

        submit = find(page, SUBMIT_ACTION, timeout=0,
                      roles=("button",), match_text=False)
        if submit:
            for frame in page.frames:
                # Escape the slash: Playwright serializes name regexes as JS
                # selectors, where an unescaped `/` prematurely ends the regex.
                attachments = frame.get_by_role(
                    'group', name=re.compile(r'^(?:Resume|Resume\/CV)\*?$'))
                for attachment in attachments.all():
                    base_resume_pattern = (re.escape(RESUME_PREFIX) + r".*SkillBank"
                                           if RESUME_PREFIX else r"\S+_Resume_.*SkillBank")
                    if re.search(base_resume_pattern, attachment.inner_text()):
                        print('    Employer still has a base resume attached; custom resume upload must be corrected')
                        snap(page, 'custom_resume_attachment_mismatch')
                        return 'custom_resume_attachment_mismatch'
            if inconsistent_start_date(page):
                return 'availability_required'
            if not submit.is_enabled():
                snap(page, "submit_disabled")
                return "submit_disabled"
            if dry_run:
                print("    [dry-run] would click Submit here")
                return "dry_run"
            page.bring_to_front()
            clear_jobright_intercept(page)
            if job:
                # A browser crash after a click can lose the receipt. Hold this
                # URL until the employer provides a definite outcome.
                ledger = load_state()
                ledger[job["url"]] = dict(company=job["company"], title=job["title"],
                                           status="applied?", last_status="submit_in_progress")
                save_state(ledger)
            wording_before_submit = application_outcome(page) == 'applied'
            try:
                submit.click(timeout=8000)
                print("    clicked: Submit")
                print("    Waiting for employer confirmation")
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    if urlsplit(page.url).hostname == 'careers.withwaymo.com':
                        complete_email_verification(ctx, page)
                    outcome = application_outcome(page)
                    if wording_before_submit and claims_applied_on_open_form(page, outcome):
                        outcome = None
                    if outcome:
                        return outcome if outcome != "portal_error" else "applied?"
                    page.wait_for_timeout(500)
                errors = form_errors(page)
            except Exception as error:
                print(f"    Submit delivery uncertain ({type(error).__name__}).")
                return "applied?"
            if errors:
                print('    Employer validation prevented confirmation:', errors)
                return 'validation_required'
            return "applied?"                          # clicked, but no confirmation text seen
        for pattern, status in ((SUBMIT_ACTION, "submit_disabled"), (FORWARD_ACTION, "continue_disabled")):
            if find(page, pattern, timeout=0, roles=("button",), match_text=False, include_disabled=True):
                print(f"    {status}. Validation:", form_errors(page))
                snap(page, status)
                return status
        break
    print("    Form scan ended. Visible action labels:", _visible_action_labels(page, limit=80))
    snap(page, "stuck_in_form_loop")
    return "stuck"


class ListingUnavailable(RuntimeError):
    """Employer explicitly reports a missing posting."""


EMPLOYER_APPLY_RE = (
    r"^\s*(?:apply(?:\s+now|\s+for\s+this\s+(?:job|position)(?:\s+online)?|\s+online)?"
    r"(?:\s+apply)?(?:\s*:\s*.+)?|i['’]m interested)\s*[»›→▶]*\s*$"
)


def employer_popup(origin, original_employer, previous_pages):
    """Identify a newly opened employer page belonging to this handoff."""
    for candidate in reversed(origin.context.pages):
        if candidate in previous_pages or candidate.is_closed():
            continue
        dest = urlsplit(candidate.url)
        host = dest.hostname or ""
        if dest.scheme not in {"https", "http"} or host in {
                "jobright.ai", "www.jobright.ai", "accounts.google.com", "mail.google.com"}:
            continue
        if (candidate.opener() in (origin, original_employer)
                or host == urlsplit(original_employer.url).hostname):
            return candidate
    return None


def employer_form_visible(page):
    for frame in page.frames:
        try:
            submit = frame.get_by_role("button", name=re.compile(r"^submit application$", re.I))
            if submit.first.is_visible():
                return True
            fields = frame.locator('form input')
            if fields.evaluate_all("""els => els.some(el => {
                const form = el.form;
                if (!form || form.closest('#jobright-helper-root,header,footer,nav') ||
                    !form.getClientRects().length || getComputedStyle(form).visibility === 'hidden') return false;
                return el.type === 'password' || el.autocomplete === 'given-name' ||
                    (el.type === 'file' && /resume|cv/i.test(el.name + ' ' + el.id)) ||
                    /application|candidate|apply/i.test(form.id + ' ' + form.className) &&
                      el.matches('input[type=email], input[type=file], input[autocomplete=name]');
            })"""):
                return True
        except Exception:
            continue
    return False


def enter_employer_application(page, require_apply=False):
    """Follow a posting's Apply and Workday chooser to the actual employer form."""
    missing = re.compile(r"^the page you are looking for doesn['’]t exist\.?$", re.I)
    if page.get_by_text(missing).first.is_visible():
        raise ListingUnavailable("Employer reports that the requested page does not exist")
    workday_listing = page.locator('a[data-uxi-element-id="Apply_adventureButton"]:visible')
    manual_re = r"^\s*apply manually\s*$"
    chooser = find(page, manual_re, timeout=0, match_text=False)
    if not chooser:
        if workday_listing.count():
            action = workday_listing.first
        elif require_apply and not employer_form_visible(page):
            action = find(page, EMPLOYER_APPLY_RE, timeout=7, match_text=False)
            if not action:
                if employer_form_visible(page):
                    return page
                raise RuntimeError(f"Employer Apply control was not found. Visible actions: {_visible_action_labels(page)}")
        else:
            return page
        previous_pages = set(page.context.pages)
        original_url = page.url
        action.click(timeout=10000)
        print("    clicked employer posting Apply", flush=True)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            popup = employer_popup(page, page, previous_pages)
            if popup:
                page = popup
                break
            if not page.is_closed() and (page.url != original_url or employer_form_visible(page)
                    or find(page, manual_re, timeout=0, match_text=False)):
                break
            time.sleep(0.25)
        page.wait_for_load_state("domcontentloaded", timeout=15000)
        chooser = find(page, manual_re, timeout=4, match_text=False)
    if chooser:
        previous_pages = set(page.context.pages)
        clear_jobright_intercept(page)
        chooser.click(timeout=8000)
        print("    clicked employer Apply Manually chooser", flush=True)
        for _ in range(12):
            popup = employer_popup(page, page, previous_pages)
            if popup:
                page = popup
                break
            if employer_form_visible(page):
                break
            time.sleep(0.25)
    return page


def process_job(ctx, list_page, job, password, dry_run):
    print("    Opening employer listing")
    # click the Apply button on the GitHub list (Ctrl+click => opens in new tab, like the Simplify extension does)
    link = list_page.locator(f'a[href="{job["url"]}"]').first
    if not link.count():
        link = list_page.locator(f'a[href*="{job["url"].split("?")[0]}"]').first
    if link.count():
        link.scroll_into_view_if_needed(timeout=10000)
        with ctx.expect_page(timeout=15000) as pi:
            link.click(modifiers=["Control"], timeout=10000)
        job_tab = pi.value
    else:
        job_tab = ctx.new_page()
        job_tab.goto(job["url"], wait_until="domcontentloaded", timeout=20000)
    job_tab.wait_for_load_state("domcontentloaded")
    refresh_jobright(job_tab)
    if ("403" in job_tab.title() and job_tab.get_by_text(
            re.compile(r"your request has been blocked", re.I)).first.is_visible()):
        print("    Employer explicitly denied this listing request (HTTP 403)")
        return 'portal_access_denied', [job_tab]

    print("    Opening Jobright and preparing a tailored resume")
    resume_tab = jobright_resume_flow(job_tab, job)
    apply_tab = job_tab
    already_applied_through = False
    if resume_tab is None:
        # Some ATS pages only expose Jobright after opening their application
        # form. Open Apply, then retry the custom-resume flow on that page. Never
        # continue to Autofill or Submit unless a custom resume is generated.
        print("    Checking the employer Apply route for the custom-resume editor")
        try:
            apply_tab = enter_employer_application(job_tab, require_apply=True)
            already_applied_through = True
            apply_tab.bring_to_front()
            resume_tab = jobright_resume_flow(apply_tab, job)
        except ListingUnavailable as error:
            print(f"    {error}", flush=True)
            snap(job_tab, "listing_unavailable")
            return "listing_unavailable", [job_tab]
        except Exception as error:
            print(f"    Employer Apply fallback failed: {str(error).splitlines()[0]}")
            snap(apply_tab, "employer_apply_fallback_failed")
            return "custom_resume_unavailable", list(dict.fromkeys([apply_tab, job_tab]))
        if resume_tab is None:
            snap(apply_tab, "custom_resume_unavailable_after_apply")
            return "custom_resume_unavailable", list(dict.fromkeys([apply_tab, job_tab]))

    print("    Opening the employer application form")
    try:
        dismiss_jobright_survey(resume_tab)
        previous_pages = set(ctx.pages)
        continued = click(resume_tab, r"^continue to autofill$", timeout=15,
                          label="Continue to Autofill")
        if not continued:
            dismiss_jobright_survey(resume_tab)
            continued = click(resume_tab, r"^continue to autofill$", timeout=15,
                              label="Continue to Autofill retry")
        if continued:
            # Continue to Autofill can open the application in a new tab on
            # its own. Inspect that tab before searching the old listing again.
            for _ in range(12):
                popup = employer_popup(resume_tab, apply_tab, previous_pages)
                if popup:
                    apply_tab = popup
                    already_applied_through = False
                    print("    Following employer tab opened by Continue to Autofill", flush=True)
                    break
                time.sleep(0.25)
            apply_tab.bring_to_front()
            accept_authorized_cookie_prompt(apply_tab)
            # The fallback above already clicked Apply; do not demand a second one.
            apply_tab = enter_employer_application(apply_tab, require_apply=not already_applied_through)
        else:
            snap(resume_tab, "custom_resume_not_ready")
            return "custom_resume_not_ready", [job_tab, resume_tab]
        apply_tab.wait_for_load_state("domcontentloaded")
    except ListingUnavailable as error:
        print(f"    {error}", flush=True)
        snap(apply_tab, "listing_unavailable")
        return "listing_unavailable", list(dict.fromkeys([apply_tab, resume_tab, job_tab]))
    except Exception as e:
        print(f"    apply-now problem: {e}")
        snap(apply_tab, "apply_now_problem")
        return "no_apply_now", list(dict.fromkeys([apply_tab, resume_tab, job_tab]))

    status = application_loop(ctx, apply_tab, password, dry_run, job=job)
    return status, list(dict.fromkeys([apply_tab, resume_tab, job_tab]))


# ============================ MAIN ============================================
def main():
    # Job titles from the README may contain emoji. Windows PowerShell can
    # otherwise give Python a cp1252 stdout that raises during normal logging.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, OSError):
            pass
    log_stream = RUN_LOG.open("a", encoding="utf-8", buffering=1)
    sys.stdout = Tee(sys.stdout, log_stream)
    sys.stderr = Tee(sys.stderr, log_stream)
    print(f"\n=== Run started {time.strftime('%Y-%m-%d %H:%M:%S %Z')} ===")
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["setup", "list", "run"])
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--revisit-attempts", type=int, default=MAX_REVISITS,
                    help="revisit retryable stalled jobs this many times after the first attempt (default: 3)")
    ap.add_argument("--recent", action="store_true",
                    help="only unattempted listings marked 0d, 1d, or 2d (since the last run)")
    ap.add_argument("--url", help="run one exact listing URL, including a previously failed attempt")
    ap.add_argument("--queue", help="retry listings from a saved JSON queue; skip confirmed or uncertain submissions")
    ap.add_argument("--retry-failed", action="store_true",
                    help="retry safely retryable failures recorded in applied.json (normal runs skip them)")
    ap.add_argument("--review-held", action="store_true", help="with --queue or --retry-failed, also recheck CAPTCHA, consent and verification holds")
    for field in ("title", "location", "company"):
        ap.add_argument(f"--{field}", metavar="TERMS",
                        help=f"only listings whose {field} contains one of these comma-separated words or phrases")
        ap.add_argument(f"--exclude-{field}", metavar="TERMS",
                        help=f"skip listings whose {field} contains one of these comma-separated words or phrases")
    ap.add_argument("--skip-sites", metavar="SITES",
                    help="skip listings whose web address contains one of these, for example workday,tesla")
    ap.add_argument("--include-canada-uk", action="store_true",
                    help="include listings located only in Canada or the UK, which are skipped by default")
    ap.add_argument("--dry-run", action="store_true", help="do everything except press Submit")
    ap.add_argument("--stop-on-unconfirmed", action="store_true",
                    help="retry the current job first, then stop rather than moving to another unconfirmed application")
    ap.add_argument("--close-tabs-after-each", action="store_true",
                    help="close every job tab after recording its outcome to keep browser memory low")
    args = ap.parse_args()
    if args.revisit_attempts < 0:
        ap.error("--revisit-attempts must be zero or greater")

    if args.mode == "setup":
        launch_chrome(debug=False)
        print("Chrome opened with the bot profile. Now: sign in to Google, install the Jobright extension,\n"
              "log into Jobright, open the Jobright extension once. Then close Chrome and run: python apply_bot.py run")
        return

    jobs = fetch_jobs()
    state = load_state()
    # Filter before --recent removes duplicate roles, so it keeps a matching one.
    todo = [j for j in jobs if j["url"] not in state and job_allowed(j, args)]
    if args.recent:
        seen_roles = {(r["company"].casefold(), r["title"].casefold()) for r in state.values()}
        recent_jobs = []
        for job in sorted(todo, key=lambda item: item["age"] != "0d"):
            role = (job["company"].casefold(), job["title"].casefold())
            if (job["age"] in ("0d", "1d", "2d") and role not in seen_roles):
                recent_jobs.append(job)
                seen_roles.add(role)
        todo = recent_jobs
    if args.url:
        if args.mode != "run":
            ap.error("--url requires run mode")
        todo = [j for j in jobs if j["url"] == args.url]
        if not todo:
            ap.error("the URL is not in the current open listings")
        if state.get(args.url, {}).get("status") in ("applied", "applied?"):
            ap.error("this listing already has a recorded submission attempt")
    if args.retry_failed:
        if args.url or args.recent or args.queue:
            ap.error("--retry-failed cannot be combined with --url, --recent or --queue")
        todo = [j for j in jobs if j["url"] in state and should_retry(state[j["url"]], args.review_held)]
        for job in todo:
            record = state[job["url"]]
            job["retry_existing_login"] = record.get("last_status", record.get("status")) in {
                "account_signin_required", "consent_required"}
    if args.queue:
        if args.url or args.recent:
            ap.error('--queue cannot be combined with --url or --recent')
        live = {j['url']: j for j in jobs}
        todo = []
        held = 0
        for job in json.loads(Path(args.queue).read_text(encoding='utf-8-sig')):
            if job['url'] not in live:
                continue
            record = state.get(job['url'], {})
            if should_retry(record, args.review_held):
                last_status = record.get('last_status', record.get('status'))
                live[job['url']]['retry_existing_login'] = last_status in {'account_signin_required','consent_required'}
                todo.append(live[job['url']])
            else:
                # CAPTCHA, legal acknowledgment, validation and uncertain Submit
                # remain held. Required-answer pages may be revisited safely:
                # Autofill and confirmed-answer helpers run again, but never infer
                # missing candidate facts.
                held += 1
        if held:
            print(f"    Holding {held} confirmed, uncertain, CAPTCHA, consent, or answer-blocked listing(s) from the queue")
    if args.queue or args.retry_failed:
        todo = [j for j in todo if job_allowed(j, args)]
    print(f"{len(jobs)} open jobs found, {len(todo)} selected")
    if args.mode == "list":
        for j in todo[:50]:
            print(f"- [{j['section'][:12]}] {j['company']} | {j['title']} | {j['location'][:60]} | {j['url'][:70]}")
        return

    missing_config = [key for key, value in {
        "email": EMAIL, "first_name": FIRST_NAME, "last_name": LAST_NAME,
        "phone": PHONE, "resume_prefix": RESUME_PREFIX,
    }.items() if not value]
    if missing_config:
        ap.error("candidate.json is missing: " + ", ".join(missing_config) +
                 ". Copy candidate.example.json to candidate.json and fill in your details.")

    try:
        problems = answer_problems(load_confirmed_answers())
    except (ValueError, OSError) as exc:
        ap.error(f"could not read {ANSWERS_FILE}: {exc}")
    if problems:
        ap.error(f"fix these answers in {ANSWERS_FILE}: " + "; ".join(problems))

    password = os.environ.get("APPLY_PASSWORD") or getpass.getpass("Password for account creation/sign-in: ")

    from playwright.sync_api import sync_playwright
    if not port_open():
        launch_chrome(debug=True)
        for _ in range(30):
            if port_open():
                break
            time.sleep(1)
        if not port_open():
            sys.exit(f"Chrome did not open debugging port {DEBUG_PORT}. Close every Chrome window that uses the bot "
                     "profile (including the one opened by setup), then run again.")
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{DEBUG_PORT}")
        ctx = browser.contexts[0]
        list_page = next((page for page in ctx.pages if page.url.split("#", 1)[0] == LIST_URL.split("#", 1)[0]), None)
        def ensure_list_page(page):
            nonlocal list_page
            try:
                if page is not None and not page.is_closed():
                    page.bring_to_front()
                    return page
            except Exception:
                pass
            print("    README tab was closed; reopening the job list")
            list_page = ctx.new_page()
            list_page.goto(LIST_URL, wait_until="domcontentloaded", timeout=30000)
            return list_page

        list_page = ensure_list_page(list_page)

        open_tab_reasons = {
            "captcha_required": "CAPTCHA requires your input; application left open without retrying the challenge.",
            "portal_error": "Employer returned a server error; completed fields remain in the open tab.",
            "availability_required": "Autofill used a start date after the internship year; actual availability is required.",
            "custom_resume_recheck_required": "UKG account completed; employer application needs its own custom resume association before continuing.",
            "account_profile_required": "UKG needs profile details and privacy consent before creating the account.",
            "portal_access_denied": "The employer portal denied access after authentication.",
            "portal_outage": "The employer portal reports a planned outage.",
            "continue_disabled": "The employer Continue button is disabled; see validation details above.",
            "continue_no_progress": "Continue was clicked but the form did not advance; see validation details above.",
            "validation_required": "The employer displayed validation errors after Submit; submission is not confirmed.",
            "no_jobright_panel": "Jobright could not complete the resume flow. See the most recent Jobright debug capture.",
            "custom_resume_not_ready": "Jobright did not show the completed resume handoff. The employer application was not advanced.",
            "custom_resume_unavailable": "Apply was opened, but Jobright still could not generate the required custom resume.",
            "no_apply_now": "The bot could not open the employer application form.",
            "policy_review_required": "The employer requires a policy or privacy choice.",
            "consent_required": "A required legal or privacy checkbox needs the applicant's acknowledgment.",
            "email_verification_required": "The employer verification code could not be matched or accepted.",
            "google_sign_in_required": "Google sign-in did not return to the employer portal.",
            "account_signin_required": "The employer rejected or did not complete sign-in; correct credentials or account recovery are required.",
            "autofill_unavailable": "Jobright's Autofill button was unavailable.",
            "autofill_timeout": "Jobright still showed Autofilling when the wait expired.",
            "required_answers_needed": "Required fields remained blank after one Autofill retry.",
            "session_keepalive_required": "The employer session needs manual reactivation.",
            "submit_disabled": "The employer's Submit button was disabled.",
            "stuck": "The form offered no usable Continue or Submit control.",
            "applied?": "Submit was clicked, but the employer did not display a confirmation.",
        }
        batch = todo[:args.limit]
        tabs_by_url = {}
        last_status_by_url = {}
        reconnects = 0
        for revisit in range(args.revisit_attempts + 1):
            if not batch:
                break
            retry_batch = []
            print(f"\n=== Pass {revisit + 1}: {len(batch)} application(s) ===")
            for n, job in enumerate(batch, 1):
                attempt = revisit + 1
                print(f"\n[{n}/{len(batch)}] {job['company']} - {job['title']} (attempt {attempt}/{args.revisit_attempts + 1})")
                tabs = tabs_by_url.get(job["url"], [])
                prior_status = last_status_by_url.get(job["url"])
                initial_pages = set(ctx.pages)
                try:
                    list_page = ensure_list_page(list_page)
                    employer_page = next((t for t in tabs if not t.is_closed()
                                          and urlsplit(t.url).hostname not in {
                                              "github.com", "raw.githubusercontent.com", "jobright.ai",
                                              "mail.google.com", "accounts.google.com"}), None)
                    if (prior_status in RECHECK_IN_PLACE_STATUSES
                            or retryable_autofill_intercept(prior_status)) and employer_page:
                        print("    Rechecking the existing employer page before continuing")
                        employer_page.bring_to_front()
                        employer_page.wait_for_timeout(1200)
                        employer_page = enter_employer_application(employer_page)
                        status = application_loop(ctx, employer_page, password, args.dry_run, job=job)
                        tabs = list(dict.fromkeys([employer_page, *tabs]))
                    else:
                        status, tabs = process_job(ctx, list_page, job, password, args.dry_run)
                except ListingUnavailable:
                    status = "listing_unavailable"
                except Exception as e:
                    status = f"error: {e}"
                if (not browser.is_connected() or "failed to open a new tab" in status.lower()
                        or ("target page, context or browser has been closed" in status.lower()
                            and (list_page.is_closed() or not port_open()))):
                    saved = load_state().get(job["url"], {})
                    if saved.get("status") in {"applied?", "applied", "already_applied"}:
                        status = saved["status"]
                    if reconnects >= 2:
                        print("    Browser recovery limit reached. Remaining records preserved.")
                        return
                    reconnects += 1
                    try:
                        if not port_open():
                            launch_chrome(debug=True)
                        for _ in range(30):
                            if port_open():
                                break
                            time.sleep(1)
                        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{DEBUG_PORT}", timeout=15000)
                        ctx = browser.contexts[0]
                        list_page = ensure_list_page(None)
                    except Exception as error:
                        print(f"    Browser reconnection failed ({type(error).__name__}). Remaining records preserved.")
                        return
                    tabs_by_url.clear()
                    tabs = []
                    initial_pages = set(ctx.pages)
                    if status not in {"applied?", "applied", "already_applied"}:
                        status = "error: browser disconnected; retry after reconnect timeout"
                    print("    Reconnected to the automation profile")
                opened = [t for t in ctx.pages if t not in initial_pages and t != list_page]
                tabs = list(dict.fromkeys([*tabs, *opened]))
                print(f"    => {status}")
                proof = next((t for t in tabs if not t.is_closed() and
                              urlsplit(t.url).hostname not in {'jobright.ai','github.com','mail.google.com','accounts.google.com'}), None)
                if proof is None:
                    proof = next((t for t in tabs if not t.is_closed()), None)
                tag = snap(proof, job['company'] + '_' + job['title'] + '_' + status.split(':',1)[0])
                with Path('application-evidence.md').open('a', encoding='utf-8') as evidence:
                    evidence.write(f"\n### {job['company']} — {job['title']}\n\n")
                    evidence.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} · attempt {attempt} · {status.splitlines()[0]}\n\n")
                    if tag:
                        evidence.write(f"[Screenshot](debug/{tag}.png)")
                        if (DEBUG_DIR / f"{tag}.html").exists():
                            evidence.write(f" · [Page structure](debug/{tag}.html)")
                        evidence.write('\n\n')
                    else:
                        evidence.write("No application page was available for capture.\n\n")
                    if proof and tag and status not in {'applied','already_applied'}:
                        evidence.write("Visible controls: " + ', '.join(_visible_action_labels(proof, 70)) + "\n\n")
                        evidence.write("Employer validation: " + (', '.join(form_errors(proof)) or 'No message detected') + "\n")
                session_lost = (retryable_transient_error(status) and any(
                    marker in status.casefold() for marker in (
                        "target page, context or browser has been closed",
                        "browsercontext.new_page")))
                will_revisit = (status in REVISITABLE_STATUSES or retryable_autofill_intercept(status)
                                or retryable_transient_error(status)) and revisit < args.revisit_attempts
                if session_lost:
                    # A closed CDP context invalidates the whole batch. Do not
                    # stamp every remaining job with the same infrastructure
                    # error or churn through futile revisit passes.
                    will_revisit = False
                if status not in ("applied", "already_applied", "dry_run"):
                    # Keep the employer page with the form/challenge for manual
                    # review, while closing duplicate Jobright and stale retry
                    # tabs created by earlier passes for this same listing.
                    keep = next((t for t in tabs if not t.is_closed()
                                 and urlsplit(t.url).hostname not in {
                                     "github.com", "raw.githubusercontent.com", "jobright.ai",
                                     "mail.google.com", "accounts.google.com"}), None)
                    if keep is None:
                        keep = next((t for t in tabs if not t.is_closed()), None)
                    for old_tab in tabs:
                        if old_tab is not keep:
                            try:
                                old_tab.close()
                            except Exception:
                                pass
                    tabs = [keep] if keep is not None else []
                if args.close_tabs_after_each:
                    for job_tab in tabs:
                        try:
                            if job_tab and not job_tab.is_closed():
                                job_tab.close()
                        except Exception:
                            pass
                    tabs = []
                tabs_by_url[job["url"]] = tabs
                last_status_by_url[job["url"]] = status
                if status not in ("applied", "already_applied", "dry_run"):
                    suffix = f" Will revisit after the other applications (attempt {attempt}/{args.revisit_attempts + 1})." if will_revisit else ""
                    print(f"    {status}. {open_tab_reasons.get(status, '').split(';')[0]}{suffix}")
                if not args.dry_run:
                    state = load_state()
                    state[job["url"]] = dict(status="retry_pending" if will_revisit else status,
                                              last_status=status, company=job["company"],
                                              title=job["title"], revisit_attempts=attempt)
                    save_state(state)
                if will_revisit:
                    retry_batch.append(job)
                    continue
                if status == "applied":
                    list_page = ensure_list_page(list_page)
                    if not args.dry_run:
                        click(list_page, r"yes,? i applied|^yes$", timeout=4, label="Yes, I applied")
                    for t in tabs:
                        try:
                            t.close()
                        except Exception:
                            pass
                if args.stop_on_unconfirmed and status not in ("applied", "already_applied"):
                    print("    Stop-on-unconfirmed is active; no next application will start until this job is confirmed.")
                    retry_batch.clear()
                    batch = []
                    break
                if session_lost:
                    print("    Browser session was lost; stopping this batch so untouched jobs keep their previous state.")
                    retry_batch.clear()
                    batch = []
                    break
            batch = retry_batch
        print("\nDone. Results in applied.json, screenshots of failures in ./debug/")


if __name__ == "__main__":
    main()
