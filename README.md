# Bbot Supplier Outreach

A local-first sourcing workflow with a FastAPI service, SQLite campaign store, and Playwright browser worker. The engine is designed to discover supplier pages from live Made-in-China search results, follow supplier profile contact links, identify external sites, inspect business inquiry forms, prepare a message for review, and durably record per-supplier state.

> **Current verification boundary:** this checkout's dashboard/API/database are runnable and tested, but a real supplier run has **not** been demonstrated. The environment has no Chromium binary, and Playwright's browser download from `cdn.playwright.dev` failed because that host is outside the sandbox's permitted outbound network. No browser-control tool is exposed to this coding session. As a result, no Made-in-China visit, live supplier extraction, official-site inspection, or form interaction was possible here. Do not treat the browser worker as end-to-end validated until it is run in an environment with Chromium and permitted access to the target sites.

## Safety and operational boundaries

- Campaigns are **prepare-only by default**. No supplier inquiries are sent unless the user enables campaign-level authorization and then presses **Submit inquiry** on an individual supplier record, confirming the action again.
- Tests do not send outreach. Use a supplier-approved test destination or obtain explicit authorization before each external inquiry.
- The system stops on detected CAPTCHA, OTP, login, or similar verification challenges. It does not bypass access controls or anti-bot measures.
- Form selection is heuristic; review supplier identity, site URL, mapped fields, and inquiry content before sending.
- `SUBMISSION_UNCONFIRMED` is never automatically retried. The attempted state is durably claimed before the one submit click to reduce duplicate submissions.

## Requirements and launch

- Python 3.10+
- Playwright Chromium browser runtime

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000` (or the hosted live-preview URL). The service exposes OpenAPI docs at `/api/docs`. To watch the interaction, enable **Show live browser window** when creating a campaign. Playwright then launches a non-headless Chromium window on the same computer/session where Uvicorn runs; it is a separate desktop window, not an embedded view in the dashboard. This is intended for a locally running server on an unlocked desktop. A remote/headless host may have no desktop display and therefore cannot show the window. If Chromium is absent, the worker records a `FAILED` campaign with the launch error; install Chromium before starting any live campaign. Target-site access may also be restricted by Made-in-China or supplier anti-automation rules.

## Supplier interaction sequence

With **Show live browser window** enabled, the browser worker supports both screenshot landing states: if the homepage search field identifies **Products**, it searches the product there first; if it identifies **Suppliers**, it searches in supplier mode. In either case it selects **Supplier List** on the results page before processing supplier cards. It then follows the screenshot workflow: (1) open Made-in-China and search the requested phrase; (2) select **Supplier List** on results; (3) pair supplier storefront links with their own visible **Contact Now** controls and click the selected supplier's result control; (4) scroll to the **Showroom** row on the Made-in-China contact details page, locate the exact clickable control whose text/accessible label is **Website** (not the adjacent showroom URL), and click that control once; (5) accept only a resolved external destination, and reject a click that remains on Made-in-China, open the external supplier site, and click its same-domain **Contact Us** / inquiry / quote navigation; (6) inspect the business form and save a field mapping for review. The Website link must be explicit and external; arbitrary ads, social links, and MIC-hosted storefronts are not treated as official supplier websites. The visible run keeps the Supplier List page available and returns to it between supplier records. No discovery-stage form is submitted.

1. Create a campaign with search phrase, target count, product details, contact identity, reply email, and message.
2. Optionally enable campaign-level external submission authorization (off by default).
3. Start discovery. Pause, resume, and stop are persistent campaign controls. Use **Delete** on a campaign card or in its detail view to permanently remove that campaign, its supplier records, and event log. Deletion requires its browser worker to be stopped and fully finished first. Campaigns, suppliers, and event logs are stored in SQLite at `data/bbot.sqlite3` (override with `BBOT_DB_PATH`). Interrupted `RUNNING` campaigns are recovered as `PAUSED` at service startup; intermediate supplier records can be retried once.
4. Review supplier records and detected form mappings. The discovery worker never submits forms.
5. For an authorized campaign, explicitly click **Submit inquiry** for an individual supplier. A record becomes `SUBMITTED` only if a new success indicator appears after the click; otherwise it remains `SUBMISSION_UNCONFIRMED`.
6. Export the campaign supplier report as CSV.

Location preference is appended to the live search phrase. The review table distinguishes the supplier storefront, the Made-in-China Contact Now destination (showing the resolved page or a clearly marked unverified link target), the official website, and the supplier's external Contact Us page. Contact person, title, phone, mobile, fax, address, email, and country are shown only when explicitly labeled or publicly present in the supplier's visible contact-page text; otherwise they remain blank/not captured. No supplier details are invented. Freeform supplier requirements are included in the inquiry draft but are **not independently verified** by the current matching logic.

## Components

- FastAPI JSON service and static campaign dashboard: `app/main.py`, `app/static/`.
- SQLite schema, migration, progress and event log: `app/db.py`.
- Playwright discovery, profile/contact/site inspection, form selection/mapping, prepare-only flow, guarded one-at-a-time submission: `app/engine.py`.
- Automated unit tests: `tests/` (`python -m unittest discover -s tests -v`).

The live parser uses DOM anchors and visible text rather than coordinates. It filters candidate links to Made-in-China company/supplier page patterns and rejects external marketplace/social domains when identifying a supplier site. Website/form identification and success text are heuristic, not a substitute for human review.

## Validation performed in this workspace (2026-12-01)

**Passed:** Python compile check; eight unit tests covering domain/profile filtering, exact Website-vs-Showroom label discrimination, private-host navigation blocking, email extraction, inquiry composition, duplicate supplier persistence, durable event/state writes, and blocking repeat submission for a contacted supplier; JavaScript syntax check; `git diff --check`; service startup; HTTP dashboard and health responses; campaign create/read; default-off submission authorization; Start/Pause API controls; real CSV export response; and handling/logging of a browser-launch failure. Test campaign data was removed after the checks. No suppliers were contacted.

**Not tested / blocked:** the Chromium binary could not be downloaded in this network-restricted environment. The screenshot-specific route (Suppliers search → Supplier List → per-card Contact Now → external Website link → official-site Contact Us → form mapping/review) is implemented in the worker but has not been exercised against the live site. The requested three-supplier live discovery, supplier/contact navigation, official website verification, form preparation, end-to-end resume against a real page, and submission-confirmation checks remain outstanding. No external inquiry was submitted. Re-run those validations in an environment with Chromium installed and permitted target-site access; start with a three-supplier prepare-only campaign and use an approved test destination before exercising a send.
