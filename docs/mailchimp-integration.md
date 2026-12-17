# Mailchimp integration

Native, server-side sync between the LMS and PPT's Mailchimp account. No Zapier or other middleware.
It keeps contacts in the right Mailchimp audience up to date and can start Mailchimp Customer Journeys
from LMS events.

**Status (2026-12-17):** sync is on in production since 2026-12-11; journeys are off there, and both
are off on dev. Both are **off by default** (site config switches). Members opt in to the newsletter with a checkbox at signup
or in Edit Profile; only members who ticked it are subscribed. Buyers who did not are added as
non-subscribed contacts.

## Architecture

```
doc event (hooks.py)
   -> mailchimp_sync.queue_event()        never raises; no-op unless enabled
      -> frappe.enqueue (short queue, after commit)
         -> mailchimp_sync.process()      background job
            -> route()                    which audience(s)
            -> sync_contact()             create / update contact, tags
            -> trigger_journey()          only if a journey is mapped and enabled
               -> mailchimp.MailchimpClient   every HTTP call
```

This is the same shape as the existing signup webhook (`lms/lms/signup_webhook.py`): the request that
caused the event only queues a job, so a Mailchimp outage, a bad key or a bug in this code cannot
block a signup, a purchase or a lesson.

### Files

| File | What it is |
|---|---|
| `lms/lms/mailchimp.py` | API client: config, auth, error classification, retries, `test_connection()` |
| `lms/lms/mailchimp_sync.py` | Routing, consent rules, contact sync, journey triggers, retry sweep, doc-event handlers |
| `lms/lms/test_mailchimp.py` | Client tests (mocked HTTP) |
| `lms/lms/test_mailchimp_sync.py` | Routing, sync, journey, queue and doc-event tests (in-memory Mailchimp) |
| `lms/lms/profile.py`, `lms/lms/api.py` | Newsletter opt-in: saved at signup (`signup_and_enroll`) and in Edit Profile (`update_profile`) |
| `lms/fixtures/custom_field.json` | `User.marketing_consent` (Check) and `User.marketing_consent_on` (Datetime) |
| `frontend/src/pages/Signup.vue`, `components/Modals/RegisterModal.vue`, `components/Modals/EditProfile.vue`, `lms/templates/includes/register_modal.html` | The checkbox |
| `lms/hooks.py` | `doc_events` for User, LMS Enrollment, LMS Event Registration, LMS Certificate, Community Event Registration; hourly `retry_parked` |
| `lms/lms/ceu_stripe_webhooks.py` | One call so a paid community-event registration syncs once Stripe confirms it |

Schema: two consent fields on User, and two audience checkboxes on LMS Course and LMS Event. No
doctype, table or queue was added:
journey records and parked retries use Frappe's built-in `Integration Request` doctype.

## Configuration

Set in the site's `site_config.json` (`bench --site <site> set-config <key> <value>`). Each key also
falls back to an environment variable of the same name in upper case, which is how the local `.env`
names them.

| Key | Required | Default | Meaning |
|---|---|---|---|
| `mailchimp_api_key` | yes | | Marketing API key. Server-side only. |
| `mailchimp_server_prefix` | no | taken from the key suffix (`us8`) | Data centre. |
| `mailchimp_client_list_id` | yes | | CEU Clients audience id: `a522a95102` ("PPT CEU/Provider Email List") |
| `mailchimp_parent_list_id` | yes | | Parents audience id: `3badad4a70` ("Progressive Pediatric Therapy- Parent News") |
| `mailchimp_sync_enabled` | no | `0` | Master switch for automatic sync. |
| `mailchimp_new_contact_status` | no | `subscribed` | Status for a consenting member's new contact: `subscribed`, `pending` (Mailchimp sends its own confirmation email) or `transactional`. `none` switches creation off. |
| `mailchimp_tags` | no | `["PPT4Ed LMS"]` | Tags put on every contact the LMS syncs. `[]` for none. |
| `mailchimp_journeys_enabled` | no | `0` | Master switch for journey triggers. |
| `mailchimp_journeys` | no | `[]` | Journey mappings, see below. |

**Audience ids are not the numbers in the Mailchimp dashboard URL.** The API needs the id shown under
Audience > Settings > Audience name and defaults (10 characters). The ids first supplied (`827633`,
`839542`) were the dashboard web ids and return 404 from the API. `test_connection()` says so when it
sees a numeric id fail.

There is no `.env.example` in this repo; the app reads site config, not `.env`.

### Connection check

```bash
bench --site <site> execute lms.lms.mailchimp.test_connection
```

Read-only. Reports ping, and for each audience its name, opt-in mode, member count and merge fields.
Never prints the key.

## Audience routing

Decided by the content a member signs up for plus what their account says, never by their email
address. A member can be in both audiences; each is handled independently.

