import hashlib
import os
from unittest.mock import patch

import frappe
import requests
from frappe.tests import UnitTestCase
from urllib3.exceptions import MaxRetryError, NewConnectionError

from lms.lms import mailchimp
from lms.lms.mailchimp import (
	MailchimpAuthError,
	MailchimpClient,
	MailchimpNotConfigured,
	MailchimpPermanentError,
	MailchimpTemporaryError,
	subscriber_hash,
)

KEY = "not-a-real-key-us8"
EMAIL = "Pat.Lee@Example.com"


class Response:
	def __init__(self, status=200, body=None, headers=None):
		self.status_code = status
		self._body = body
		self.headers = headers or {}
		self.content = b"" if body is None else b"{}"

	def json(self):
		if self._body is None:
			raise ValueError("no body")
		return self._body


class Session:
	"""Plays back a script of responses or exceptions and records each call."""

	def __init__(self, *script):
		self.script = list(script)
		self.calls = []
		self.auth = None

	def request(self, method, url, params=None, json=None, timeout=None):
		self.calls.append({"method": method, "url": url, "params": params, "json": json})
		step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
		if isinstance(step, Exception):
			raise step
		return step


def _client(*script):
	session = Session(*script)
	return MailchimpClient(api_key=KEY, session=session), session


def _conf(**values):
	return patch.object(frappe, "conf", frappe._dict(values))


def _no_env():
	clean = {k: v for k, v in os.environ.items() if not k.startswith("MAILCHIMP_")}
	return patch.dict(os.environ, clean, clear=True)


