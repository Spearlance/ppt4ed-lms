"""Mailchimp Marketing API v3 client.

One place for every call the LMS makes to Mailchimp: the connection test,
audience and contact reads, contact upserts, tags and Customer Journey
triggers. Routing, consent and the LMS event wiring live in
`lms.lms.mailchimp_sync`; nothing in this file knows about LMS doctypes.

Credentials are read from site config (`mailchimp_api_key`,
`mailchimp_client_list_id`, `mailchimp_parent_list_id`, optional
`mailchimp_server_prefix`), falling back to environment variables of the same
name in upper case. They are sent as HTTP basic auth, so the key never appears
in a URL, and nothing here returns it or writes it to a log.

Every failure is raised as a `MailchimpError` that says whether it is worth
retrying:

* `MailchimpTemporaryError`: rate limit, timeout, connection failure or 5xx.
  Its `ambiguous` flag is set when Mailchimp may have acted on the request
  anyway (a read timeout, a dropped connection, a 5xx).
* `MailchimpPermanentError`: any other 4xx. Retrying sends the same mistake.
  `MailchimpAuthError` (401/403) and `MailchimpNotConfigured` are permanent.

Requests that are safe to repeat are retried here with a short backoff. A
journey trigger is not safe to repeat, so it is only retried when the request
provably never reached Mailchimp.
"""

import hashlib
import os
import re
import time

import frappe
import requests
from urllib3.exceptions import NewConnectionError

TIMEOUT = 15
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1, 3)
# A worker should not sleep for minutes because a header said so.
MAX_RETRY_AFTER = 30

AUDIENCE_CEU = "ceu"
AUDIENCE_PARENTS = "parents"
AUDIENCE_CONFIG_KEYS = {
	AUDIENCE_CEU: "mailchimp_client_list_id",
	AUDIENCE_PARENTS: "mailchimp_parent_list_id",
}

_SERVER_PREFIX = re.compile(r"^[a-z]{2,4}\d{1,3}$")
_EMAIL = re.compile(r"[^\s@<>\"']+@[^\s@<>\"']+\.[^\s@<>\"']+")


class MailchimpError(Exception):
	temporary = False

	def __init__(self, message, status=None, ambiguous=False, retry_after=None):
		super().__init__(scrub(message))
		self.status = status
		self.ambiguous = ambiguous
		self.retry_after = retry_after


class MailchimpTemporaryError(MailchimpError):
	temporary = True


class MailchimpPermanentError(MailchimpError):
	pass


class MailchimpAuthError(MailchimpPermanentError):
	pass


class MailchimpNotConfigured(MailchimpPermanentError):
	pass


def scrub(text):
	"""Mailchimp error details quote the address they are about. Logs should not."""
	return _EMAIL.sub("<email>", str(text or ""))


def subscriber_hash(email):
	"""Mailchimp's member id: MD5 of the lower-cased address."""
	return hashlib.md5((email or "").strip().lower().encode("utf-8")).hexdigest()


def conf(key, default=""):
	"""Site config first, then the environment variable of the same name."""
	value = None
	if frappe.conf:
		value = frappe.conf.get(key)
	if value in (None, ""):
		value = os.environ.get(key.upper())
	return default if value in (None, "") else value


def get_list_id(audience):
	key = AUDIENCE_CONFIG_KEYS.get(audience)
	return str(conf(key)).strip() if key else ""


def is_configured():
	return bool(str(conf("mailchimp_api_key")).strip())


