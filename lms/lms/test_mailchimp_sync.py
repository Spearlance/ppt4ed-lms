from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from lms.lms import mailchimp_sync as sync
from lms.lms.mailchimp import (
	MailchimpAuthError,
	MailchimpPermanentError,
	MailchimpTemporaryError,
)

KEY = "not-a-real-key-us8"
EMAIL = "pat@example.com"
CONTACT = {
	"email": EMAIL,
	"first_name": "Pat",
	"last_name": "Lee",
	"license_type": "OT",
	"marketing_consent": True,
}
NO_CONSENT = {**CONTACT, "marketing_consent": False}
MERGE_TAGS = {"first name": "FNAME", "last name": "LNAME", "provider type": "MMERGE10"}
JOURNEY = {"event": "course_completed", "audience": "ceu", "journey_id": 3964, "step_id": 39080}


def _conf(**values):
	base = {
		"mailchimp_api_key": KEY,
		"mailchimp_client_list_id": "LIST-CEU",
		"mailchimp_parent_list_id": "LIST-PARENTS",
		"mailchimp_sync_enabled": 1,
	}
	base.update(values)
	return patch.object(frappe, "conf", frappe._dict({k: v for k, v in base.items() if v is not None}))


class FakeClient:
	"""An in-memory Mailchimp: members keyed by (list id, address)."""

	def __init__(self, members=None, trigger_error=None):
		self.members = dict(members or {})
		self.writes = []
		self.triggered = []
		self.trigger_error = trigger_error

	def get_merge_fields(self, list_id):
		return [{"name": name.title(), "tag": tag} for name, tag in MERGE_TAGS.items()]

	def get_member(self, list_id, email):
		return self.members.get((list_id, email))

	def upsert_member(self, list_id, email, status_if_new, merge_fields=None):
		self.writes.append(("upsert", list_id, status_if_new, merge_fields))
		member = {"status": status_if_new, "merge_fields": dict(merge_fields or {}), "tags": []}
		self.members[(list_id, email)] = member
		return member

	def update_member(self, list_id, email, merge_fields):
		self.writes.append(("update", list_id, merge_fields))
		self.members[(list_id, email)]["merge_fields"].update(merge_fields)

	def subscribe_member(self, list_id, email, status="subscribed"):
		self.writes.append(("subscribe", list_id, status))
		self.members[(list_id, email)]["status"] = status

	def unsubscribe_member(self, list_id, email):
		self.writes.append(("unsubscribe", list_id))
		self.members[(list_id, email)]["status"] = "unsubscribed"

	def update_tags(self, list_id, email, add=(), remove=()):
		self.writes.append(("tags", list_id, list(add)))
		self.members[(list_id, email)]["tags"] += [{"name": name} for name in add]

	def trigger_journey(self, journey_id, step_id, email):
		if self.trigger_error:
			raise self.trigger_error
		self.triggered.append((journey_id, step_id, email))


def _member(status="subscribed", tags=("PPT4Ed LMS",), **merge_fields):
	fields = {"FNAME": "Pat", "LNAME": "Lee", "MMERGE10": "OT"}
	fields.update(merge_fields)
	return {"status": status, "merge_fields": fields, "tags": [{"name": tag} for tag in tags]}


class SyncCase(UnitTestCase):
	def setUp(self):
		self.ledger = {}
		patches = [
			patch.object(sync, "_merge_tags", lambda client, list_id: MERGE_TAGS),
			patch.object(sync, "_opted_out_in_lms", lambda email: False),
			patch.object(sync, "_log"),
			patch.object(sync, "_claim", self._claim),
			patch.object(sync, "_settle", self._settle),
			patch.object(frappe, "log_error"),
		]
		for item in patches:
			item.start()
			self.addCleanup(item.stop)

	def _claim(self, name, journey_id, step_id, email, lms_event):
		if self.ledger.get(name, "Failed") != "Failed":
			return False
		self.ledger[name] = "Queued"
		return True

	def _settle(self, name, status, error=""):
		self.ledger[name] = status