class TestMailchimpClient(UnitTestCase):
	def setUp(self):
		sleeper = patch.object(mailchimp.time, "sleep")
		self.sleep = sleeper.start()
		self.addCleanup(sleeper.stop)

	# -- configuration ------------------------------------------------------

	def test_subscriber_hash_is_md5_of_the_normalised_address(self):
		self.assertEqual(subscriber_hash("  Pat.Lee@Example.com "), subscriber_hash("pat.lee@example.com"))
		self.assertEqual(
			subscriber_hash(EMAIL), hashlib.md5(b"pat.lee@example.com").hexdigest()
		)

	def test_missing_api_key_is_a_configuration_error(self):
		with _conf(), _no_env():
			self.assertFalse(mailchimp.is_configured())
			with self.assertRaises(MailchimpNotConfigured):
				MailchimpClient()

	def test_site_config_wins_and_the_environment_is_the_fallback(self):
		with _conf(), _no_env(), patch.dict(os.environ, {"MAILCHIMP_API_KEY": KEY}):
			self.assertTrue(mailchimp.is_configured())
			self.assertEqual(MailchimpClient().base_url, "https://us8.api.mailchimp.com/3.0")

		with _conf(mailchimp_api_key="abc-us21"), patch.dict(os.environ, {"MAILCHIMP_API_KEY": KEY}):
			self.assertEqual(MailchimpClient().base_url, "https://us21.api.mailchimp.com/3.0")

	def test_a_malformed_server_prefix_is_refused(self):
		for prefix in ("evil.example.com/x", "us8.attacker", ""):
			with _conf(mailchimp_server_prefix=prefix), _no_env():
				with self.assertRaises(MailchimpNotConfigured):
					MailchimpClient(api_key="keywithoutsuffix")

	def test_the_key_is_sent_as_basic_auth_and_never_in_the_url(self):
		client, session = _client(Response(200, {"health_status": "Everything's Chimpy!"}))
		self.assertEqual(client.ping()["health_status"], "Everything's Chimpy!")
		self.assertEqual(session.auth, ("lms", KEY))
		self.assertNotIn(KEY, session.calls[0]["url"])

	# -- reads --------------------------------------------------------------

	def test_an_unknown_contact_is_none_not_an_error(self):
		client, session = _client(Response(404, {"title": "Resource Not Found"}))
		self.assertIsNone(client.get_member("LIST", EMAIL))
		self.assertIsNone(client.get_status("LIST", EMAIL))
		self.assertTrue(session.calls[0]["url"].endswith(f"/lists/LIST/members/{subscriber_hash(EMAIL)}"))

	def test_status_of_an_existing_contact(self):
		client, _ = _client(Response(200, {"status": "unsubscribed"}))
		self.assertEqual(client.get_status("LIST", EMAIL), "unsubscribed")

	# -- writes -------------------------------------------------------------

	def test_upsert_can_only_set_the_status_of_a_new_contact(self):
		client, session = _client(Response(200, {"status": "subscribed"}))
		client.upsert_member("LIST", EMAIL, "subscribed", {"FNAME": "Pat"})

		call = session.calls[0]
		self.assertEqual(call["method"], "PUT")
		self.assertEqual(call["json"]["status_if_new"], "subscribed")
		self.assertNotIn("status", call["json"])
		self.assertEqual(call["json"]["merge_fields"], {"FNAME": "Pat"})

	def test_update_never_sends_a_status(self):
		client, session = _client(Response(200, {}))
		client.update_member("LIST", EMAIL, {"LNAME": "Lee"})
		self.assertEqual(session.calls[0]["method"], "PATCH")
		self.assertEqual(session.calls[0]["json"], {"merge_fields": {"LNAME": "Lee"}})

	def test_unsubscribed_is_the_only_status_the_client_can_set(self):
		client, session = _client(Response(200, {}))
		client.unsubscribe_member("LIST", EMAIL)
		self.assertEqual(session.calls[0]["method"], "PATCH")
		self.assertEqual(session.calls[0]["json"], {"status": "unsubscribed"})

	def test_opting_in_sets_only_the_status(self):
		client, session = _client(Response(200, {}))
		client.subscribe_member("LIST", EMAIL, "pending")
		self.assertEqual(session.calls[0]["method"], "PATCH")
		self.assertEqual(session.calls[0]["json"], {"status": "pending"})

	def test_tags_are_added_and_removed_in_one_call(self):
		client, session = _client(Response(204))
		client.update_tags("LIST", EMAIL, add=["A"], remove=["B"])
		self.assertEqual(
			session.calls[0]["json"],
			{"tags": [{"name": "A", "status": "active"}, {"name": "B", "status": "inactive"}]},
		)
		self.assertIsNone(client.update_tags("LIST", EMAIL))
		self.assertEqual(len(session.calls), 1)

	# -- failures -----------------------------------------------------------

	def test_invalid_credentials_are_permanent_and_not_retried(self):
		client, session = _client(Response(401, {"title": "API Key Invalid", "detail": "bad key"}))
		with self.assertRaises(MailchimpAuthError) as caught:
			client.ping()
		self.assertFalse(caught.exception.temporary)
		self.assertEqual(len(session.calls), 1)
		self.assertNotIn(KEY, str(caught.exception))

	def test_a_bad_request_is_permanent(self):
		client, session = _client(Response(400, {"title": "Invalid Resource", "detail": "nope"}))
		with self.assertRaises(MailchimpPermanentError) as caught:
			client.upsert_member("LIST", EMAIL, "subscribed")
		self.assertEqual(caught.exception.status, 400)
		self.assertEqual(len(session.calls), 1)

	def test_error_messages_do_not_carry_the_address(self):
		detail = f"{EMAIL} is already a list member."
		client, _ = _client(Response(400, {"title": "Member Exists", "detail": detail}))
		with self.assertRaises(MailchimpPermanentError) as caught:
			client.upsert_member("LIST", EMAIL, "subscribed")
		self.assertNotIn("Example.com", str(caught.exception))
		self.assertIn("<email>", str(caught.exception))

	def test_a_rate_limit_is_waited_out_and_retried(self):
		client, session = _client(
			Response(429, {"title": "Too Many Requests"}, {"Retry-After": "7"}),
			Response(200, {"health_status": "ok"}),
		)
		self.assertEqual(client.ping(), {"health_status": "ok"})
		self.assertEqual(len(session.calls), 2)
		self.sleep.assert_called_once_with(7)

	def test_a_long_retry_after_is_capped(self):
		client, _ = _client(Response(429, {}, {"Retry-After": "3600"}), Response(200, {}))
		client.ping()
		self.sleep.assert_called_once_with(mailchimp.MAX_RETRY_AFTER)

	def test_an_outage_is_temporary_after_three_attempts(self):
		client, session = _client(Response(503, {"title": "Service Unavailable"}))
		with self.assertRaises(MailchimpTemporaryError) as caught:
			client.get_member("LIST", EMAIL)
		self.assertTrue(caught.exception.temporary)
		self.assertEqual(len(session.calls), mailchimp.MAX_ATTEMPTS)

	# -- journeys -----------------------------------------------------------

	def test_journey_trigger_posts_the_address_and_accepts_204(self):
		client, session = _client(Response(204))
		self.assertIsNone(client.trigger_journey(3964, 39080, EMAIL))

		call = session.calls[0]
		self.assertEqual(call["method"], "POST")
		self.assertTrue(
			call["url"].endswith("/customer-journeys/journeys/3964/steps/39080/actions/trigger")
		)
		self.assertEqual(call["json"], {"email_address": EMAIL})

	def test_an_ambiguous_journey_failure_is_never_retried(self):
		for failure in (Response(500, {"title": "Internal Server Error"}), requests.exceptions.ReadTimeout()):
			client, session = _client(failure)
			with self.assertRaises(MailchimpTemporaryError) as caught:
				client.trigger_journey(3964, 39080, EMAIL)
			self.assertTrue(caught.exception.ambiguous)
			self.assertEqual(len(session.calls), 1)

	def test_a_journey_trigger_that_never_left_is_retried(self):
		refused = requests.exceptions.ConnectionError(
			MaxRetryError(None, "/", NewConnectionError(None, "refused"))
		)
		for failure in (requests.exceptions.ConnectTimeout(), refused, Response(429, {})):
			client, session = _client(failure, Response(204))
			self.assertIsNone(client.trigger_journey(3964, 39080, EMAIL))
			self.assertEqual(len(session.calls), 2)

	def test_a_dropped_connection_counts_as_ambiguous(self):
		client, session = _client(requests.exceptions.ConnectionError("Connection aborted."))
		with self.assertRaises(MailchimpTemporaryError) as caught:
			client.trigger_journey(3964, 39080, EMAIL)
		self.assertTrue(caught.exception.ambiguous)
		self.assertEqual(len(session.calls), 1)


