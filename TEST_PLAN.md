# Automatic inquiry and supplier-filter test plan

## Safety and scope

- Automated tests below use mocked browsers and **do not send inquiries**.
- For any live test, use an isolated database, a supplier/test form you own or have explicit permission to contact, and a test campaign with no unintended suppliers. Table filters are view-only: they will not restrict automatic sending. The dashboard does not provide a way to substitute an arbitrary test URL for a discovered supplier. If you cannot arrange an isolated permitted test supplier through the discovery workflow, do not run a live send test.
- A visible supplier-site confirmation is evidence of what the site displayed, not proof of delivery to or reading by a person. Screenshots may contain sensitive data; protect the dashboard and `data/` folder.
- Run Bbot locally with Chromium installed and access to Made-in-China and the authorized test site. If the test requires a visible review window, use an unlocked desktop and enable **Show live browser window** when creating the campaign.

## 1. Automated regression checks

From the repository root with the project's virtual environment active:

```text
python -m unittest discover -s tests -v
node tests/test_supplier_filters.js
node tests/test_form_validation.js
node tests/test_supplier_review_table.js
node tests/test_manual_click_observer.js
node tests/test_supplier_dom.js
```

Expected: all tests pass. Automated browser tests are mocks; they do not establish that real supplier websites work.

## 2. Dashboard and controlled live checks

For each row record date, campaign ID, test destination, result, evidence, and pass/fail. Use a fresh permitted test record when a case requires a send; never reset or retry an uncertain attempt without independently verifying the outcome.

| Case | Procedure | Expected |
|---|---|---|
| Legacy authorization | Open an existing campaign that had only manual submission authorization. | Automatic sends remain off. Explicitly enabling them requires a stopped worker and confirmation. |
| Pagination and relevance | With automatic authorization off, run a search with multiple Supplier List pages and compare the dashboard with the site’s supplier-name listings on each page, including a supplier whose card has no Business Type. | Next pages are traversed even when page 1 and page 2 use different supported URL formats; qualifying cards without Business Type are included. Supplier cards are deduplicated, and product, navigation, ad and unrelated links are not added. Existing older rows are preserved and may still need separate review. Layout changes or challenges may stop discovery. |
| Edit all inquiry details | Stop a campaign and close review windows. Edit its name, search phrase, target, discovery limit, inquiry message, visible-browser setting, and automatic-send checkbox; save and reopen the form. | All seven values persist. Saving starts no worker and sends nothing; enabling automatic sends requires confirmation. Disabling automatic sends leaves manual authorization unchanged. |
| Changed search safeguards | With automatic sends off, change the search phrase of a campaign containing unsent and attempted suppliers. | Unsent eligible records show `SEARCH_CHANGED` and cannot be prepared before rediscovery; attempted, uncertain, verification-required and manual-action records stay protected. No records are deleted. |
| Discovery limit | With automatic sends off, set a limit reached partway through a results page, below or above the processing target; stop, raise the limit, and run again. Also lower it below the saved count, then clear it. | Only unique new supplier records are added up to the limit; discovery pagination stops there. Raising or clearing permits more records on a later run; lowering deletes none. The independent processing target still applies. Page navigation for processing saved suppliers can continue after discovery ends. |
| Search change at a full limit | Change the search phrase when saved records meet or exceed the discovery limit. | Existing records remain and count toward the limit; stale page hints are cleared, and old unsent records require rediscovery before use. Raise the limit or create a new campaign if needed. |
| Target above 50 | Create and edit a campaign with a target such as 100; run discovery without send authorization. | Values above 50 are accepted; discovery traverses available pages while processing stays within the target. |
| No authorization | In the isolated test campaign leave automatic authorization off and run discovery. | No automatic inquiry is sent. |
| Automatic success | With permission, use a fresh isolated campaign, verified reply email, a clearly mappable test form, and enable automatic inquiries. Start it. | Eligible form is filled and clicked once without per-supplier approval. Record shows `SUBMITTED` after the Send click and required-field checks, with delivery explicitly unverified; no response text is required. Verify the received inquiry on the test system. |
| Exact message | Use a distinctive message with punctuation and line breaks. Compare the test receiver's content with the campaign entry. | The message matches as entered; no generated text is added. |
| No confirmation | Use a permitted form that accepts one submission but displays no recognized success response. | `SUBMITTED` is shown after an observed click and required-field checks, without waiting for a response; delivery remains unverified. Do not retry automatically. |
| Verification | Test a challenge or login requirement before submission. | No click is made; the record shows human verification needed. No challenge is bypassed. |
| Missing fields / unsafe destination | Test an unknown required field and a private-network form action. | No automatic send; the reason is visible and the record requires attention. Public third-party or unknown JavaScript destinations may be contacted if all other checks pass. |
| Unknown public destination | With authorization and an isolated test form, use a high-confidence inquiry form whose JavaScript handler posts to a public third-party test receiver. | Eligible form may be submitted once even if the destination is unknown; observed or uncertain click is recorded and not retried. Never use an unapproved receiver. |
| Search fallback | Configure a test Tavily key in the server environment, keep automatic sends off, and process profile records with missing/unusable websites. | Public supplier names are searched in batches. Only full-name plus profile-contact corroboration can advance; ambiguous results require review. Missing key or exhausted credits leave records unsent. |
| Form found filter | Use records with detected forms and different statuses, including manual-action and verification states. | The view-only filter includes all FORM_FOUND, MANUAL_ACTION_REQUIRED and HUMAN_VERIFICATION_REQUIRED records, plus saved form evidence across other statuses; manual action or verification can be included without a confirmed form. It never controls sending. |
| Stop / disable | Before a send, stop the campaign or use **Disable automatic sends**; also test pausing and resuming at a safe checkpoint. | No new auto-send claim after stop/disable. An already dispatched click may still complete; inspect its outcome. |
| No duplicate | After an observed or uncertain attempt, resume/restart the campaign. Inspect the controlled receiver. | That attempted supplier is not automatically sent again. Other eligible suppliers may be sent on an auto-authorized restart. |
| Filters | Search by name and use each status, action, issue, evidence, country, contact, and date filter, singly and together. Clear filters. | Matching rows and the “X of Y suppliers match” count update for single and combined filters, including zero results; unknown country is available; clearing restores all records and the full count. Date is the processing date in UTC, not necessarily the send date; older records may have an unknown processing date. |
| Filter isolation | In an isolated permitted campaign, filter out an eligible test supplier before processing. | The filter only hides its row; it does not block sending. Check the receiver and clear filters to see the record. Never use this test against unauthorized suppliers. |
| Exception handling | Inspect a flagged supplier and follow its reason and contact link. If visible preparation is available, review the prepared form. | No automatic send occurs until conditions are safely met. External manual submissions are not automatically tracked in Bbot. |
| Persistence | Refresh or restart Bbot after an observed and an uncertain click. | Attempt status, time, evidence text and any saved screenshot persist. No attempted supplier is retried automatically. |

