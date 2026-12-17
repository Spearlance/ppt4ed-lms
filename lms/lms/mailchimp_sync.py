"""Keeps Mailchimp in step with the LMS: who goes in which audience, what is
written to a contact, and which Customer Journeys an LMS event starts.

The API calls themselves live in `lms.lms.mailchimp`. This file holds the
rules. See docs/mailchimp-integration.md for the operator's view.

Shape of a sync, the same as the signup webhook next door:

    doc event (hooks.py) -> queue_event() -> background job process()

`queue_event` never raises and does nothing unless `mailchimp_sync_enabled`
is set, so a Mailchimp outage, a bad key or a bug here cannot block a signup,
a purchase or a lesson. The job runs after the transaction commits.

Routing. There are two audiences, CEU clients and parents, and a member can be
in both. What they signed up for and what they told the LMS decide it, never
their address:

* The content they signed up for: the Mailchimp boxes ticked in its settings.
  With neither ticked, its Audience field, or CEU-bearing content.

* CEU: they chose Healthcare Professionals or Educators as their audience,
  have a professional license on file, or hold an active CEU membership.
* Parents: they chose Parents / Caregivers, or they registered a family for a
  community event.
* When neither the content nor the account says anything, the member goes
  nowhere.

Consent. Only a member who ticked the newsletter box
(`User.marketing_consent`, set at signup or in Edit Profile) is subscribed.
Someone who buys or signs up for content without ticking it is still added,
as a non-subscribed ("transactional") contact that gets no marketing email,
and is subscribed if they tick the box later. Any other event without consent
only keeps existing contacts up to date. When a member unticks the box they
are unsubscribed in both audiences. Nothing here can resubscribe anyone, and
an unsubscribed, cleaned or archived contact is never written to.

Journeys. `mailchimp_journeys` maps an LMS event and an audience to a journey
step. It is empty by default and gated by `mailchimp_journeys_enabled`, so
nothing is triggered until both are set. A contact enters a given journey step
at most once: an `Integration Request` row is the lock and the record of a
trigger in flight, and a tag on the Mailchimp contact is the permanent mark
(Frappe clears Integration Request rows after 90 days).
"""

import hashlib
import json

import frappe
from frappe.utils import cint, flt

from lms.lms.mailchimp import (
	AUDIENCE_CEU,
	AUDIENCE_PARENTS,
	MailchimpClient,
	MailchimpError,
	MailchimpPermanentError,
	MailchimpTemporaryError,
	conf,
	get_list_id,
	is_configured,
	scrub,
	subscriber_hash,
)

PARENT_AUDIENCE = "Parents / Caregivers"
PROFESSIONAL_AUDIENCES = ("Healthcare Professionals", "Educators")

# Every LMS event a journey can be mapped to. The first group is wired to a
# doc event below. The second is named so config can refer to it, but nothing
# raises it yet: each needs its own trigger point (see the docs).
EVENTS = (
	"account_registration",
	"profile_updated",
	"course_enrollment",
	"resource_signup",
	"event_registration",
	"community_event_registration",
	"course_started",
	"course_completed",
	"certificate_earned",
)
UNWIRED_EVENTS = ("course_purchase", "course_inactivity")

# Buying or signing up for content adds the member with or without newsletter
# consent. Without it they are added as NON_SUBSCRIBED.
SIGNUP_EVENTS = ("course_enrollment", "resource_signup", "event_registration")
NON_SUBSCRIBED = "transactional"

NEW_CONTACT_STATUSES = ("subscribed", "pending", "transactional")
# Statuses the LMS must leave completely alone.
PROTECTED_STATUSES = ("unsubscribed", "cleaned", "archived")
DEFAULT_TAGS = ("PPT4Ed LMS",)
# Mailchimp merge field (by its display name) that takes the license type.
PROVIDER_TYPE_FIELD = "provider type"
PROFILE_FIELDS = (
	"first_name",
	"last_name",
	"email",
	"notification_audience",
	"license_type",
	"professional_license_number",
	"marketing_consent",
)
# Raised when a member unticks the newsletter box. Not a journey event.
CONSENT_WITHDRAWN = "consent_withdrawn"

