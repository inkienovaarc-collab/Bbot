# Bbot Supplier Outreach

A local-first sourcing workflow with a FastAPI service, SQLite campaign store, and Playwright browser worker. The engine is designed to discover supplier pages from live Made-in-China search results, follow supplier profile contact links, identify external sites, inspect business inquiry forms, prepare a message for review, and durably record per-supplier state.

> **Current verification boundary:** this checkout's dashboard/API/database are runnable and tested, but a real supplier run has **not** been demonstrated. The environment has no Chromium binary, and Playwright's browser download from `cdn.playwright.dev` failed because that host is outside the sandbox's permitted outbound network. No browser-control tool is exposed to this coding session. As a result, no Made-in-China visit, live supplier extraction, official-site inspection, or form interaction was possible here. Do not treat the browser worker as end-to-end validated until it is run in an environment with Chromium and permitted access to the target sites.

## Safety and operational boundaries

- Campaigns are **prepare-only by default**. After discovery, the user opens a visible supplier form to prepare mapped campaign data. Sending requires campaign-level authorization, a separate explicit **Approve and send** action per supplier, and fresh live-form checks. No send happens during preparation.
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

With **Show live browser window** enabled, the browser worker supports both screenshot landing states: if the homepage search field identifies **Products**, it searches the product there first; if it identifies **Suppliers**, it searches in supplier mode. In either case it selects **Supplier List** before processing supplier results. For each supplier it (1) clicks the visible supplier-name/profile link (never **Contact Now**) and verifies the Made-in-China supplier profile opened; (2) clicks that profile's exact **Contact Us** tab; (3) on the resulting profile contact page, finds the exact **Website** control in the **Showroom** row (not the adjacent blue Showroom URL) and opens its resolved external destination; (4) on that external site, follows its same-domain **Contact Us** / inquiry / quote navigation; and (5) inspects the business form and saves a field mapping for review. It stops safely if any required link cannot be identified, if the profile/contact transition leaves the expected site, or if the Website link does not resolve externally. Arbitrary ads, social links, and Made-in-China-hosted pages are never recorded as the official external website. No discovery-stage form is submitted.

1. Click **New campaign**. The first step is **Sourcing Company Contact Information**; enter or confirm the company, representative name, title, address, website, email, and phone for this campaign. Details are saved to this campaign only. The email is used only when marked verified; a phone explicitly entered for a new campaign is eligible to fill a clearly matching supplier field, while existing campaigns retain their prior phone-verification state. First name, last name, and job title may remain blank.
2. Continue to **Inquiry Details** to enter the campaign name, product/search phrase, supplier target, and inquiry message. The message must be at least 5 characters and is used as entered—Bbot does not add a template or append specifications, quantity, or purchasing details. Enable **Show live browser window** if you want to prepare supplier forms; preparation requires visible-browser mode.
3. Optionally enable campaign-level external submission authorization (off by default). Start discovery. Pause, resume, and stop are persistent campaign controls. Use **Delete** on a campaign card or in its detail view to permanently remove that campaign, its supplier records, and event log. Deletion requires its browser worker to be stopped and fully finished first. Campaigns, suppliers, and event logs are stored in SQLite at `data/bbot.sqlite3` (override with `BBOT_DB_PATH`). Interrupted `RUNNING` campaigns are recovered as `PAUSED` at service startup. Completed, failed, and stopped campaigns expose **Restart campaign**: it re-runs discovery, resets retryable unsent supplier records and counters, and preserves submitted, uncertain, skipped, and human-verification-required records. Restart never sends inquiries; a currently active worker must finish first.
4. Review supplier records, all unique public email addresses found on the supplier pages Bbot actually visited (with source URLs), and the proposed form mappings. The supplier table has a horizontal scrollbar above the headings and a vertically scrollable body with sticky headings. Use the top-bar control to collapse or expand the sidebar. Use **Copy supplier review** and **Copy processing log** in the campaign toolbar to copy plain-text exports. The Issues total includes failed, verification-required, Website-not-found, and Contact Us/form-not-found suppliers. The discovery worker never submits forms.
5. For a detected, safe same-origin conventional inquiry form, click **Prepare in visible browser**. Bbot opens the supplier form and fills only clearly mapped values from that campaign; unverified email or legacy phone values, ambiguous labels, and unmapped fields are not guessed. The separate review window stays open until you close it, approve a send, restart the campaign, or shut down the service. Use **Bring review browser forward** to focus it or **Close review browser** to close it without sending. If preparation stops after opening the window, it stays open for inspection where possible; the supplier is marked `PREPARATION_NEEDS_REVIEW` and sending is blocked. See the recorded issue before proceeding. Required unmapped controls and destination checks appear with the field review. Discovery uses its own temporary browser, separate from this review window.
6. Only after review, and only for an authorized campaign, click **Approve and send**. Bbot rechecks the live form, destination, and prepared values, then clicks the supported Send/Submit control at most once. It never automatically retries a possibly successful click. A record is `SUBMITTED` only if a new success indicator appears; otherwise it is `SUBMISSION_UNCONFIRMED`.
7. Export the campaign supplier report as CSV; supplier emails and their source URLs are included.