## Known limitations

Supplier discovery, field mapping, required-field detection and form behavior are heuristic. Bbot does not check site feedback after a click; a clicked button can still be rejected or fail to deliver. Independently check the controlled receiver. Supplier websites were not tested in the development sandbox.

## Optional and required supplier fields

Offline mocked-browser tests cover optional unverified email, clearing partial optional fills, exact dropdown matching, live required/invalid signals, a button enabled after filling, and no post-click feedback requirement or retry. Before live use, test only on an authorized controlled form with dynamic native/ARIA/label requirements, visible validation, blank/default dropdowns, CAPTCHA, and server-only errors. Confirm that no unverified contact details or invented values are sent and that every uncertain click stays protected from automatic retry. These heuristics cannot detect every custom validation scheme.

## Verification page evidence

Offline tests exercise detection and safe preparation of a visible contact form with a verification field, an opaque challenge with no form, detector failure, and a challenge on the supplier homepage. Both visible and headless settings are tested, as well as preparation without send authorization, dynamic field changes, and continued processing after one supplier needs verification. Bbot does not fill the verification field or click Send for verification-required forms. The verification status remains protected and never triggers an automatic send. The Form found filter includes verification records even when a challenge appeared before a form was confirmed. Existing records with no stored mapping are not silently rescanned.

## Supplier review contact display

Offline UI fixtures verify that the review table has seven columns, hides the Made-in-China Contact Us column, and displays only deduplicated non-excluded email addresses from all stored supplier-email sources. Gmail/Googlemail, Outlook, Yahoo, 163.com and QQ domains and their subdomains are excluded from this table display, including common regional Outlook/Yahoo domains. The display rule does not alter stored data, email-availability filtering, copied reviews, exports, discovery or sends.

## Send-attempt accounting

Mocked tests and an offline Chromium fixture cover atomic claims, observed and uncertain Bbot clicks, manual required-field checks, repeated clicks, inaccessible tracking, no double-counting, old records and restart preservation. A click is not proof of delivery; manual observation is best effort.