class TestOutcomeLog(UnitTestCase):
	def test_outcomes_are_written_at_a_level_production_keeps(self):
		with patch.object(frappe, "logger") as get_logger:
			sync._log("sync", outcome="created")

		logger = get_logger.return_value
		logger.setLevel.assert_called_once_with("INFO")
		logger.info.assert_called_once_with({"kind": "sync", "outcome": "created"})

	def test_a_broken_logger_cannot_break_a_sync(self):
		with patch.object(frappe, "logger", side_effect=OSError("disk full")):
			sync._log("sync", outcome="created")


class TestRouting(UnitTestCase):
	def test_the_members_own_choice_decides(self):
		self.assertEqual(list(sync.route({"notification_audience": "Parents / Caregivers"})), ["parents"])
		self.assertEqual(list(sync.route({"notification_audience": "Educators"})), ["ceu"])
		self.assertEqual(list(sync.route({"notification_audience": "Healthcare Professionals"})), ["ceu"])

	def test_a_license_or_a_membership_makes_a_ceu_client(self):
		self.assertEqual(list(sync.route({"license_type": "PT"})), ["ceu"])
		self.assertEqual(list(sync.route({"professional_license_number": "OT123"})), ["ceu"])
		self.assertEqual(list(sync.route({"ceu_member": True})), ["ceu"])

	def test_a_licensed_parent_belongs_to_both(self):
		audiences = sync.route({"notification_audience": "Parents / Caregivers", "license_type": "SLP"})
		self.assertEqual(set(audiences), {"parents", "ceu"})

	def test_a_community_event_guardian_is_a_parent(self):
		self.assertEqual(list(sync.route({"community_guardian": True})), ["parents"])

	def test_the_content_decides_when_the_account_is_silent(self):
		parent_resource = {"audience": "Parents / Caregivers"}
		self.assertEqual(list(sync.route({}, parent_resource)), ["parents"])
		self.assertEqual(list(sync.route({}, {"audience": "Educators"})), ["ceu"])
		self.assertEqual(list(sync.route({}, {"ceu_bearing": True})), ["ceu"])

	def test_the_content_counts_even_when_the_account_points_elsewhere(self):
		parent_resource = {"audience": "Parents / Caregivers"}
		self.assertEqual(set(sync.route({"license_type": "OT"}, parent_resource)), {"ceu", "parents"})
		parent = {"notification_audience": "Parents / Caregivers"}
		self.assertEqual(set(sync.route(parent, {"ceu_bearing": True})), {"ceu", "parents"})

	def test_the_boxes_ticked_on_the_content_override_what_it_implies(self):
		# A paid course aimed at parents, and a handout filed under Educators.
		self.assertEqual(list(sync.route({}, {"ceu_bearing": True, "mailchimp_parents": 1})), ["parents"])
		self.assertEqual(
			list(sync.route({}, {"audience": "Parents / Caregivers", "mailchimp_ceu": 1})), ["ceu"]
		)
		both = {"mailchimp_ceu": 1, "mailchimp_parents": 1}
		self.assertEqual(set(sync.route({}, both)), {"ceu", "parents"})
		unticked = {"audience": "Educators", "mailchimp_ceu": 0, "mailchimp_parents": 0}
		self.assertEqual(list(sync.route({}, unticked)), ["ceu"])

	def test_the_boxes_are_read_from_courses_and_events(self):
		row = frappe._dict(course_type="Resource", audience="", mailchimp_ceu=0, mailchimp_parents=1)
		with patch.object(frappe, "db", SimpleNamespace(get_value=lambda *args, **kwargs: row)):
			self.assertEqual(list(sync.route({}, sync._course_item("handout"))), ["parents"])
			self.assertEqual(list(sync.route({}, sync._event_item("webinar"))), ["parents"])

	def test_an_unclear_member_goes_nowhere(self):
		self.assertEqual(sync.route({}), {})
		self.assertEqual(sync.route({}, {"audience": "", "ceu_bearing": False}), {})
		self.assertEqual(sync.route(None, None), {})