class MailchimpClient:
	def __init__(self, api_key=None, server_prefix=None, session=None):
		api_key = str(api_key or conf("mailchimp_api_key")).strip()
		if not api_key:
			raise MailchimpNotConfigured("Mailchimp API key is not configured")

		server_prefix = str(server_prefix or conf("mailchimp_server_prefix")).strip()
		if not server_prefix and "-" in api_key:
			# Mailchimp keys end in the data centre they belong to: "...-us8".
			server_prefix = api_key.rsplit("-", 1)[1]
		if not _SERVER_PREFIX.match(server_prefix or ""):
			raise MailchimpNotConfigured("Mailchimp server prefix is missing or malformed")

		self.base_url = f"https://{server_prefix}.api.mailchimp.com/3.0"
		self.session = session or requests.Session()
		self.session.auth = ("lms", api_key)

	# -- transport ---------------------------------------------------------

	def request(self, method, path, params=None, json=None, repeatable=True):
		"""One API call, retried when that is safe. Returns the decoded body,
		or None for an empty response."""
		for attempt in range(1, MAX_ATTEMPTS + 1):
			try:
				return self._send(method, path, params, json)
			except MailchimpTemporaryError as error:
				may_retry = repeatable or not error.ambiguous
				if attempt == MAX_ATTEMPTS or not may_retry:
					raise
				delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS)) - 1]
				if error.retry_after:
					delay = min(max(delay, error.retry_after), MAX_RETRY_AFTER)
				time.sleep(delay)

	def _send(self, method, path, params, json):
		label = f"{method} {path}"
		try:
			response = self.session.request(
				method, self.base_url + path, params=params, json=json, timeout=TIMEOUT
			)
		except requests.RequestException as error:
			raise MailchimpTemporaryError(
				f"{label}: {type(error).__name__}", ambiguous=not _never_sent(error)
			) from None

		status = response.status_code
		if status < 300:
			if status == 204 or not response.content:
				return None
			try:
				return response.json()
			except ValueError:
				return None

		message = f"{label}: HTTP {status} {_problem(response)}"
		if status == 429:
			raise MailchimpTemporaryError(message, status, retry_after=_retry_after(response))
		if status >= 500:
			raise MailchimpTemporaryError(message, status, ambiguous=True)
		if status in (401, 403):
			raise MailchimpAuthError(message, status)
		raise MailchimpPermanentError(message, status)

	# -- account and audiences ---------------------------------------------

	def ping(self):
		return self.request("GET", "/ping")

	def get_list(self, list_id):
		return self.request(
			"GET",
			f"/lists/{list_id}",
			params={"fields": "id,web_id,name,double_optin,marketing_permissions,stats.member_count"},
		)

	def get_merge_fields(self, list_id):
		body = self.request(
			"GET",
			f"/lists/{list_id}/merge-fields",
			params={"count": 100, "fields": "merge_fields.tag,merge_fields.name,merge_fields.type"},
		)
		return (body or {}).get("merge_fields", [])

	# -- contacts ----------------------------------------------------------

	def get_member(self, list_id, email):
		"""The contact, or None when the audience has never seen this address."""
		try:
			return self.request(
				"GET",
				f"/lists/{list_id}/members/{subscriber_hash(email)}",
				params={"fields": "id,email_address,status,merge_fields,tags"},
			)
		except MailchimpPermanentError as error:
			if error.status == 404:
				return None
			raise

	def get_status(self, list_id, email):
		"""subscribed, unsubscribed, cleaned, pending, transactional, archived, or None."""
		member = self.get_member(list_id, email)
		return member.get("status") if member else None

	def upsert_member(self, list_id, email, status_if_new, merge_fields=None):
		"""Create the contact, or update it if it exists. `status_if_new` only
		applies on creation: an existing contact keeps whatever status it has,
		so this can never resubscribe anyone."""
		body = {"email_address": email.strip(), "status_if_new": status_if_new}
		if merge_fields:
			body["merge_fields"] = merge_fields
		return self.request(
			"PUT",
			f"/lists/{list_id}/members/{subscriber_hash(email)}",
			params={"skip_merge_validation": "true"},
			json=body,
		)

	def update_member(self, list_id, email, merge_fields):
		"""Change merge fields on a contact that already exists. Never creates
		one and never touches the subscription status."""
		return self.request(
			"PATCH",
			f"/lists/{list_id}/members/{subscriber_hash(email)}",
			params={"skip_merge_validation": "true"},
			json={"merge_fields": merge_fields},
		)

	def subscribe_member(self, list_id, email, status="subscribed"):
		"""Opt in a contact who was added without marketing consent and has now
		given it. Only for a contact whose status is "transactional": the caller
		checks, so someone who unsubscribed is never resubscribed."""
		return self.request(
			"PATCH",
			f"/lists/{list_id}/members/{subscriber_hash(email)}",
			json={"status": status},
		)

	def unsubscribe_member(self, list_id, email):
		"""Stop marketing email to a contact who withdrew consent."""
		return self.request(
			"PATCH",
			f"/lists/{list_id}/members/{subscriber_hash(email)}",
			json={"status": "unsubscribed"},
		)

	def update_tags(self, list_id, email, add=(), remove=()):
		tags = [{"name": name, "status": "active"} for name in add]
		tags += [{"name": name, "status": "inactive"} for name in remove]
		if not tags:
			return None
		return self.request(
			"POST", f"/lists/{list_id}/members/{subscriber_hash(email)}/tags", json={"tags": tags}
		)

	# -- automations -------------------------------------------------------

	def trigger_journey(self, journey_id, step_id, email):
		"""Put a contact into a Customer Journey at an API trigger step.

		Mailchimp answers 204. This is the one call here that is not safe to
		repeat, so an ambiguous failure is raised straight away instead of
		being retried: the caller decides what a possible double entry costs.
		"""
		return self.request(
			"POST",
			f"/customer-journeys/journeys/{int(journey_id)}/steps/{int(step_id)}/actions/trigger",
			json={"email_address": email.strip()},
			repeatable=False,
		)