To change an existing campaign, open it and choose **Edit inquiry details**. You can edit its supplier target (the number of suppliers) and inquiry message. Stop the campaign, wait for the worker to exit, and close any supplier review windows before saving. The message is used exactly as entered for subsequent preparations; unsent draft mappings are updated, while sent or uncertain inquiry records remain unchanged. Editing does not send inquiries or automatically start discovery. Increasing the target on a completed or stopped campaign does not automatically run more discovery; use **Restart campaign** when ready, noting that it resets unsent supplier work as described above. Editing an existing campaign does not change the browser-local remembered message for new campaigns.

The product/search phrase is used for supplier discovery and is not added to the creator's inquiry message. The review table distinguishes the supplier profile, its Made-in-China Contact Us tab page, the verified external website, and that external site's Contact Us page. Contact person, title, phone, mobile, fax, address, email, and country are shown only when explicitly labeled or publicly present in the supplier's visible contact-page text; otherwise they remain blank/not captured. No supplier details are invented. Campaigns that failed earlier at Website discovery can retry within their remaining attempt allowance using the supplier-name → profile → Contact Us sequence; no supplier inquiry is sent.

## Components

- FastAPI JSON service and static campaign dashboard: `app/main.py`, `app/static/`.
- SQLite schema, migration, progress and event log: `app/db.py`.
- Playwright discovery, profile/contact/site inspection, form selection/mapping, prepare-only flow, guarded one-at-a-time submission: `app/engine.py`.
- Automated unit tests: `tests/` (`python -m unittest discover -s tests -v`).

The live parser uses DOM anchors and visible text rather than coordinates. It filters candidate links to Made-in-China company/supplier page patterns and rejects external marketplace/social domains when identifying a supplier site. Website/form identification and success text are heuristic, not a substitute for human review.

## Validation performed in this workspace (2026-12-01)

**Passed:** Python compile check; 45 unit tests covering campaign-specific sourcing contact persistence and verification flags, supplier email collection with source URLs, ambiguous field labels, verified-only contact values, required unmapped controls, submit-control validation, existing navigation/persistence protections, and submit safeguards; JavaScript syntax check; and `git diff --check`. No suppliers were contacted.

**Not tested / blocked:** the Chromium binary could not be downloaded in this network-restricted environment. The corrected route (Supplier List → supplier name → supplier profile → profile Contact Us tab → Showroom Website → external supplier site → external Contact Us → form review) has not been exercised against the live site. Live navigation, supplier/contact capture, end-to-end resume, and form preparation remain to be verified in an environment with Chromium installed and permitted target-site access. No external inquiry was submitted.