JOURNEY_SERVICE = "Mailchimp Journey"
RETRY_SERVICE = "Mailchimp Retry"
MAX_PARKED_ATTEMPTS = 5
MERGE_TAG_CACHE_SECONDS = 3600


# -- settings ---------------------------------------------------------------


def sync_enabled():
	return bool(cint(conf("mailchimp_sync_enabled", 0))) and is_configured()


def journeys_enabled():
	return bool(cint(conf("mailchimp_journeys_enabled", 0)))


def new_contact_status():
	"""Status given to a consenting member's new contact. "subscribed" unless
	site config says otherwise ("pending" for Mailchimp's own confirmation
	email); any other value, such as "none", switches creation off."""
	status = str(conf("mailchimp_new_contact_status", "subscribed")).strip().lower()
	return status if status in NEW_CONTACT_STATUSES else ""


def contact_tags():
	tags = conf("mailchimp_tags", None)
	if tags is None:
		return list(DEFAULT_TAGS)
	if isinstance(tags, str):
		tags = tags.split(",")
	return [str(tag).strip() for tag in tags if str(tag).strip()]


def configured_journeys():
	"""Valid entries of `mailchimp_journeys`. A malformed entry is dropped,
	never guessed at."""
	entries = conf("mailchimp_journeys", None) or []
	if isinstance(entries, str):
		try:
			entries = json.loads(entries)
		except ValueError:
			return []

	journeys = []
	for entry in entries if isinstance(entries, list) else []:
		if not isinstance(entry, dict) or cint(entry.get("disabled")):
			continue
		event, audience = entry.get("event"), entry.get("audience")
		journey_id, step_id = cint(entry.get("journey_id")), cint(entry.get("step_id"))
		if event not in EVENTS + UNWIRED_EVENTS or audience not in (AUDIENCE_CEU, AUDIENCE_PARENTS):
			continue
		if journey_id <= 0 or step_id <= 0:
			continue
		journeys.append(
			{
				"event": event,
				"audience": audience,
				"journey_id": journey_id,
				"step_id": step_id,
				# Optional: only for this course, resource or event.
				"item": str(entry.get("item") or "").strip(),
			}
		)
	return journeys


# -- routing ----------------------------------------------------------------


def route(account, item=None):
	"""Which audiences a member belongs in, as {audience: reason}.

	The content they signed up for always counts, and the account can add the
	other audience: a therapist who takes a parent handout belongs in both.
	Empty means unclear, and an unclear member is added nowhere.
	"""
	account = account or {}
	audiences = _route_item(item or {})

	chosen = account.get("notification_audience")
	if chosen == PARENT_AUDIENCE:
		audiences.setdefault(AUDIENCE_PARENTS, "chose Parents / Caregivers")
	elif chosen in PROFESSIONAL_AUDIENCES:
		audiences.setdefault(AUDIENCE_CEU, f"chose {chosen}")

	if account.get("license_type") or account.get("professional_license_number"):
		audiences.setdefault(AUDIENCE_CEU, "professional license on file")
	if account.get("ceu_member"):
		audiences.setdefault(AUDIENCE_CEU, "active CEU membership")
	if account.get("community_guardian"):
		audiences.setdefault(AUDIENCE_PARENTS, "registered a family for a community event")

	return audiences


def _route_item(item):
	# The boxes in the content's settings are exact: once either is ticked,
	# nothing about the content is inferred.
	ticked = {}
	if item.get("mailchimp_ceu"):
		ticked[AUDIENCE_CEU] = "content is set to the CEU audience"
	if item.get("mailchimp_parents"):
		ticked[AUDIENCE_PARENTS] = "content is set to the Parents audience"
	if ticked:
		return ticked

	audience = item.get("audience")
	if audience == PARENT_AUDIENCE:
		return {AUDIENCE_PARENTS: "signed up for parent content"}
	if audience in PROFESSIONAL_AUDIENCES:
		return {AUDIENCE_CEU: f"signed up for {audience} content"}
	if item.get("ceu_bearing"):
		return {AUDIENCE_CEU: "signed up for CEU content"}
	return {}


