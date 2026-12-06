# Job Application Helper

A Python and Playwright CLI for reviewing internship listings, preparing tailored resumes with Jobright, and working through supported employer application forms in Chrome. Start with a dry run while you check the resume and answers.

## Quick start

1. Install Python 3.10 or newer and Google Chrome.
2. Install the dependencies and create your local candidate profile.

   ```powershell
   python -m pip install -r requirements.txt
   Copy-Item candidate.example.json candidate.json
   python apply_bot.py setup
   ```

3. Edit candidate.json with your information. In the Chrome profile opened by setup, sign in to Google and Jobright and enable the Jobright extension. Close that Chrome window when finished.
4. Preview listings and try one application in dry-run mode.

   ```powershell
   python apply_bot.py list
   python apply_bot.py run --limit 1 --dry-run
   ```

A dry run can open employer pages, prepare a resume, and interact with forms. It skips the final Submit action. Running without --dry-run may submit applications.

## Repository layout

| File | Purpose |
|---|---|
| [apply_bot.py](apply_bot.py) | CLI, browser session, and application workflow |
| [candidate.example.json](candidate.example.json) | Example candidate settings |
| [docs/workflow.md](docs/workflow.md) | Resume setup, retries, and application records |

Support varies by employer portal. Review tailored resumes, application answers, consent screens, and verification prompts in Chrome. This is an independent project.