class TestMailchimpConnectionCheck(UnitTestCase):
	def test_it_reports_a_missing_key_without_raising(self):
		with _conf(), _no_env():
			result = mailchimp.test_connection()
		self.assertFalse(result["ok"])
		self.assertIn("MailchimpNotConfigured", result["error"])

	def test_it_explains_a_web_id_used_as_a_list_id(self):
		def request(self, method, path, params=None, json=None, repeatable=True):
			if path == "/ping":
				return {"health_status": "ok"}
			if path == "/lists/839542":
				raise MailchimpPermanentError("GET /lists/839542: HTTP 404", 404)
			if path.endswith("/merge-fields"):
				return {"merge_fields": [{"tag": "FNAME"}, {"tag": "LNAME"}]}
			return {"name": "CEU", "double_optin": False, "stats": {"member_count": 3}}

		config = _conf(
			mailchimp_api_key=KEY, mailchimp_client_list_id="a522a95102", mailchimp_parent_list_id="839542"
		)
		with config, _no_env(), patch.object(MailchimpClient, "request", request):
			result = mailchimp.test_connection()

		self.assertFalse(result["ok"])
		self.assertTrue(result["audiences"]["ceu"]["ok"])
		self.assertEqual(result["audiences"]["ceu"]["merge_fields"], ["FNAME", "LNAME"])
		self.assertIn("numeric web id", result["audiences"]["parents"]["error"])
		self.assertNotIn(KEY, str(result))