# -- contact sync -----------------------------------------------------------


def sync_contact(contact, audiences, client=None):
	"""Create or update one contact in each audience it was routed to.

	Returns {audience: {"outcome": ..., "status": ..., "member": ...}}.
	Idempotent: running it twice writes nothing the second time. Raises
	MailchimpTemporaryError when Mailchimp cannot be reached; a refusal is
	logged and reported as that audience's outcome.
	"""
	results = {}
	if not audiences:
		return results

	client = client or MailchimpClient()
	for audience in audiences:
		list_id = get_list_id(audience)
		if not list_id:
			results[audience] = {"outcome": "audience_not_configured", "status": None}
			continue
		try:
			results[audience] = _sync_to_list(client, audience, list_id, contact)
		except MailchimpPermanentError as error:
			# Refused for this audience (a bad list id, an address Mailchimp
			# will not take). The other audience still gets its turn.
			results[audience] = {"outcome": f"refused_{error.status or 'config'}", "status": None}
			frappe.log_error(
				title=f"Mailchimp refused a contact sync ({audience})",
				message=f"{type(error).__name__}: {error}",
			)
	return results


def _sync_to_list(client, audience, list_id, contact):
	email = contact["email"]
	member = client.get_member(list_id, email)
	wanted = _merge_fields(client, audience, list_id, contact)

	if member is None:
		consent = contact.get("marketing_consent")
		if not consent and not contact.get("signed_up"):
			return {"outcome": "skipped_no_consent", "status": None}
		status = new_contact_status()
		if not status:
			return {"outcome": "skipped_creation_disabled", "status": None}
		if not consent:
			status = NON_SUBSCRIBED
		if _opted_out_in_lms(email):
			return {"outcome": "skipped_opted_out_in_lms", "status": None}
		member = client.upsert_member(list_id, email, status, wanted) or {"status": status}
		outcome = "created"
	else:
		if member.get("status") in PROTECTED_STATUSES:
			return {"outcome": f"skipped_{member['status']}", "status": member["status"]}

		current = member.get("merge_fields") or {}
		changes = {}
		for tag, value in wanted.items():
			# Provider Type is the client's own data: fill a blank, never overwrite.
			fill_only = tag not in ("FNAME", "LNAME")
			if str(current.get(tag) or "") == value or (fill_only and current.get(tag)):
				continue
			changes[tag] = value
		if changes:
			client.update_member(list_id, email, changes)
		outcome = "updated" if changes else "unchanged"
		if _subscribe_if_now_consenting(client, list_id, contact, member):
			outcome = "subscribed"

	existing = {tag.get("name") for tag in member.get("tags") or []}
	missing = [tag for tag in contact_tags() if tag not in existing]
	if missing:
		client.update_tags(list_id, email, add=missing)
		if outcome == "unchanged":
			outcome = "updated"

	return {"outcome": outcome, "status": member.get("status"), "member": member}


def _subscribe_if_now_consenting(client, list_id, contact, member):
	"""Someone added without consent who has since ticked the newsletter box.
	Only a non-subscribed contact qualifies, never one who unsubscribed."""
	if not contact.get("marketing_consent") or member.get("status") != NON_SUBSCRIBED:
		return False
	status = new_contact_status()
	if status in ("", NON_SUBSCRIBED) or _opted_out_in_lms(contact["email"]):
		return False
	client.subscribe_member(list_id, contact["email"], status)
	member["status"] = status
	return True


def subscribe_existing(contact, audiences, client):
	"""The same, for audiences the member's account does not route to: content
	they bought earlier put them there. Returns {audience: outcome}."""
	results = {}
	for audience in audiences:
		list_id = get_list_id(audience)
		member = client.get_member(list_id, contact["email"]) if list_id else None
		if member and _subscribe_if_now_consenting(client, list_id, contact, member):
			results[audience] = "subscribed"
	return results