class TestContactSync(SyncCase):
	def test_no_contact_is_created_without_the_members_consent(self):
		client = FakeClient()
		with _conf(mailchimp_new_contact_status="subscribed"):
			result = sync.sync_contact(NO_CONSENT, ["ceu", "parents"], client=client)

		self.assertEqual(result["ceu"]["outcome"], "skipped_no_consent")
		self.assertEqual(result["parents"]["outcome"], "skipped_no_consent")
		self.assertEqual(client.writes, [])

	def test_a_buyer_without_consent_is_added_but_not_subscribed(self):
		for event in ("course_enrollment", "resource_signup", "event_registration"):
			client = FakeClient()
			with _conf():
				result = sync.handle_event(event, NO_CONSENT, {}, {"mailchimp_parents": 1}, client=client)
			self.assertEqual(result["sync"], {"parents": "created"})
			self.assertEqual(client.writes[0][:3], ("upsert", "LIST-PARENTS", "transactional"))

	def test_other_events_without_consent_still_create_nobody(self):
		for event in ("account_registration", "profile_updated", "course_completed"):
			client = FakeClient()
			with _conf():
				sync.handle_event(event, NO_CONSENT, {"license_type": "OT"}, {}, client=client)
			self.assertEqual(client.writes, [])

	def test_a_buyer_who_opts_in_later_is_subscribed_where_they_already_are(self):
		# Nothing on the account says parent; the handout put them there.
		client = FakeClient({("LIST-PARENTS", EMAIL): _member("transactional")})
		with _conf():
			result = sync.handle_event("profile_updated", CONTACT, {}, client=client)
		self.assertEqual(result["sync"], {"parents": "subscribed"})
		self.assertEqual(client.writes, [("subscribe", "LIST-PARENTS", "subscribed")])

		client = FakeClient({("LIST-CEU", EMAIL): _member("transactional")})
		with _conf():
			result = sync.handle_event("course_enrollment", CONTACT, {}, {"mailchimp_ceu": 1}, client=client)
		self.assertEqual(result["sync"], {"ceu": "subscribed"})

	def test_buying_or_opting_in_never_resubscribes_anyone(self):
		for status in ("unsubscribed", "cleaned", "archived"):
			for contact in (CONTACT, NO_CONSENT):
				for event in ("course_enrollment", "profile_updated"):
					client = FakeClient({("LIST-CEU", EMAIL): _member(status)})
					with _conf():
						sync.handle_event(event, contact, {}, {"mailchimp_ceu": 1}, client=client)
					self.assertEqual(client.writes, [])

	def test_a_consenting_member_is_subscribed_by_default(self):
		client = FakeClient()
		with _conf():
			result = sync.sync_contact(CONTACT, ["ceu"], client=client)

		self.assertEqual(result["ceu"]["outcome"], "created")
		self.assertEqual(client.writes[0][:3], ("upsert", "LIST-CEU", "subscribed"))

	def test_double_opt_in_can_be_chosen_in_config(self):
		client = FakeClient()
		with _conf(mailchimp_new_contact_status="pending"):
			sync.sync_contact(CONTACT, ["ceu"], client=client)
		self.assertEqual(client.writes[0][:3], ("upsert", "LIST-CEU", "pending"))

	def test_an_existing_contact_is_kept_up_to_date_without_lms_consent(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member(FNAME="Patricia")})
		with _conf():
			result = sync.sync_contact(NO_CONSENT, ["ceu"], client=client)
		self.assertEqual(result["ceu"]["outcome"], "updated")
		self.assertEqual(client.writes, [("update", "LIST-CEU", {"FNAME": "Pat"})])

	def test_a_new_contact_gets_the_configured_status_and_known_fields(self):
		client = FakeClient()
		with _conf(mailchimp_new_contact_status="subscribed"):
			result = sync.sync_contact(CONTACT, ["ceu", "parents"], client=client)

		self.assertEqual(result["ceu"]["outcome"], "created")
		self.assertEqual(
			client.writes[0],
			("upsert", "LIST-CEU", "subscribed", {"FNAME": "Pat", "LNAME": "Lee", "MMERGE10": "OT"}),
		)
		# The license type is a CEU-audience field only.
		parent_upsert = next(w for w in client.writes if w[0] == "upsert" and w[1] == "LIST-PARENTS")
		self.assertEqual(parent_upsert[3], {"FNAME": "Pat", "LNAME": "Lee"})
		self.assertIn(("tags", "LIST-CEU", ["PPT4Ed LMS"]), client.writes)

	def test_an_unknown_status_setting_creates_nothing(self):
		for setting in ("everyone", "none"):
			client = FakeClient()
			with _conf(mailchimp_new_contact_status=setting):
				result = sync.sync_contact(CONTACT, ["ceu"], client=client)
			self.assertEqual(result["ceu"]["outcome"], "skipped_creation_disabled")
			self.assertEqual(client.writes, [])

	def test_withdrawing_consent_unsubscribes_in_every_audience(self):
		client = FakeClient(
			{("LIST-CEU", EMAIL): _member("subscribed"), ("LIST-PARENTS", EMAIL): _member("pending")}
		)
		with _conf():
			result = sync.unsubscribe_contact(EMAIL, client=client)

		self.assertEqual(result, {"ceu": "unsubscribed", "parents": "unsubscribed"})
		self.assertEqual(client.writes, [("unsubscribe", "LIST-CEU"), ("unsubscribe", "LIST-PARENTS")])

	def test_withdrawing_consent_leaves_other_contacts_alone(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member("cleaned")})
		with _conf():
			result = sync.unsubscribe_contact(EMAIL, client=client)

		self.assertEqual(result, {"ceu": "left_cleaned", "parents": "absent"})
		self.assertEqual(client.writes, [])

	def test_ticking_the_box_again_does_not_resubscribe_through_the_api(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member("unsubscribed")})
		with _conf():
			result = sync.sync_contact(CONTACT, ["ceu"], client=client)
		self.assertEqual(result["ceu"]["outcome"], "skipped_unsubscribed")
		self.assertEqual(client.writes, [])

	def test_someone_who_unsubscribed_from_lms_email_is_not_created(self):
		client = FakeClient()
		with _conf(mailchimp_new_contact_status="subscribed"), patch.object(
			sync, "_opted_out_in_lms", lambda email: True
		):
			result = sync.sync_contact(CONTACT, ["ceu"], client=client)
		self.assertEqual(result["ceu"]["outcome"], "skipped_opted_out_in_lms")
		self.assertEqual(client.writes, [])

	def test_unsubscribed_cleaned_and_archived_contacts_are_never_written_to(self):
		for status in ("unsubscribed", "cleaned", "archived"):
			client = FakeClient({("LIST-CEU", EMAIL): _member(status, tags=(), FNAME="Old")})
			with _conf(mailchimp_new_contact_status="subscribed"):
				result = sync.sync_contact(CONTACT, ["ceu"], client=client)

			self.assertEqual(result["ceu"]["outcome"], f"skipped_{status}")
			self.assertEqual(client.writes, [])

	def test_an_existing_contact_only_gets_what_changed(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member(FNAME="Patricia")})
		with _conf():
			result = sync.sync_contact(CONTACT, ["ceu"], client=client)

		self.assertEqual(result["ceu"]["outcome"], "updated")
		self.assertEqual(client.writes, [("update", "LIST-CEU", {"FNAME": "Pat"})])

	def test_syncing_twice_writes_nothing_the_second_time(self):
		client = FakeClient()
		with _conf(mailchimp_new_contact_status="subscribed"):
			sync.sync_contact(CONTACT, ["ceu"], client=client)
			first = len(client.writes)
			result = sync.sync_contact(CONTACT, ["ceu"], client=client)

		self.assertEqual(result["ceu"]["outcome"], "unchanged")
		self.assertEqual(len(client.writes), first)

	def test_the_clients_provider_type_is_filled_but_never_overwritten(self):
		client = FakeClient(
			{
				("LIST-CEU", EMAIL): _member(MMERGE10="Occupational Therapist"),
				("LIST-CEU", "blank@example.com"): _member(MMERGE10=""),
			}
		)
		with _conf():
			sync.sync_contact(CONTACT, ["ceu"], client=client)
			sync.sync_contact({**CONTACT, "email": "blank@example.com"}, ["ceu"], client=client)

		self.assertEqual(client.writes, [("update", "LIST-CEU", {"MMERGE10": "OT"})])

	def test_blank_lms_values_cannot_wipe_mailchimp(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member()})
		with _conf():
			sync.sync_contact({"email": EMAIL, "first_name": "", "last_name": "", "license_type": ""}, ["ceu"], client=client)
		self.assertEqual(client.writes, [])

	def test_a_missing_list_id_is_reported_not_raised(self):
		client = FakeClient()
		with _conf(mailchimp_parent_list_id=None, mailchimp_new_contact_status="subscribed"), patch.dict(
			"os.environ", {"MAILCHIMP_PARENT_LIST_ID": ""}
		):
			result = sync.sync_contact(CONTACT, ["parents", "ceu"], client=client)

		self.assertEqual(result["parents"]["outcome"], "audience_not_configured")
		self.assertEqual(result["ceu"]["outcome"], "created")

	def test_a_refusal_in_one_audience_does_not_stop_the_other(self):
		client = FakeClient()
		real = client.get_member

		def get_member(list_id, email):
			if list_id == "LIST-CEU":
				raise MailchimpPermanentError("GET: HTTP 404", 404)
			return real(list_id, email)

		client.get_member = get_member
		with _conf(mailchimp_new_contact_status="subscribed"):
			result = sync.sync_contact(CONTACT, ["ceu", "parents"], client=client)

		self.assertEqual(result["ceu"]["outcome"], "refused_404")
		self.assertEqual(result["parents"]["outcome"], "created")
		frappe.log_error.assert_called_once()


