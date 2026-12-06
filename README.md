# Bbot Supplier Outreach

A local-first sourcing workflow with a FastAPI service, SQLite campaign store, and Playwright browser worker. The engine is designed to discover supplier pages from live Made-in-China search results, follow supplier profile contact links, identify external sites, inspect business inquiry forms, prepare a message for review, and durably record per-supplier state.

> **Current verification boundary:** this checkout's dashboard/API/database are runnable and tested, but a real supplier run has **not** been demonstrated. The environment has no Chromium binary, and Playwright's browser download from `cdn.playwright.dev` failed because that host is outside the sandbox's permitted outbound network. No browser-control tool is exposed to this coding session. As a result, no Made-in-China visit, live supplier extraction, official-site inspection, or form interaction was possible here. Do not treat the browser worker as end-to-end validated until it is run in an environment with Chromium and permitted access to the target sites.

## Safety and operational boundaries

- Automatic sending is **off by default** and requires the separate **automatic inquiry authorization** for each campaign. Existing campaigns' older manual-send authorization does not enable automatic sending. When enabled, starting, resuming, or restarting a campaign may send to eligible suppliers without individual approval. The dashboard's filters are view-only and never determine who is contacted.
- High-confidence inquiry forms can be submitted under campaign authorization even if a JavaScript handler's actual destination is unknown or a known public form action is third-party. **Your inquiry and contact details may be sent to a third party; the recipient cannot be guaranteed.** Required mapping, validation and human-verification checks still apply. Email and phone are filled only when verified; an optional unverified email may be left blank. The message is used as entered.
- Browser requests reject private/loopback URL literals and names resolving to non-public addresses; unresolved DNS fails closed, service workers and WebSockets are blocked. DNS is checked before the browser makes its own connection, so this is not a complete defense against DNS rebinding or a substitute for a network firewall.
- Before a click, Bbot durably records an uncertain attempt. Confirmed and uncertain attempts are never automatically retried; check an uncertain result before any manual outreach. A supplier-site confirmation is not proof that a person received or read the inquiry.
- **Disable automatic sends** stops future automatic claims; a click already dispatched may complete. Pause and stop take effect at safe checkpoints.
- Tests use mocks and do not send outreach. Only run live tests against a destination you own or have permission to contact. See `TEST_PLAN.md`.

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

## Optional website search

To use the Tavily fallback, set `TAVILY_API_KEY` in the environment **before starting Bbot**. Do not paste keys in chat, source files, logs or screenshots. In PowerShell, assign the key locally and start Bbot from that same window; leaving the variable unset disables the fallback. Consult Tavily for current pricing, quotas and terms. Each batch query contains up to four public supplier names, not campaign messages or buyer contact details. Names are sent to Tavily; candidate websites are opened separately. Search may consume credits and can fail or return no results. It runs only for processed suppliers whose profile website is missing or could not be opened, after their initial processing pass; it does not search all discovered records.