**Content.** Course, resource and event settings have a "Mailchimp Audience" section with two
checkboxes, CEU / Provider and Parents (`mailchimp_ceu`, `mailchimp_parents`). Ticked boxes are exact.
With neither ticked, the content's Audience field decides, then whether it is CEU-bearing (any LMS
event; a paid or CEU-hour course).

**Account.** These add to whatever the content says:

| Signal (existing LMS data) | Audience |
|---|---|
| Profile audience (`User.notification_audience`) is Healthcare Professionals or Educators | CEU Clients |
| A professional license type or number is on file | CEU Clients |
| Active CEU Membership (Professional or Individual-Business) or active Company Member | CEU Clients |
| Profile audience is Parents / Caregivers | Parents |
| Guardian on a community event registration | Parents |

A professional who downloads a parent resource is in both audiences.

When neither says anything (for example a bare `/lms/signup` with no audience chosen), the member is
added to **neither** audience.

Not used as a signal: email domain, and the automatic PPT Employee membership.

## Contact sync rules

Endpoint: `PUT /lists/{list_id}/members/{md5(lowercase email)}` to create, `PATCH` to update.

- **Fields sent:** email, first name (`FNAME`), last name (`LNAME`), and for the CEU audience the
  license type (OT / PT / SLP) into the existing "Provider Type" merge field. Fields are looked up by
  name in the audience first; one that does not exist is not sent and nothing is ever created.
- **Never sent:** community-event attendee (child) rows, phone, address, license number or state,
  payment data, course progress. The Parents audience has patient merge fields (DOB, type, age,
  insurance); the LMS does not read or write them.
- A blank LMS value never overwrites a Mailchimp value. Provider Type is only filled when blank.
- **Unsubscribed, cleaned and archived contacts are never written to**, not even their name or tags.
- The LMS cannot resubscribe anyone. It only sets `status` on an existing contact to opt in a
  non-subscribed one who has ticked the box, or to unsubscribe one who unticked it.
- **Subscribing needs consent.** A member whose `User.marketing_consent` is ticked is created as
  `subscribed` (both audiences are single opt-in); set `mailchimp_new_contact_status` to `pending` for a Mailchimp confirmation email instead.
- **Buyers without consent are added as non-subscribed** (`transactional`). This applies to course
  and resource enrollments and event registrations, free or paid. They get no marketing email and
  cannot enter a journey, but they do count toward the Mailchimp plan's contact limit. If they tick
  the box later they are subscribed in every audience they are in.
- On any other event a member without consent is not created. If they are already in the audience,
  their name and tag are still kept up to date.
- **Withdrawing consent** (unticking the box in Edit Profile) unsubscribes the member in both
  audiences.
- Ticking the box again after unsubscribing does **not** resubscribe through the API; Mailchimp
  requires the person to rejoin through a Mailchimp form.
- Someone who used the unsubscribe link on an LMS email (`Email Unsubscribe`, global) is not created.
- Running the same sync twice makes no second write.
- A changed email address creates or updates the new address. The old contact is left as it is.

## Newsletter consent

- Checkbox, unticked by default: "Email me the PPT4Ed newsletter with new courses, events and
  resources. You can unsubscribe at any time."
- Shown on the `/lms/signup` page, the Vue register modal, the register modal on public course and
  event landing pages, and in Edit Profile (own profile only).
- Stored on User as `marketing_consent` with `marketing_consent_on`, the time of the latest opt-in.
- Only the member can change it. An admin editing someone's profile cannot opt them in or out.
- Not covered: PPT staff signups that go through email verification (they can opt in from Edit
  Profile), the legacy `/signup` Frappe form, and the community-event guest RSVP form. Community-event
  guardians are never created in Mailchimp.
- Existing members have no consent recorded. They are not subscribed until they tick the box in Edit
  Profile; their next purchase or content signup adds them as non-subscribed.

## LMS events

| Event | Raised from | Wired |
|---|---|---|
| `account_registration` | User `after_insert` | yes |
| `profile_updated` | User `on_update`, when name, email, audience or license changed | yes |
| `course_enrollment` / `resource_signup` | LMS Enrollment `after_insert` (not event-driven enrollments) | yes |
| `event_registration` | LMS Event Registration `after_insert` | yes |
| `community_event_registration` | Community Event Registration, free on insert, paid on Stripe confirmation | yes |
| `course_started` | LMS Enrollment progress leaves 0 | yes |
| `course_completed` | LMS Enrollment progress reaches 100 | yes |
| `certificate_earned` | LMS Certificate `after_insert` | yes |
| `course_purchase` | needs a call from the Stripe checkout handler | no |
| `course_inactivity` | needs a daily scheduler job | no |

Every wired event syncs the contact. A journey is only triggered when one is mapped to that event.

## Customer Journeys

`mailchimp_sync.trigger_journey(journey_id, step_id, email, audience)` calls
`POST /customer-journeys/journeys/{journey_id}/steps/{step_id}/actions/trigger` and expects 204.