def _never_sent(error):
	"""True when the request cannot have reached Mailchimp."""
	if isinstance(error, (requests.exceptions.ConnectTimeout, requests.exceptions.SSLError)):
		return True
	if isinstance(error, requests.exceptions.ConnectionError):
		reason = getattr(error.args[0] if error.args else None, "reason", None)
		return isinstance(reason, NewConnectionError)
	return False


def _problem(response):
	try:
		body = response.json()
	except ValueError:
		return ""
	if not isinstance(body, dict):
		return ""
	return " - ".join(str(body[key]) for key in ("title", "detail") if body.get(key))


def _retry_after(response):
	try:
		return max(int(response.headers.get("Retry-After", "")), 0)
	except (TypeError, ValueError):
		return None


def test_connection():
	"""Read-only health check. Never raises and never returns the API key.

	Run it with:
	    bench --site <site> execute lms.lms.mailchimp.test_connection
	"""
	result = {"ok": False, "ping": None, "audiences": {}, "error": None}
	try:
		client = MailchimpClient()
		result["ping"] = (client.ping() or {}).get("health_status")
	except MailchimpError as error:
		result["error"] = f"{type(error).__name__}: {error}"
		return result

	result["ok"] = True
	for audience in AUDIENCE_CONFIG_KEYS:
		list_id = get_list_id(audience)
		if not list_id:
			result["audiences"][audience] = {"ok": False, "error": "list id is not configured"}
			result["ok"] = False
			continue
		try:
			details = client.get_list(list_id) or {}
			result["audiences"][audience] = {
				"ok": True,
				"name": details.get("name"),
				"double_optin": details.get("double_optin"),
				"member_count": (details.get("stats") or {}).get("member_count"),
				"merge_fields": [field.get("tag") for field in client.get_merge_fields(list_id)],
			}
		except MailchimpError as error:
			hint = ""
			if error.status == 404 and list_id.isdigit():
				hint = (
					" (this looks like the numeric web id from the Mailchimp dashboard URL;"
					" the API needs the audience id from Audience > Settings)"
				)
			result["audiences"][audience] = {"ok": False, "error": f"{type(error).__name__}: {error}{hint}"}
			result["ok"] = False
	return result