class TestJourneys(SyncCase):
	def _run(self, client, lms_event="course_completed", account=None, item=None, contact=CONTACT, **conf):
		settings = {"mailchimp_journeys_enabled": 1, "mailchimp_journeys": [JOURNEY]}
		settings.update(conf)
		with _conf(**settings):
			return sync.handle_event(lms_event, contact, account or {"license_type": "OT"}, item, client=client)

	def test_journey_config_drops_anything_malformed(self):
		entries = [
			JOURNEY,
			{**JOURNEY, "event": "made_up"},
			{**JOURNEY, "audience": "everyone"},
			{**JOURNEY, "journey_id": "abc"},
			{**JOURNEY, "step_id": 0},
			{**JOURNEY, "disabled": 1},
			"not a mapping",
		]
		with _conf(mailchimp_journeys=entries):
			self.assertEqual(sync.configured_journeys(), [{**JOURNEY, "item": ""}])
		with _conf(mailchimp_journeys="{not json"):
			self.assertEqual(sync.configured_journeys(), [])
		with _conf():
			self.assertEqual(sync.configured_journeys(), [])

	def test_nothing_is_triggered_while_journeys_are_switched_off(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member()})
		result = self._run(client, mailchimp_journeys_enabled=0)
		self.assertEqual(client.triggered, [])
		self.assertEqual(result["journeys"], [])

	def test_nothing_is_triggered_without_a_mapping(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member()})
		self._run(client, mailchimp_journeys=[])
		self.assertEqual(client.triggered, [])

	def test_a_mapped_event_triggers_the_journey_and_marks_the_contact(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member()})
		result = self._run(client)

		self.assertEqual(client.triggered, [(3964, 39080, EMAIL)])
		self.assertEqual(result["journeys"], ["3964/39080:triggered"])
		self.assertIn(("tags", "LIST-CEU", ["LMS journey 3964-39080"]), client.writes)
		self.assertEqual(list(self.ledger.values()), ["Completed"])

	def test_only_the_mapped_event_and_audience_trigger(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member(), ("LIST-PARENTS", EMAIL): _member()})
		self._run(client, lms_event="course_enrollment")
		self._run(client, account={"notification_audience": "Parents / Caregivers"})
		self.assertEqual(client.triggered, [])

	def test_an_item_filter_limits_the_journey_to_one_course(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member()})
		journeys = [{**JOURNEY, "item": "torticollis"}]
		self._run(client, item={"id": "splinting"}, mailchimp_journeys=journeys)
		self.assertEqual(client.triggered, [])
		self._run(client, item={"id": "torticollis"}, mailchimp_journeys=journeys)
		self.assertEqual(len(client.triggered), 1)

	def test_a_repeated_lms_event_does_not_enrol_twice(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member()})
		self._run(client)
		second = self._run(client)

		self.assertEqual(len(client.triggered), 1)
		self.assertEqual(second["journeys"], ["3964/39080:already_triggered"])

	def test_the_ledger_blocks_a_repeat_even_without_the_marker_tag(self):
		client = FakeClient({("LIST-CEU", EMAIL): _member()})
		self._run(client)
		client.members[("LIST-CEU", EMAIL)]["tags"] = [{"name": "PPT4Ed LMS"}]
		second = self._run(client)

		self.assertEqual(len(client.triggered), 1)
		self.assertEqual(second["journeys"], ["3964/39080:already_claimed"])

	def test_only_subscribed_contacts_are_enrolled(self):
		for status in ("pending", "transactional", "unsubscribed", "cleaned"):
			client = FakeClient({("LIST-CEU", EMAIL): _member(status)})
			self._run(client, contact=NO_CONSENT)
			self.assertEqual(client.triggered, [], status)

	def test_a_contact_that_is_not_in_the_audience_is_not_enrolled(self):
		client = FakeClient()
		result = self._run(client, mailchimp_new_contact_status="none")
		self.assertEqual(client.triggered, [])
		self.assertEqual(result["sync"], {"ceu": "skipped_creation_disabled"})

	def test_a_newly_subscribed_member_can_enter_a_journey_straight_away(self):
		client = FakeClient()
		result = self._run(client)
		self.assertEqual(result["sync"], {"ceu": "created"})
		self.assertEqual(client.triggered, [(3964, 39080, EMAIL)])

	def test_an_ambiguous_failure_is_parked_for_a_person_and_not_retried(self):
		error = MailchimpTemporaryError("POST: HTTP 500", 500, ambiguous=True)
		client = FakeClient({("LIST-CEU", EMAIL): _member()}, trigger_error=error)
		result = self._run(client)

		self.assertEqual(result["journeys"], ["3964/39080:ambiguous"])
		self.assertEqual(list(self.ledger.values()), ["Cancelled"])

		client.trigger_error = None
		self.assertEqual(self._run(client)["journeys"], ["3964/39080:already_claimed"])
		self.assertEqual(client.triggered, [])

	def test_a_definite_temporary_failure_is_raised_so_the_job_can_retry(self):
		error = MailchimpTemporaryError("POST: HTTP 429", 429)
		client = FakeClient({("LIST-CEU", EMAIL): _member()}, trigger_error=error)
		with self.assertRaises(MailchimpTemporaryError):
			self._run(client)
		self.assertEqual(list(self.ledger.values()), ["Failed"])

		client.trigger_error = None
		self.assertEqual(self._run(client)["journeys"], ["3964/39080:triggered"])

	def test_a_refused_trigger_is_recorded_and_swallowed(self):
		error = MailchimpPermanentError("POST: HTTP 400", 400)
		client = FakeClient({("LIST-CEU", EMAIL): _member()}, trigger_error=error)
		self.assertEqual(self._run(client)["journeys"], ["3964/39080:refused"])
		self.assertEqual(list(self.ledger.values()), ["Failed"])