A search result alone never proves ownership. To continue automatically, the visited page must display the full supplier name and a second signal from the profile (full address, phone/fax, or matching published email on the site's domain). These are heuristic checks and can be spoofed; they are not independent proof of ownership. Uncorroborated or conflicting candidates are displayed as `WEBSITE_REVIEW_REQUIRED` and never automatically contacted. No individual fallback query is performed, so batch searches can miss legitimate sites. A search provider's terms and the quality of its results may change. The API, live website matching, and contact workflows have not been tested against real services in the development sandbox.

```powershell
# Set locally; never paste the actual key into chat or commit it to Git.
$env:TAVILY_API_KEY = Read-Host 'Tavily API key'
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## Supplier interaction sequence

Bbot searches the Made-in-China Supplier List and follows its pagination until the optional campaign discovery limit is reached or no supported enabled Next control is found. It recognizes the query-based first-page route and the matching `/company-search/<keyword>/C1/<page>.html` pagination format; navigation to a different host, supplier search term, or unsupported route is blocked. It collects company-name links from individual supplier result cards, including cards without Business Type when product, location and supplier-contact indicators are present; sponsored and unrelated/product links are excluded and profiles are deduplicated. The supplier target has no fixed application maximum: With no discovery limit Bbot discovers across all available pages, but processes at most the separate campaign target. Site layout changes or verification challenges can prevent or interrupt discovery; Bbot stops rather than inventing results. Previously saved records are preserved. A stored same-search page hint can help resume processing after the discovery limit is reached; each supplier card is still re-identified live before interacting. Older records without a current listing or page hint are not processed automatically. Discovery can take considerable time for large result sets.

For selected suppliers, Bbot follows supplier profile → Contact Us → Showroom Website (or optional search fallback) → the supplier's same-site contact page and inspects its form. It never uses the marketplace Contact Now button. Heuristic identification can fail or require human help.

1. Create a campaign with your available company details, supplier target, and inquiry message; provide a reply email if available. Mark the email verified only if it is correct and owned by you.
2. To permit automatic inquiries, explicitly check **Authorize automatic external inquiries**. For an older campaign, stop it and use **Enable automatic sends**. Earlier manual-send permission is not reused for automation. With automatic authorization off, discovery does not send; manual preparation and per-supplier approval remain available.
3. Start the campaign. For each eligible form Bbot prepares the exact message and available confidently mapped values. Missing or uncertain optional fields are left blank and recorded in the supplier review; it never guesses a dropdown choice. Unmapped nonempty defaults and fields that cannot safely be cleared require manual attention. Bbot waits for dependent fields, then rechecks visible required/ARIA-required markers, native validation and visible errors, form action, submit control and authorization before one click. Heuristics cannot identify every site's requirements, especially server-only validation; errors revealed after the click are reported when visible, and an uncertain attempt is never automatically retried. The preparation browser runs headless unless **Show live browser window** was selected. Ineligible, verification-required, and pre-click failure records need your attention.
4. Review the **Submission** column for the attempt time and observed confirmation text. When a confirmation screenshot was saved, a link opens it. Screenshots are stored under `data/` and may contain sensitive form data; treat access to the dashboard and data folder accordingly. No screenshot is promised if capture fails. `SUBMISSION_UNCONFIRMED` means a click may have occurred but success was not verified—do not blindly retry.
5. Filter records by supplier name, status (including **Form found**), action, issue, evidence, country, contact availability, or the processing date (UTC; unknown for older records). The **Form found** status includes every `FORM_FOUND` status, manual-action and human-verification records (even when no form is confirmed), and records with saved form-detection evidence. Verification can occur before a form is reached, so inclusion does not guarantee a form was observed. The matching count updates for combined filters and after clearing them. Filters affect only the dashboard, never automatic sends. Clear filters to restore the full list. Export CSV or copy supplier review/logs as needed.
6. For exceptions, inspect the reason and supplier links. When visible-browser mode is enabled and a safe mapped form remains eligible, **Prepare in visible browser** supports manual review and explicit approval. Other cases need investigation directly on the supplier site. Manual actions outside Bbot are not automatically recorded; verify any uncertain outcome before contacting the supplier yourself.
7. Use **Disable automatic sends** or stop the campaign to prevent future sends. Completed, failed or stopped campaigns can be restarted, but restarting an auto-authorized campaign can send new inquiries. Submitted, uncertain, skipped, human-verification and manual-action records are preserved. Discovery and form recognition are heuristic, so use an authorized test destination before relying on live automation.

When a supplier website or contact page requires human verification, Bbot records the verification status and inspects already-visible form evidence without filling the form, solving the challenge, or submitting. If available, mapped fields, other visible fields and public emails are saved; blocked or inaccessible forms may still have no mapping. Existing verification records appear in **Form found**, but old missing mappings are not retroactively reconstructed or automatically rescanned.

To change an existing campaign, open it and choose **Edit inquiry details**. All Step 2 settings can be edited: campaign name, product/search phrase, supplier target, optional discovery limit, inquiry message, visible-browser mode, and automatic-send authorization. Stop the campaign, wait for the worker to exit, and close any supplier review windows before saving. Enabling automatic sending requires an explicit confirmation; turning it off does not revoke any existing manual-send authorization. Saving does not run discovery or send inquiries.

**Discovery limit:** Set an optional positive maximum on the total supplier records saved for the campaign; leave it blank for unlimited discovery. Newly discovered profiles are deduplicated, while every existing saved row (including older duplicate records) counts. The worker stops adding suppliers at the limit, including mid-page, and does not advance discovery pagination further. The processing target is independent and can exceed the discovery limit, in which case fewer suppliers may be available to process. Raising or clearing the limit allows a subsequent run to discover more; lowering it never removes records. If existing records already meet or exceed the limit, no new records are added. Processing or re-identifying previously discovered suppliers may still navigate through result pages. Saved page hints are cleared when the search phrase changes; with a full limit, old unverified records may require a higher limit or a new campaign to be rediscovered. This limit does not assess product relevance or restrict automatic sending among eligible suppliers.

Changing the search phrase preserves supplier records but marks eligible unsent records `SEARCH_CHANGED`, requiring them to be rediscovered in the new search before preparation or sending. Submitted, uncertain, skipped, verification-required and manual-action records are preserved and are not automatically retried. Prior attempted records can still count toward the target, so consider a new campaign if you want a separate target and history. For a completed or stopped campaign, use **Restart campaign** when ready; it resets eligible unsent supplier work, and if automatic sending is enabled the new run may send inquiries. The inquiry message remains exact, and editing an existing campaign does not change the browser-local remembered message for new campaigns.

The product/search phrase is used for supplier discovery and is not added to the creator's inquiry message. The review table distinguishes the supplier profile, its Made-in-China Contact Us tab page, the verified external website, and that external site's Contact Us page. Contact person, title, phone, mobile, fax, address, email, and country are shown only when explicitly labeled or publicly present in the supplier's visible contact-page text; otherwise they remain blank/not captured. No supplier details are invented. Campaigns that failed earlier at Website discovery can retry within their remaining attempt allowance using the supplier-name → profile → Contact Us sequence; no supplier inquiry is sent.

## Components

- FastAPI JSON service and static campaign dashboard: `app/main.py`, `app/static/`.
- SQLite schema, migration, progress and event log: `app/db.py`.
- Playwright discovery, profile/contact/site inspection, form selection/mapping, prepare-only flow, guarded one-at-a-time submission: `app/engine.py`.
- Automated unit tests: `tests/` (`python -m unittest discover -s tests -v`).

The live parser uses DOM anchors and visible text rather than coordinates. It filters candidate links to Made-in-China company/supplier page patterns and rejects external marketplace/social domains when identifying a supplier site. Website/form identification and success text are heuristic, not a substitute for human review.

## Validation performed in this workspace (2026-12-01)

**Automated checks:** Run `python -m unittest discover -s tests -v`, `node tests/test_supplier_filters.js`, and `node tests/test_supplier_dom.js`. Tests use mocked browsers and DOM fixtures; no suppliers are contacted.

**Not tested / blocked:** the Chromium binary could not be downloaded in this network-restricted environment. The corrected route (Supplier List → supplier name → supplier profile → profile Contact Us tab → Showroom Website → external supplier site → external Contact Us → form review) has not been exercised against the live site. Live navigation, supplier/contact capture, end-to-end resume, and form preparation remain to be verified in an environment with Chromium installed and permitted target-site access. No external inquiry was submitted.