def _merge_fields(client, audience, list_id, contact):
	"""Only fields the audience already has, and only values we hold. A blank
	LMS value is left out so it cannot wipe what Mailchimp has."""
	tags = _merge_tags(client, list_id)
	fields = {}
	if "FNAME" in tags.values() and contact.get("first_name"):
		fields["FNAME"] = contact["first_name"]
	if "LNAME" in tags.values() and contact.get("last_name"):
		fields["LNAME"] = contact["last_name"]

	provider_tag = tags.get(PROVIDER_TYPE_FIELD)
	license_type = contact.get("license_type")
	if audience == AUDIENCE_CEU and provider_tag and license_type and license_type != "Other":
		fields[provider_tag] = license_type
	return fields


def _merge_tags(client, list_id):
	"""{lower-cased field name: merge tag} for an audience, cached for an hour."""
	key = f"mailchimp_merge_tags:{list_id}"
	try:
		cached = frappe.cache.get_value(key)
	except Exception:
		cached = None
	if cached is not None:
		return cached

	tags = {
		str(field.get("name") or "").strip().lower(): field.get("tag")
		for field in client.get_merge_fields(list_id)
		if field.get("tag")
	}
	try:
		frappe.cache.set_value(key, tags, expires_in_sec=MERGE_TAG_CACHE_SECONDS)
	except Exception:
		pass
	return tags


def _opted_out_in_lms(email):
	"""Someone who used the unsubscribe link on an LMS email."""
	return bool(frappe.db.exists("Email Unsubscribe", {"email": email, "global_unsubscribe": 1}))


def unsubscribe_contact(email, client=None):
	"""The member withdrew consent: stop marketing email in every audience,
	whichever one they were routed to. Returns {audience: outcome}."""
	client = client or MailchimpClient()
	results = {}
	for audience in (AUDIENCE_CEU, AUDIENCE_PARENTS):
		list_id = get_list_id(audience)
		if not list_id:
			continue
		member = client.get_member(list_id, email)
		if not member:
			results[audience] = "absent"
		elif member.get("status") in ("subscribed", "pending"):
			client.unsubscribe_member(list_id, email)
			results[audience] = "unsubscribed"
		else:
			results[audience] = f"left_{member.get('status')}"
	return results


# -- journeys ---------------------------------------------------------------


def journey_marker(journey_id, step_id):
	return f"LMS journey {int(journey_id)}-{int(step_id)}"


def _ledger_name(journey_id, step_id, email):
	return f"mailchimp-journey-{int(journey_id)}-{int(step_id)}-{subscriber_hash(email)}"


def trigger_journey(journey_id, step_id, email, audience, lms_event="manual", client=None, member=None):
	"""Put one contact into a Customer Journey step, at most once ever.

	`member` is the contact as `sync_contact` returned it; without it the
	contact is read from Mailchimp. Returns an outcome string and records it.
	Never raises for a Mailchimp failure, with one exception: a failure that
	is temporary and provably enrolled nobody is re-raised so the calling job
	can be parked and tried again.

	Commits, so call it from a background job, not from inside a request.
	"""
	client = client or MailchimpClient()
	list_id = get_list_id(audience)
	if not list_id:
		return _journey_done(journey_id, step_id, email, lms_event, "audience_not_configured")

	if member is None:
		member = client.get_member(list_id, email)
	if not member or member.get("status") != "subscribed":
		status = member.get("status") if member else "absent"
		return _journey_done(journey_id, step_id, email, lms_event, f"not_eligible_{status}")

	marker = journey_marker(journey_id, step_id)
	if marker in {tag.get("name") for tag in member.get("tags") or []}:
		return _journey_done(journey_id, step_id, email, lms_event, "already_triggered")

	name = _ledger_name(journey_id, step_id, email)
	if not _claim(name, journey_id, step_id, email, lms_event):
		return _journey_done(journey_id, step_id, email, lms_event, "already_claimed")

	try:
		client.trigger_journey(journey_id, step_id, email)
	except MailchimpTemporaryError as error:
		if error.ambiguous:
			# Mailchimp may have enrolled them. Trying again could send the
			# whole journey twice, so this one waits for a person to look.
			_settle(name, "Cancelled", f"ambiguous, not retried: {error}")
			frappe.log_error(
				title="Mailchimp journey trigger outcome unknown",
				message=f"{name}\n{error}\nCheck the journey in Mailchimp. Delete this "
				"Integration Request to allow another attempt.",
			)
			return _journey_done(journey_id, step_id, email, lms_event, "ambiguous")
		_settle(name, "Failed", f"temporary: {error}")
		raise
	except MailchimpError as error:
		_settle(name, "Failed", f"permanent: {error}")
		frappe.log_error(title="Mailchimp journey trigger refused", message=f"{name}\n{error}")
		return _journey_done(journey_id, step_id, email, lms_event, "refused")

	_settle(name, "Completed")
	try:
		client.update_tags(list_id, email, add=[marker])
	except MailchimpError as error:
		# The ledger row still blocks a repeat for 90 days.
		frappe.log_error(title="Mailchimp journey marker tag not set", message=f"{name}\n{error}")
	return _journey_done(journey_id, step_id, email, lms_event, "triggered")