class TestQueueAndJob(SyncCase):
	def setUp(self):
		super().setUp()
		# These tests are about a live site, where nothing says "test run".
		not_a_test = patch.object(sync, "_in_test", lambda: False)
		not_a_test.start()
		self.addCleanup(not_a_test.stop)

	def _flags(self):
		return patch.object(frappe, "flags", frappe._dict())

	def test_nothing_is_queued_while_sync_is_off_or_unconfigured(self):
		for conf in ({"mailchimp_sync_enabled": 0}, {"mailchimp_api_key": None}):
			with _conf(**conf), self._flags(), patch.dict("os.environ", {"MAILCHIMP_API_KEY": ""}), patch.object(
				frappe, "enqueue"
			) as enqueue:
				sync.queue_event("account_registration", member=EMAIL)
			enqueue.assert_not_called()

	def test_nothing_is_queued_from_an_import_a_migrate_or_an_install(self):
		for flag in ("in_import", "in_migrate", "in_install"):
			with _conf(), patch.object(frappe, "flags", frappe._dict({flag: True})), patch.object(
				frappe, "enqueue"
			) as enqueue:
				sync.queue_event("account_registration", member=EMAIL)
			enqueue.assert_not_called()

	def test_nothing_is_queued_from_a_test_run(self):
		with _conf(), self._flags(), patch.object(sync, "_in_test", lambda: True), patch.object(
			frappe, "enqueue"
		) as enqueue:
			sync.queue_event("account_registration", member=EMAIL)
		enqueue.assert_not_called()

	def test_the_job_is_queued_for_after_the_commit(self):
		with _conf(), self._flags(), patch.object(frappe, "enqueue") as enqueue:
			sync.queue_event("course_enrollment", source_doctype="LMS Enrollment", source_name="ENR-1")

		enqueue.assert_called_once_with(
			"lms.lms.mailchimp_sync.process",
			queue="short",
			enqueue_after_commit=True,
			retry_of=None,
			lms_event="course_enrollment",
			member=None,
			source_doctype="LMS Enrollment",
			source_name="ENR-1",
		)

	def test_queueing_never_raises(self):
		with _conf(), self._flags(), patch.object(frappe, "enqueue", side_effect=RuntimeError("redis down")):
			sync.queue_event("account_registration", member=EMAIL)
		frappe.log_error.assert_called_once()

	def test_an_outage_parks_the_job_for_the_hourly_retry(self):
		error = MailchimpTemporaryError("GET: ConnectTimeout")
		loaded = (CONTACT, {"license_type": "OT"}, {})
		with _conf(), patch.object(sync, "_load", return_value=loaded), patch.object(
			sync, "handle_event", side_effect=error
		), patch.object(sync, "_park") as park:
			sync.process("account_registration", member=EMAIL)

		park.assert_called_once()
		self.assertEqual(park.call_args.args[0]["lms_event"], "account_registration")
		self.assertIs(park.call_args.args[1], error)

	def test_bad_credentials_are_logged_and_dropped(self):
		loaded = (CONTACT, {"license_type": "OT"}, {})
		with _conf(), patch.object(sync, "_load", return_value=loaded), patch.object(
			sync, "handle_event", side_effect=MailchimpAuthError("GET /ping: HTTP 401", 401)
		), patch.object(sync, "_park") as park:
			sync.process("account_registration", member=EMAIL)

		park.assert_not_called()
		frappe.log_error.assert_called_once()
		self.assertNotIn(KEY, str(frappe.log_error.call_args))

	def test_the_job_never_raises(self):
		with _conf(), patch.object(sync, "_load", side_effect=RuntimeError("boom")):
			sync.process("account_registration", member=EMAIL)
		frappe.log_error.assert_called_once()

	def test_the_job_does_nothing_when_sync_was_switched_off_meanwhile(self):
		with _conf(mailchimp_sync_enabled=0), patch.object(sync, "_load") as load:
			sync.process("account_registration", member=EMAIL)
		load.assert_not_called()

	def test_a_withdrawal_unsubscribes_unless_they_opted_back_in(self):
		for contact, expected in ((NO_CONSENT, 1), (CONTACT, 0)):
			with _conf(), patch.object(sync, "_load", return_value=(contact, {}, {})), patch.object(
				sync, "unsubscribe_contact", return_value={}
			) as unsubscribe, patch.object(sync, "handle_event") as handle:
				sync.process(sync.CONSENT_WITHDRAWN, member=EMAIL)
			self.assertEqual(unsubscribe.call_count, expected)
			handle.assert_not_called()

	def test_a_successful_retry_closes_its_parked_row(self):
		loaded = (CONTACT, {"license_type": "OT"}, {})
		done = {"audiences": {}, "sync": {}, "journeys": []}
		with _conf(), patch.object(sync, "_load", return_value=loaded), patch.object(
			sync, "handle_event", return_value=done
		):
			sync.process("account_registration", member=EMAIL, retry_of="mailchimp-retry-abc")
		self.assertEqual(self.ledger, {"mailchimp-retry-abc": "Completed"})