## Boxless inquiry form containers

Offline mocked tests and an optional intercepted Chromium fixture cover a zero-height conventional form whose fields are visible, multiple different forms, duplicate matching forms or field roles, hidden controls, changed selectors and destinations, verification, authorization, and a fresh pre-send recheck. Run the fixture with `BBOT_FIXTURE_CHROMIUM=/path/to/chromium python -m unittest discover -s tests -p 'test_boxless_browser.py' -v`; all browser requests are intercepted and no supplier is contacted. The optional browser tests are skipped if the variable is unset. The fixture is not a live supplier-site test.

## Selected retries

With a stopped campaign, select multiple eligible suppliers (including across filtered views) and retry. Only those records are processed, normal target limits do not exclude them, existing data/history remain, and auto-authorization applies. All statuses and previous send attempts, including observed clicks, are selectable; duplicate sends are possible. The retry grant allows at most one new Bbot attempt per selected supplier and preserves existing history. Any newly recorded attempt blocks another automatic retry without a fresh selection. Verification-required pages still require a human. All live verification and authorization checks remain in force. Interrupt/resume must retain the selected scope and never switch to a full campaign.

Selected retries with a verified saved supplier site first revisit the saved supplier form page; if unavailable, an HTTP error, or no form is found, try contact navigation on the saved homepage. Check that cross-site redirects stop, challenges are not bypassed, duplicate and attempt protections apply, and a mixed selection routes only records without a verified saved website through Made-in-China. The intercepted Chromium fixture covers an authorized saved-page retry and its exact message/send click; all requests are local fixtures, not supplier outreach. Explicitly unverified sites must not use direct retry.

## Preparation failure diagnostics

Offline unit tests cover selector and URL redaction, preflight failures, unsupported probes and diagnostic failure isolation. An intercepted Chromium fixture reproduces a successful field detection followed by an unmatched fresh form scope and verifies saved/fresh selectors, decision-time counts, frame and geometry information, no buyer values, and no send attempt. Diagnostics do not alter preparation or send eligibility; other existing log events are not covered by these redactions.

An intercepted form with an input named `id` verifies real form attributes rather than shadowed DOM properties are used for the selector, and exercises a supported “Contact Us Now” button. Selected-retry tests cover uncertain history, preserved records, observed-click races, authorization, mixed filtering and the visible-eligibility count. Saved-site navigation diagnostics distinguish cross-site blocks, unsafe/non-public DNS, DNS failures and browser network error codes without relaxing the guards.

## Campaign view navigation

The intercepted browser fixture verifies refreshing a campaign, opening its URL directly, Back/Forward and in-app navigation, missing or deleted campaigns, recovery after a temporary API error, and changing views while an earlier request is pending. Only local mocked API requests are used; refresh/navigation does not start a campaign, retry a supplier or submit an inquiry.

## Navigation wait performance

Offline intercepted Chromium fixtures verify that an exact same-tab link to a script-free page completes without the full popup timeout and clicks exactly once. Immediate and delayed popups, JavaScript redirects, inline load handlers, frames, and ambiguous scripted controls retain correct popup resolution and the bounded wait. A delayed form fixture verifies that network-idle protection remains in place. These are local fixtures; actual supplier timings and site behavior were not tested.


## Hybrid landing and supplier-result waits

The optional `test_hybrid_wait_browser.py` intercepted Chromium fixtures cover a persistent request, delayed/replaced search input, redirect, ambiguous inputs, verification, delayed cards on the first and subsequent pages, disappearing or continually changing cards, and safe stops. They make no live requests or sends. Compare results against an authorized controlled site before live use: the one-second card quiet period is a heuristic, not proof that all asynchronous cards or later challenges have loaded. The existing bounded network-idle fallback remains for ambiguous landing controls; supplier forms and send authorization are not accelerated. The one-second stability check may add time per results page even when navigation is faster.


## Timing diagnostics and card extraction

`test_timing.py` verifies nested supplier-scoped timing, pause accounting at checkpoints, errors/cancellation without exception text, storage failure and database-lock isolation, and preservation of the campaign stage. The intercepted Chromium navigation fixture verifies search/readiness events and supplier names in the processing log; the boxless form fixture verifies preparation, send-check and click timings without a live request or real supplier send. Compare the optimized supplier-card snapshot against the earlier individual-read extraction, including 80 cards, hidden and sponsored cards, duplicate profiles and product links. Tests do not prove live-site performance or delivery. `returned` is not a success or delivery signal; nested timing spans overlap and checkpoint pause accounting is approximate.