def _journey_done(journey_id, step_id, email, lms_event, outcome):
	_log(
		"journey",
		lms_event=lms_event,
		journey=f"{journey_id}/{step_id}",
		contact=subscriber_hash(email),
		outcome=outcome,
	)
	return outcome


def _claim(name, journey_id, step_id, email, lms_event):
	"""Take the right to trigger. The row's primary key makes this atomic, so
	two jobs for the same contact and step cannot both get it."""
	try:
		doc = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": JOURNEY_SERVICE,
				"status": "Queued",
				"is_remote_request": 1,
				"request_id": name,
				"request_description": f"Journey {journey_id} step {step_id} on {lms_event}"[:140],
				"data": json.dumps({"journey_id": journey_id, "step_id": step_id, "lms_event": lms_event}),
			}
		)
		doc.flags._name = name
		doc.insert(ignore_permissions=True, set_name=name)
		frappe.db.commit()
		return True
	except frappe.DuplicateEntryError:
		frappe.db.rollback()

	# Only a definite failure enrolled nobody. Queued means another job is
	# mid-call (or died there), Cancelled means unknown, Completed means done.
	status = frappe.db.get_value("Integration Request", name, "status", for_update=True)
	if status != "Failed":
		frappe.db.rollback()
		return False
	frappe.db.set_value("Integration Request", name, {"status": "Queued", "error": ""})
	frappe.db.commit()
	return True


def _settle(name, status, error=""):
	frappe.db.set_value("Integration Request", name, {"status": status, "error": error})
	frappe.db.commit()


# -- one LMS event ----------------------------------------------------------


def handle_event(lms_event, contact, account, item=None, client=None):
	"""Route, sync, then start any journey mapped to this event.

	Returns {"audiences": ..., "sync": ..., "journeys": ...} for the log.
	"""
	item = item or {}
	audiences = route(account, item)
	result = {"audiences": audiences, "sync": {}, "journeys": []}
	opted_in = lms_event == "profile_updated" and contact.get("marketing_consent")
	if not audiences and not opted_in:
		return result

	client = client or MailchimpClient()
	if opted_in:
		others = [a for a in (AUDIENCE_CEU, AUDIENCE_PARENTS) if a not in audiences]
		result["sync"] = subscribe_existing(contact, others, client)
	contact = {**contact, "signed_up": lms_event in SIGNUP_EVENTS}
	synced = sync_contact(contact, audiences, client=client)
	result["sync"].update({audience: row["outcome"] for audience, row in synced.items()})

	if not journeys_enabled():
		return result

	for journey in configured_journeys():
		if journey["event"] != lms_event or journey["audience"] not in synced:
			continue
		if journey["item"] and journey["item"] != item.get("id"):
			continue
		member = synced[journey["audience"]].get("member")
		if not member:
			# Not in the audience, or protected: nothing to enrol.
			continue
		outcome = trigger_journey(
			journey["journey_id"],
			journey["step_id"],
			contact["email"],
			journey["audience"],
			lms_event=lms_event,
			client=client,
			member=member,
		)
		result["journeys"].append(f"{journey['journey_id']}/{journey['step_id']}:{outcome}")
	return result