class TestDocEvents(SyncCase):
	def _enrollment(self, before, after, in_insert=False):
		return SimpleNamespace(
			name="ENR-1",
			progress=after,
			flags=frappe._dict(in_insert=in_insert),
			get_doc_before_save=lambda: SimpleNamespace(progress=before),
		)

	def test_progress_is_reported_as_started_then_completed_once_each(self):
		cases = [(0, 10, "course_started"), (10, 100, "course_completed"), (0, 100, "course_completed")]
		for before, after, expected in cases:
			with patch.object(sync, "queue_event") as queue:
				sync.on_enrollment_update(self._enrollment(before, after))
			queue.assert_called_once_with(expected, source_doctype="LMS Enrollment", source_name="ENR-1")

		for before, after in ((10, 40), (100, 100), (0, 0)):
			with patch.object(sync, "queue_event") as queue:
				sync.on_enrollment_update(self._enrollment(before, after))
			queue.assert_not_called()

	def test_a_profile_save_that_changes_nothing_relevant_is_ignored(self):
		def user(changed, consent=0):
			return SimpleNamespace(
				name=EMAIL,
				flags=frappe._dict(),
				is_new=lambda: False,
				has_value_changed=lambda field: field in changed,
				get=lambda field: consent,
			)

		with patch.object(sync, "queue_event") as queue:
			sync.on_user_update(user({"last_active", "bio"}))
			queue.assert_not_called()
			sync.on_user_update(user({"notification_audience"}))
			queue.assert_called_once_with("profile_updated", member=EMAIL)

		with patch.object(sync, "queue_event") as queue:
			sync.on_user_update(user({"marketing_consent"}, consent=1))
			queue.assert_called_once_with("profile_updated", member=EMAIL)

		with patch.object(sync, "queue_event") as queue:
			sync.on_user_update(user({"marketing_consent"}, consent=0))
			queue.assert_called_once_with("consent_withdrawn", member=EMAIL)

	def test_a_handler_given_a_broken_document_stays_quiet(self):
		with patch.object(sync, "queue_event") as queue:
			sync.on_enrollment_update(object())
			sync.on_user_update(object())
			sync.on_enrollment_insert(object())
			sync.on_community_registration_insert(object())
		queue.assert_not_called()

	def test_a_pending_donation_registration_waits_for_stripe(self):
		with patch.object(sync, "queue_event") as queue:
			sync.on_community_registration_insert(SimpleNamespace(name="CER-1", payment_status="Pending"))
			queue.assert_not_called()
			sync.on_community_registration_insert(SimpleNamespace(name="CER-1", payment_status="Free"))
		queue.assert_called_once()
