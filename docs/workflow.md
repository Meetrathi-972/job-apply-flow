# Workflow and local files

## Resume setup

Add your base resumes to Jobright. Configure resume_prefix in candidate.json to match the start of their filenames. The workflow looks for filenames ending in _SkillBank, such as First_Last_Resume_SDE_SkillBank. Check the selected base and tailored resume for each application.

## Run controls

| Command or flag | Purpose |
|---|---|
| python apply_bot.py setup | Open the dedicated Chrome profile for initial sign-in and extension setup |
| python apply_bot.py list | Preview listings from the SimplifyJobs internship list |
| --url URL | Work on one specific listing |
| --recent | Limit selection to recently posted, unattempted listings |
| --queue PATH | Process a saved retry queue |
| --retry-failed | Retry retryable failures recorded in applied.json; normal runs skip every recorded listing |
| --review-held | Recheck queued applications held for CAPTCHA, consent, or verification |
| --revisit-attempts N | Limit retries after an initial stalled attempt |
| --stop-on-unconfirmed | Stop the batch after an application stays unconfirmed |
| --close-tabs-after-each | Close job tabs after recording their outcome |

Run python apply_bot.py --help for the complete CLI. Keep --dry-run enabled while testing changes.

## Local information

The browser profile lives at ~/chrome-job-bot-profile. Keep candidate.json, candidate-confirmed.json, queue exports, logs, and debug captures local. applied.json records attempts. Supply the account password at runtime or through APPLY_PASSWORD in the local shell. Review eligibility and work authorization answers yourself.