def queue_event(lms_event, member=None, source_doctype=None, source_name=None):
	"""Schedule the sync for one LMS event. Never raises."""
	try:
		if not sync_enabled():
			return
		# Bulk imports, patches and installs create rows nobody signed up for.
		if frappe.flags.in_import or frappe.flags.in_migrate or frappe.flags.in_install:
			return
		# A test run must never write to a real audience.
		if _in_test():
			return

		_enqueue(
			{
				"lms_event": lms_event,
				"member": member,
				"source_doctype": source_doctype,
				"source_name": source_name,
			}
		)
	except Exception:
		frappe.log_error(title="Mailchimp sync not queued")


def _in_test():
	return bool(getattr(frappe, "in_test", False) or frappe.flags.in_test)


def _job_key(kwargs):
	return hashlib.md5(json.dumps(kwargs, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _enqueue(kwargs, retry_of=None):
	frappe.enqueue(
		"lms.lms.mailchimp_sync.process",
		queue="short",
		enqueue_after_commit=True,
		retry_of=retry_of,
		**kwargs,
	)


def process(lms_event, member=None, source_doctype=None, source_name=None, retry_of=None):
	"""Background job for one LMS event. Never raises."""
	kwargs = {
		"lms_event": lms_event,
		"member": member,
		"source_doctype": source_doctype,
		"source_name": source_name,
	}
	try:
		if not sync_enabled():
			return

		contact, account, item = _load(member, source_doctype, source_name)
		if contact and lms_event == CONSENT_WITHDRAWN:
			# Read again here, not at queue time: if they ticked the box
			# again before this job ran, there is nothing to undo.
			if not contact["marketing_consent"]:
				outcome = unsubscribe_contact(contact["email"])
				_log("consent", contact=subscriber_hash(contact["email"]), outcome=outcome)
		elif contact:
			result = handle_event(lms_event, contact, account, item)
			_log(
				"sync",
				lms_event=lms_event,
				contact=subscriber_hash(contact["email"]),
				audiences=result["audiences"],
				outcome=result["sync"],
				journeys=result["journeys"],
			)
		if retry_of:
			_settle(retry_of, "Completed")
	except MailchimpTemporaryError as error:
		_park(kwargs, error, retry_of)
	except MailchimpError as error:
		# A bad key, a bad list id, a refused contact: the same call would
		# fail the same way, so it is logged and dropped.
		if retry_of:
			_settle(retry_of, "Failed", f"permanent: {error}")
		frappe.log_error(
			title=f"Mailchimp sync failed for {lms_event}",
			message=f"{type(error).__name__}: {error}\n{source_doctype or 'User'} {source_name or ''}",
		)
	except Exception:
		frappe.log_error(title=f"Mailchimp sync crashed for {lms_event}", message=scrub(frappe.get_traceback()))


def _log(kind, **values):
	"""logs/mailchimp.log. Contacts appear as their Mailchimp hash, not their address."""
	try:
		logger = frappe.logger("mailchimp", allow_site=True, file_count=10)
		# Frappe's default level is ERROR outside a dev server, which would
		# drop every outcome line and leave an empty file.
		logger.setLevel("INFO")
		logger.info({"kind": kind, **values})
	except Exception:
		pass


# -- retry of temporary failures --------------------------------------------


def _park(kwargs, error, retry_of=None):
	"""Mailchimp was down or rate limiting. Leave a note for the hourly retry
	rather than hold a worker or lose the sync."""
	try:
		frappe.db.rollback()
		name = retry_of or f"mailchimp-retry-{_job_key(kwargs)}"
		row = frappe.db.get_value("Integration Request", name, ["data"], as_dict=True)
		attempts = (json.loads(row.data or "{}").get("attempts", 0) if row else 0) + 1
		data = json.dumps({"kwargs": kwargs, "attempts": attempts})
		gave_up = attempts >= MAX_PARKED_ATTEMPTS
		values = {"status": "Failed" if gave_up else "Queued", "data": data, "error": f"temporary: {error}"}

		if row:
			frappe.db.set_value("Integration Request", name, values)
		else:
			doc = frappe.get_doc(
				{
					"doctype": "Integration Request",
					"integration_request_service": RETRY_SERVICE,
					"is_remote_request": 1,
					"request_id": name,
					"request_description": f"Retry {kwargs.get('lms_event')}"[:140],
					**values,
				}
			)
			doc.flags._name = name
			doc.insert(ignore_permissions=True, set_name=name)
		frappe.db.commit()

		if gave_up:
			frappe.log_error(
				title=f"Mailchimp sync gave up for {kwargs.get('lms_event')}",
				message=f"{name}\n{attempts} attempts\n{error}",
			)
	except Exception:
		frappe.log_error(title="Mailchimp retry not recorded", message=scrub(frappe.get_traceback()))


def retry_parked():
	"""Hourly: run again every sync that hit a temporary failure. Never raises."""
	try:
		if not sync_enabled():
			return
		rows = frappe.get_all(
			"Integration Request",
			filters={"integration_request_service": RETRY_SERVICE, "status": "Queued"},
			fields=["name", "data"],
			order_by="creation asc",
			limit=200,
		)
		for row in rows:
			try:
				kwargs = json.loads(row.data or "{}").get("kwargs") or {}
				if kwargs.get("lms_event"):
					_enqueue(kwargs, retry_of=row.name)
			except Exception:
				frappe.log_error(title=f"Mailchimp retry not queued: {row.name}")
	except Exception:
		frappe.log_error(title="Mailchimp retry sweep failed")


# -- reading the LMS --------------------------------------------------------


def _load(member, source_doctype, source_name):
	"""(contact, account, item) for an event, or (None, None, None) when there
	is nobody to sync. Only name, email and license type ever leave the LMS:
	no child, attendee, patient or payment detail is read here."""
	if source_doctype == "Community Event Registration":
		return _load_guardian(source_name)

	item = {}
	if source_doctype == "LMS Enrollment":
		row = frappe.db.get_value("LMS Enrollment", source_name, ["member", "course"], as_dict=True)
		if not row:
			return None, None, None
		member, item = row.member, _course_item(row.course)
	elif source_doctype == "LMS Event Registration":
		row = frappe.db.get_value("LMS Event Registration", source_name, ["member", "event"], as_dict=True)
		if not row:
			return None, None, None
		member, item = row.member, _event_item(row.event)
	elif source_doctype == "LMS Certificate":
		row = frappe.db.get_value("LMS Certificate", source_name, ["member", "course"], as_dict=True)
		if not row:
			return None, None, None
		member, item = row.member, _course_item(row.course) if row.course else {}

	if not member or member in ("Guest", "Administrator"):
		return None, None, None
	user = frappe.db.get_value(
		"User",
		member,
		["email", "enabled", "first_name", "last_name", *PROFILE_FIELDS[3:]],
		as_dict=True,
	)
	if not user or not user.enabled or not user.email:
		return None, None, None

	contact = {
		"email": user.email,
		"first_name": (user.first_name or "").strip(),
		"last_name": (user.last_name or "").strip(),
		"license_type": (user.license_type or "").strip(),
		"marketing_consent": bool(cint(user.marketing_consent)),
	}
	account = {
		"notification_audience": user.notification_audience,
		"license_type": user.license_type,
		"professional_license_number": user.professional_license_number,
		"ceu_member": _is_ceu_member(member),
	}
	return contact, account, item


def _load_guardian(name):
	"""Community events are guest RSVPs: the guardian is the contact. The
	attendee rows (the children) are deliberately not read."""
	row = frappe.db.get_value(
		"Community Event Registration",
		name,
		["guardian_name", "guardian_email", "payment_status", "parent_event"],
		as_dict=True,
	)
	if not row or not row.guardian_email or row.payment_status == "Pending":
		return None, None, None

	parts = (row.guardian_name or "").strip().split(None, 1)
	contact = {
		"email": row.guardian_email,
		"first_name": parts[0] if parts else "",
		"last_name": parts[1] if len(parts) > 1 else "",
		"license_type": "",
		# The community RSVP form has no newsletter box, so a guardian is
		# never created, only updated if they are already in the audience.
		"marketing_consent": False,
	}
	return contact, {"community_guardian": True}, {"id": row.parent_event, "type": "Community Event"}


def _is_ceu_member(user):
	"""An active paid CEU relationship. PPT Employee memberships are minted
	automatically for staff and say nothing about what the person wants."""
	if frappe.db.exists(
		"CEU Membership",
		{"member": user, "status": "Active", "membership_type": ["in", ["Professional", "Individual-Business"]]},
	):
		return True
	return bool(
		frappe.db.exists(
			"Company Member", {"user": user, "status": "Active", "parenttype": "Company Account"}
		)
	)


def _course_item(course):
	row = frappe.db.get_value(
		"LMS Course",
		course,
		["course_type", "audience", "paid_course", "ceu_hours", "mailchimp_ceu", "mailchimp_parents"],
		as_dict=True,
	)
	if not row:
		return {}
	is_resource = row.course_type == "Resource"
	return {
		"id": course,
		"type": "Resource" if is_resource else "Course",
		"audience": row.audience,
		"mailchimp_ceu": cint(row.mailchimp_ceu),
		"mailchimp_parents": cint(row.mailchimp_parents),
		# Same test the license gate uses for "this course awards CEU credit".
		"ceu_bearing": not is_resource and (bool(row.paid_course) or flt(row.ceu_hours) > 0),
	}


def _event_item(event):
	row = frappe.db.get_value(
		"LMS Event", event, ["audience", "mailchimp_ceu", "mailchimp_parents"], as_dict=True
	)
	if not row:
		return {}
	return {
		"id": event,
		"type": "Event",
		"audience": row.audience,
		"mailchimp_ceu": cint(row.mailchimp_ceu),
		"mailchimp_parents": cint(row.mailchimp_parents),
		# Every LMS event is a CEU event (see lms.lms.license).
		"ceu_bearing": True,
	}


# -- doc events (hooks.py) --------------------------------------------------
# Each of these runs inside someone's signup, purchase or lesson, so each one
# swallows everything.


def on_user_insert(doc, method=None):
	queue_event("account_registration", member=doc.name)


def on_user_update(doc, method=None):
	try:
		if doc.flags.in_insert or doc.is_new():
			return
		if not any(doc.has_value_changed(field) for field in PROFILE_FIELDS):
			return
		withdrew = doc.has_value_changed("marketing_consent") and not cint(doc.get("marketing_consent"))
	except Exception:
		return
	queue_event(CONSENT_WITHDRAWN if withdrew else "profile_updated", member=doc.name)


def on_enrollment_insert(doc, method=None):
	try:
		# Registering for an event enrolls the member in its courses; the
		# event registration is the event that counts.
		if doc.get("enrollment_from_event"):
			return
		is_resource = frappe.db.get_value("LMS Course", doc.course, "course_type") == "Resource"
	except Exception:
		return
	queue_event(
		"resource_signup" if is_resource else "course_enrollment",
		source_doctype="LMS Enrollment",
		source_name=doc.name,
	)


def on_enrollment_update(doc, method=None):
	"""Started is the first progress, completed is reaching 100."""
	try:
		if doc.flags.in_insert:
			return
		before = doc.get_doc_before_save()
		previous = flt(before.progress) if before else 0
		progress = flt(doc.progress)
		if previous < 100 <= progress:
			lms_event = "course_completed"
		elif previous <= 0 < progress:
			lms_event = "course_started"
		else:
			return
	except Exception:
		return
	queue_event(lms_event, source_doctype="LMS Enrollment", source_name=doc.name)


def on_event_registration_insert(doc, method=None):
	queue_event("event_registration", source_doctype="LMS Event Registration", source_name=doc.name)


def on_certificate_insert(doc, method=None):
	queue_event("certificate_earned", source_doctype="LMS Certificate", source_name=doc.name)


def on_community_registration_insert(doc, method=None):
	"""Free registrations are real straight away. One that owes a donation is
	queued from the Stripe handler once the payment is confirmed."""
	try:
		if doc.payment_status != "Free":
			return
	except Exception:
		return
	queue_community_registration(doc.name)


def queue_community_registration(name):
	queue_event(
		"community_event_registration",
		source_doctype="Community Event Registration",
		source_name=name,
	)