Before triggering it: finds the audience, uses the freshly synced contact, requires status
`subscribed`, and checks the contact has not been through this step already.

### Adding a journey

One entry in site config, no code:

```bash
bench --site <site> set-config -p mailchimp_journeys \
  '[{"event": "course_completed", "audience": "ceu", "journey_id": 3964, "step_id": 39080}]'
bench --site <site> set-config mailchimp_journeys_enabled 1
```

- `event`: one of the events above. `audience`: `ceu` or `parents`.
- Optional `"item": "<course, resource or event id>"` limits it to one piece of content.
- Optional `"disabled": 1` parks an entry.
- A malformed entry is ignored.

The journey the client supplied (`3964` / `39080`) is **not mapped anywhere**. The example above is
an illustration, not a decision.

### At most once

- An `Integration Request` row named `mailchimp-journey-<journey>-<step>-<contact hash>` is inserted
  before the call. Its primary key makes that atomic, so two jobs cannot both trigger.
- After a 204 the contact gets the tag `LMS journey <journey>-<step>`. That tag is the permanent
  record, because Frappe clears `Integration Request` rows after 90 days.

| Row status | Meaning | What happens next |
|---|---|---|
| Queued | Trigger in flight (or the worker died mid-call) | Never retried automatically |
| Completed | Mailchimp answered 204 | Never triggered again |
| Failed | Definitely not enrolled (4xx, rate limit, request never sent) | May be claimed again |
| Cancelled | Outcome unknown (timeout, dropped connection, 5xx) | Never retried. An Error Log entry asks a person to check Mailchimp; deleting the row allows another attempt |

## Errors and retries

| Failure | Class | Handling |
|---|---|---|
| 429, connect timeout, connection refused | temporary | 3 attempts in the job (1s, 3s, or `Retry-After` capped at 30s), then parked |
| Read timeout, dropped connection, 5xx | temporary, ambiguous | Retried for reads and contact writes (idempotent). **Not** retried for a journey trigger |
| 401 / 403 | permanent (auth) | Error Log, dropped |
| Other 4xx | permanent | Error Log, dropped; the other audience still syncs |
| Missing key or list id | permanent (config) | Nothing queued / audience reported as not configured |

A parked job is an `Integration Request` row (service "Mailchimp Retry"). The hourly
`retry_parked` scheduler job runs it again, up to 5 times, then marks it Failed and writes an Error
Log.

Logging: outcomes go to `logs/mailchimp.log` with contacts shown as their Mailchimp hash; failures go
to Error Log with email addresses scrubbed. The API key is sent as basic auth and appears in no URL,
log or return value.

Rate limits: Mailchimp allows 10 simultaneous connections per key. Jobs run one per worker on the
short queue, each making 2 to 4 calls, well inside that.

## Tests

`bench --site <site> run-tests --module lms.lms.test_mailchimp` and
`--module lms.lms.test_mailchimp_sync` (toggle `allow_tests` around the run on dev). 75 tests, all
against mocked HTTP, plus consent tests in `lms.lms.test_profile`: authentication, invalid credentials, missing configuration, both audience ids,
routing, contact creation and update, consent and status handling, unsubscribed / cleaned / archived
protection, idempotency, duplicate-event prevention, journey success and each failure class, rate
limiting, and that no handler or job can raise.

Checked against the live account with read-only requests on 2026-12-11: ping, both audiences, their
merge fields and tags. No contact was created, changed or triggered.

## Production activation

1. Answer the open questions below.
2. Deploy the code (`/deploy-prod`). It needs `migrate` (two User custom fields), a frontend build
   (the checkbox), and because `hooks.py` changed: `bench clear-cache`, then restart backend,
   scheduler and both queue workers.
3. `set-config` the API key and both audience ids; run `test_connection`.
4. `set-config mailchimp_sync_enabled 1`.
5. For journeys: add the mapping, then `set-config mailchimp_journeys_enabled 1`.

Enabling does not import existing users. Each member syncs the next time they raise an event. A
backfill would be a separate, approved one-off.

Do not enable sync on dev against these audiences: dev has test accounts and they would land in the
client's real lists.

## Open questions for the client

1. **Consent wording and existing members.** Is the checkbox text right? Existing members have no
   consent on record: should they get an in-app prompt, or is Edit Profile enough?
2. **Journey 3964 / step 39080.** Which audience is it built on, and which LMS event should start it?
3. **Educators.** They are routed to the CEU audience (it has an "Educator" tag). Correct?
4. **PPT staff.** Should staff accounts be kept out of both audiences? Today they follow the same
   rules as everyone else.
5. **Community-event guardians.** They RSVP as guests. Should they go to the Parents audience at all?
6. **Tags.** Is a "PPT4Ed LMS" tag on synced contacts wanted, and should it be called that?
7. **Existing users.** Is a one-time backfill of current LMS members wanted once consent is settled?
