# Ghostless toolbar

## Install in Chrome or Edge

Open `chrome://extensions` or `edge://extensions`, enable Developer mode and choose
**Load unpacked** → the repository's `extension` folder. The popup can disable
badges or switch between the two hosted Ghostless origins. The extension needs
a live index running this API. It does not sign in or submit applications.
See [extension privacy](https://getghostless.vercel.app/privacy#chrome-extension).

## Save a listing

**Save job** uses the current listing. **Save link** uses a pasted public ATS link
without requesting an X-Ray. Review the public title, company and optional location,
then choose **Save job**. An exact X-Ray match can suggest a title and company;
you can enter them yourself even if the lookup fails. Saving is not applying.

**Saved jobs** lists up to 100 jobs in this browser profile (`chrome.storage.local`).
**Mark applied** records your own report and warns on repeat visits. **Undo applied**
corrects it. **Remove** deletes the job and its marker. A duplicate cannot overwrite
the original. Ghostless does not detect applications on other devices, in Tracker or
under a different posting ID. It never infers an application from a visit or fill.

## Tracker handoff

**Export for Tracker** downloads `ghostless-saved-jobs.json` locally. Select that file
in Tracker to import. There is no automatic sync or upload. Applied markers are
not exported. Export and remove entries to make space; no jobs are evicted.
Treat downloaded copies separately from extension storage.

Choose **Tracker → Import Chrome saves** in the live index and review the jobs.
Imports do not fetch links, duplicate existing postings or overwrite private notes.
When Discover finds the same ATS, board and posting ID, its stage opens the
original Tracker entry. Local hiding follows that entry, even if the feed uses
a different link format. The imported copy stays unverified and keeps its notes.

```json
{"format":"ghostless-saved-jobs","version":1,"jobs":[{"title":"Engineer","company":"Example","url":"https://job-boards.greenhouse.io/example/jobs/42","location":"Remote"}]}
```

The UTF-8 JSON contains 1-100 listings. Title (200 characters) and company (120)
are required; location (120) is omitted if blank. Identity is provider, board
(case-insensitive) and posting ID, not a title match. Only direct HTTPS paths
are supported. Query strings, fragments and application suffixes are never saved.

| Provider | Accepted URL path | Contact fill |
| --- | --- | --- |
| `boards.greenhouse.io`, `job-boards.greenhouse.io` | `/{board}/jobs/{number}`; saved on `job-boards.greenhouse.io` | First name, last name, email, phone |
| `jobs.lever.co` | `/{board}/{uuid}` or its `/apply` page | Full name, email, phone on `/apply` only |
| `jobs.ashbyhq.com` | `/{board}/{uuid}` or its `/application` page | Manual |
| `jobs.smartrecruiters.com` | `/{board}/{number}` with optional `-title`; saved without the title suffix | Manual |

LinkedIn Jobs, Indeed and Workday remain read-only X-Ray surfaces. Follow the
employer's link to a supported listing. Existing badge and X-Ray lookups still
use the selected Ghostless API for public listing signals. Dates are not proof
of hiring or closure. Saved entries and contact details do not go to that API.

## Contact fill

Scroll to the application, open the toolbar and select **Review contact fill**.
Type values in the popup, choose **Review values**, check each approved value,
then **Fill approved fields**. Editing clears approvals. Cancel or close to discard.
Contact details are not stored. The site can read values as soon as they are
filled. **Check the application and submit it yourself.**

Only recognizable, visible, empty text, email and telephone inputs with matching
English labels on a single supported top-level application form qualify. No
profile lookup, sign-in fields, files, demographic fields or questionnaire answers.
Embedded, hidden, completed or ambiguous fields stay manual. A changed tab, route
or form cancels review. If the site redraws or changes an earlier approved value
during fill, the popup warns instead of reporting success. Check any values already
inserted before starting again. Jobs marked applied cannot be filled.

Hosted Chromium coverage: `python -m pytest -q tests/test_extension_journey.py tests/test_ext_api.py`
with Playwright installed. The journey uses routed synthetic pages, mocked Chrome
APIs and fixture responses, not an installed extension or live application.

For lookup limits and allowed extension origins, see the
[extension API reference](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#browser-extension-api).
