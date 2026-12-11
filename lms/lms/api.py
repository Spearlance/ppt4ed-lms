"""API methods for the LMS."""

import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
import zipfile
from datetime import timedelta
from xml.dom.minidom import parseString

import frappe
from frappe import _
from frappe.integrations.frappe_providers.frappecloud_billing import (
	current_site_info,
	is_fc_site,
)
from frappe.translate import get_all_translations
from frappe.utils import (
	add_days,
	add_years,
	cint,
	date_diff,
	flt,
	format_date,
	get_datetime,
	getdate,
	now,
	today,
)
from frappe.utils.response import Response
from pypika import functions as fn

from lms.lms.doctype.course_lesson.course_lesson import save_progress
from lms.lms.utils import (
	LMS_MODERATOR_ROLES,
	LMS_ROLES,
	can_modify_course,
	can_modify_event,
	get_average_rating,
	get_course_details,
	get_event_details,
	get_field_meta,
	get_instructors,
	get_lesson_count,
	get_lms_route,
	has_lms_role,
	has_moderator_role,
	lms_send_template_mail,
)


@frappe.whitelist()
def get_user_info():
	if frappe.session.user == "Guest":
		return None

	user = frappe.db.get_value(
		"User",
		frappe.session.user,
		[
			"name", "email", "enabled", "user_image", "full_name", "user_type", "username", "bio", "headline",
			"license_type", "license_state", "professional_license_number",
		],
		as_dict=1,
	)
	user["roles"] = frappe.get_roles(user.name)
	# The in-app banner and the pre-checkout dialog key off this flag.
	from lms.lms.license import LICENSE_FIELDS
	user.license_complete = all((user.get(k) or "").strip() for k in LICENSE_FIELDS)
	user.is_system_manager = "System Manager" in user.roles
	user.is_global_admin = "Global Admin" in user.roles
	user.is_lms_admin = user.is_system_manager or user.is_global_admin
	user.is_moderator = "Moderator" in user.roles or user.is_system_manager or user.is_global_admin
	user.is_student = not user.is_moderator
	user.is_fc_site = is_fc_site()
	user.is_company_admin = frappe.db.exists(
		"Company Admin",
		{"user": frappe.session.user, "parenttype": "Company Account"}
	)

	# Membership and credit context
	from lms.lms.ceu_user_type import get_user_type
	user_type = get_user_type(frappe.session.user)
	if user_type.get("type") == "company":
		user.is_company_member = True
		user.membership_type = "company"
		user.company_account = user_type["company"]
		company_data = frappe.db.get_value(
			"Company Account", user_type["company"],
			["company_name", "low_credit_threshold"], as_dict=True
		)
		user.company_name = company_data.company_name if company_data else None
		user.low_credit_threshold = (company_data.low_credit_threshold or 8) if company_data else 8
		membership = user_type.get("membership")
		if membership:
			mem_data = frappe.db.get_value(
				"CEU Membership", membership,
				["credit_balance", "status"], as_dict=True
			)
			user.company_credit_balance = mem_data.credit_balance if mem_data else 0
			user.company_membership_status = mem_data.status if mem_data else None
		else:
			user.company_credit_balance = 0
			user.company_membership_status = None
	elif user_type.get("type") == "ppt_employee":
		user.is_company_member = False
		user.membership_type = "ppt_employee"
		user.membership_name = user_type.get("membership")
		user.credit_balance = 0
	elif user_type.get("type") == "professional":
		user.is_company_member = False
		membership = user_type.get("membership")
		if membership:
			mem_data = frappe.db.get_value(
				"CEU Membership", membership,
				["credit_balance", "status"], as_dict=True
			)
			user.membership_type = "professional"
			user.credit_balance = mem_data.credit_balance if mem_data else 0
			user.membership_status = mem_data.status if mem_data else None
		else:
			user.membership_type = "professional"
			user.credit_balance = 0
	else:
		user.is_company_member = False
		user.membership_type = "one_off"

	user.sitename = frappe.local.site
	user.developer_mode = frappe.conf.developer_mode
	if user.is_fc_site and user.is_system_manager:
		user.site_info = current_site_info()
	return user


@frappe.whitelist(allow_guest=True)
def get_translations():
	if frappe.session.user != "Guest":
		language = frappe.db.get_value("User", frappe.session.user, "language")
	else:
		language = frappe.db.get_single_value("System Settings", "language")
	return get_all_translations(language)


@frappe.whitelist()
def get_payment_field_meta():
	return get_field_meta(
		"LMS Payment",
		[
			"member",
			"billing_name",
			"source",
			"payment_for_document_type",
			"payment_for_document",
			"currency",
			"amount",
			"amount_with_gst",
			"original_amount",
			"discount_amount",
			"coupon",
			"coupon_code",
			"address",
			"gstin",
			"pan",
			"payment_id",
			"order_id",
			"member_consent",
		],
	)


@frappe.whitelist(allow_guest=True)
def get_job_details(job: str):
	return frappe.db.get_value(
		"Job Opportunity",
		job,
		[
			"job_title",
			"location",
			"country",
			"type",
			"work_mode",
			"company_name",
			"company_logo",
			"company_website",
			"name",
			"creation",
			"description",
			"owner",
		],
		as_dict=1,
	)


@frappe.whitelist(allow_guest=True)
def get_job_opportunities(filters: dict = None, orFilters: dict = None):
	if not filters:
		filters = {}

	jobs = frappe.get_all(
		"Job Opportunity",
		filters=filters,
		or_filters=orFilters,
		fields=[
			"job_title",
			"location",
			"country",
			"type",
			"work_mode",
			"company_name",
			"company_logo",
			"name",
			"creation",
			"description",
		],
		order_by="creation desc",
	)

	for job in jobs:
		job.description = frappe.utils.strip_html_tags(job.description)
		job.applicants = frappe.db.count("LMS Job Application", {"job": job.name})
	return jobs


@frappe.whitelist()
def get_chart_details():
	frappe.only_for(["System Manager", "Global Admin"])
	details = frappe._dict()
	details.enrollments = frappe.db.count("LMS Enrollment")
	details.courses = frappe.db.count(
		"LMS Course",
		{
			"published": 1,
			"upcoming": 0,
		},
	)
	details.users = frappe.db.count("User", {"enabled": 1, "name": ["not in", ("Administrator", "Guest")]})
	details.completions = frappe.db.count("LMS Enrollment", {"progress": ["like", "%100%"]})
	details.certifications = frappe.db.count("LMS Certificate", {"published": 1})
	return details


def get_file_info(file_url):
	"""Get file info for the given file URL."""
	file_info = frappe.db.get_value(
		"File", {"file_url": file_url}, ["file_name", "file_size", "file_url"], as_dict=1
	)
	return file_info


@frappe.whitelist(allow_guest=True)
def get_branding():
	"""Get branding details."""
	fields = ["app_name"]
	image_fields = ["banner_image", "footer_logo", "favicon", "app_logo"]
	fields = fields + image_fields
	settings = frappe._dict()

	for field in fields:
		value = frappe.get_cached_value("Website Settings", None, field)
		if field in image_fields and value:
			file_info = get_file_info(value)
			settings.update({field: json.loads(json.dumps(file_info))})
		else:
			settings.update({field: value})

	return settings


@frappe.whitelist()
def get_unsplash_photos(keyword: str = None):
	from lms.unsplash import get_by_keyword, get_list

	if keyword:
		return get_by_keyword(keyword)

	return frappe.cache().get_value("unsplash_photos", generator=get_list)


@frappe.whitelist()
def get_evaluator_details(evaluator: str):
	frappe.only_for("Moderator")

	if not frappe.db.exists("Google Calendar", {"user": evaluator}):
		calendar = frappe.new_doc("Google Calendar")
		calendar.update({"user": evaluator, "calendar_name": evaluator})
		calendar.insert()
	else:
		calendar = frappe.db.get_value(
			"Google Calendar", {"user": evaluator}, ["name", "authorization_code"], as_dict=1
		)

	if frappe.db.exists("Course Evaluator", {"evaluator": evaluator}):
		doc = frappe.get_doc("Course Evaluator", evaluator)
	else:
		doc = frappe.new_doc("Course Evaluator")
		doc.evaluator = evaluator
		doc.insert()
	for slot in doc.schedule:
		print(slot.start_time, slot.end_time)
	return {
		"slots": doc.as_dict(),
		"calendar": calendar.name,
		"is_authorised": calendar.authorization_code,
	}


@frappe.whitelist()
def get_certified_participants(filters: dict = None, start: int = 0, page_length: int = 100):
	query = get_certification_query(filters)
	query = query.orderby("issue_date", order=frappe.qb.desc).offset(start).limit(page_length)
	participants = query.run(as_dict=True)

	for participant in participants:
		details = get_certified_participant_details(participant.member)
		participant.update(details)

	return participants


def get_certified_participant_details(member: str):
	count = frappe.db.count("LMS Certificate", {"member": member})
	details = frappe.db.get_value(
		"User",
		member,
		["full_name", "user_image", "username", "country", "headline", "open_to"],
		as_dict=1,
	)
	details["certificate_count"] = count
	return details


def get_certification_query(filters: dict = None):
	Certificate = frappe.qb.DocType("LMS Certificate")
	User = frappe.qb.DocType("User")

	query = (
		frappe.qb.from_(Certificate)
		.select(Certificate.member, Certificate.issue_date)
		.distinct()
		.join(User)
		.on(Certificate.member == User.name)
		.where(Certificate.published == 1)
		.where(User.enabled == 1)
	)

	if filters:
		for field, value in filters.items():
			if field == "category":
				query = query.where(
					Certificate.course_title.like(f"%{value}%") | Certificate.event_title.like(f"%{value}%")
				)
			if field == "member_name":
				query = query.where(Certificate.member_name.like(value[1]))
			if field == "open_to_work":
				query = query.where(User.open_to == "Work")
			if field == "hiring":
				query = query.where(User.open_to == "Hiring")
	return query


@frappe.whitelist()
def get_count_of_certified_members(filters: dict = None):
	query = get_certification_query(filters)
	result = query.run(as_dict=True)
	return len(result) or 0


@frappe.whitelist()
def get_certification_categories():
	categories = []
	seen = set()
	docs = frappe.get_all(
		"LMS Certificate",
		filters={
			"published": 1,
		},
		fields=["course_title", "event_title"],
	)

	for doc in docs:
		category = doc.course_title if doc.course_title else doc.event_title
		if not category or category in seen:
			continue

		seen.add(category)
		categories.append({"label": category, "value": category})
	return categories


@frappe.whitelist()
def get_all_users():
	frappe.only_for(["Moderator"])
	users = frappe.get_all(
		"User",
		{
			"enabled": 1,
		},
		["name", "full_name", "user_image"],
	)

	return {user.name: user for user in users}


@frappe.whitelist(allow_guest=True)
def get_sidebar_settings():
	lms_settings = frappe.get_single("LMS Settings")
	if frappe.session.user == "Guest" and not lms_settings.allow_guest_access:
		return []

	sidebar_items = frappe._dict()
	items = [
		"courses",
		"batches",
		"certifications",
		"jobs",
		"statistics",
		"notifications",
		"programming_exercises",
	]
	for item in items:
		sidebar_items[item] = lms_settings.get(item)

	sidebar_items.custom_links = frappe.db.get_all(
		"LMS Sidebar Link",
		filters={"enabled": 1},
		fields=["name", "label", "url", "icon", "display_order"],
		order_by="display_order asc, label asc",
	)

	return sidebar_items


def _purge_lesson_links(lesson: str):
	"""Clear every doctype that links to a Course Lesson so the lesson itself
	can be deleted without tripping Frappe's link-integrity check.

	Refuses if Assignment Submissions exist — those are real student work and
	should be moved or removed deliberately, not as a side effect of a lesson
	delete. Reusable docs (quizzes) are detached rather than deleted so the
	admin can still find them under "unattached" filters.
	"""
	submission_count = frappe.db.count("LMS Assignment Submission", {"lesson": lesson})
	if submission_count:
		frappe.throw(
			_(
				"Cannot delete this lesson: {0} assignment submission(s) reference it. "
				"Remove or reassign those submissions first."
			).format(submission_count)
		)

	frappe.db.set_value("LMS Quiz", {"lesson": lesson}, "lesson", None)
	frappe.db.delete("LMS Course Progress", {"lesson": lesson})
	frappe.db.delete("LMS Video Watch Duration", {"lesson": lesson})
	frappe.db.delete("LMS Lesson Note", {"lesson": lesson})
	frappe.db.delete("Scheduled Flow", {"lesson": lesson})
	frappe.db.set_value(
		"LMS Enrollment", {"current_lesson": lesson}, "current_lesson", None
	)

	topics = frappe.get_all(
		"Discussion Topic",
		{"reference_doctype": "Course Lesson", "reference_docname": lesson},
		pluck="name",
	)
	for topic in topics:
		frappe.db.delete("Discussion Reply", {"topic": topic})
		frappe.db.delete("Discussion Topic", topic)


@frappe.whitelist()
def delete_lesson(lesson: str, chapter: str):
	course = frappe.db.get_value("Course Chapter", chapter, "course")
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to delete this lesson."), frappe.PermissionError)

	lessons = frappe.get_all(
		"Lesson Reference",
		{"parent": chapter},
		pluck="lesson",
		order_by="idx",
	)
	lessons.remove(lesson)
	frappe.db.delete("Lesson Reference", {"parent": chapter, "lesson": lesson})
	update_index(lessons, chapter)

	_purge_lesson_links(lesson)
	frappe.delete_doc("Course Lesson", lesson)


@frappe.whitelist()
def update_lesson_index(lesson: str, sourceChapter: str, targetChapter: str, idx: int):
	course = frappe.db.get_value("Course Chapter", sourceChapter, "course")
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to modify this lesson."), frappe.PermissionError)

	hasMoved = sourceChapter == targetChapter
	update_source_chapter(lesson, sourceChapter, idx, hasMoved)
	if not hasMoved:
		update_target_chapter(lesson, targetChapter, idx)


def update_source_chapter(lesson: str, chapter: str, idx: int, hasMoved: bool = False):
	lessons = frappe.get_all(
		"Lesson Reference",
		{
			"parent": chapter,
		},
		pluck="lesson",
		order_by="idx",
	)

	lessons.remove(lesson)
	if not hasMoved:
		frappe.db.delete("Lesson Reference", {"parent": chapter, "lesson": lesson})
	else:
		lessons.insert(idx, lesson)

	update_index(lessons, chapter)


def update_target_chapter(lesson: str, chapter: str, idx: int):
	lessons = frappe.get_all(
		"Lesson Reference",
		{
			"parent": chapter,
		},
		pluck="lesson",
		order_by="idx",
	)

	lessons.insert(idx, lesson)
	new_lesson_reference = frappe.new_doc("Lesson Reference")
	new_lesson_reference.update(
		{
			"lesson": lesson,
			"parent": chapter,
			"parenttype": "Course Chapter",
			"parentfield": "lessons",
		}
	)
	new_lesson_reference.insert()
	update_index(lessons, chapter)


def update_index(lessons: list, chapter: str):
	for row in lessons:
		frappe.db.set_value(
			"Lesson Reference", {"lesson": row, "parent": chapter}, "idx", lessons.index(row) + 1
		)


@frappe.whitelist()
def update_chapter_index(chapter: str, course: str, idx: int):
	"""Update the index of a chapter within a course"""

	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to modify this chapter."), frappe.PermissionError)

	chapters = frappe.get_all(
		"Chapter Reference",
		{"parent": course},
		pluck="chapter",
		order_by="idx",
	)

	if chapter in chapters:
		chapters.remove(chapter)

	chapters.insert(idx, chapter)

	for i, chapter_name in enumerate(chapters):
		frappe.db.set_value("Chapter Reference", {"chapter": chapter_name, "parent": course}, "idx", i + 1)


PPT_EMPLOYEE_DOMAINS = {"ppt4ed.com", "ppt4kids.com"}


def _is_ppt_employee_email(email: str) -> bool:
	if not email:
		return False
	_, _, domain = email.partition("@")
	return domain.lower() in PPT_EMPLOYEE_DOMAINS


def _ensure_ppt_employee_plan() -> str:
	"""Return name of an active CEU Membership Plan with plan_type=PPT Employee,
	creating a default one if none exists. Idempotent."""
	existing = frappe.db.get_value(
		"CEU Membership Plan",
		{"plan_type": "PPT Employee", "active": 1},
		"name",
	)
	if existing:
		return existing

	plan = frappe.get_doc({
		"doctype": "CEU Membership Plan",
		"title": "PPT Employee Plan",
		"plan_type": "PPT Employee",
		"ceu_hours": 0,
		"price": 0.0,
		"stripe_price_id": "",
		"active": 1,
		"display_order": 99,
		"is_recommended": 0,
	})
	plan.insert(ignore_permissions=True)
	return plan.name


def _mint_ppt_employee_membership(user_email: str) -> str:
	"""Idempotently grant the user an Active PPT Employee CEU Membership."""
	existing = frappe.db.get_value(
		"CEU Membership",
		{"member": user_email, "membership_type": "PPT Employee", "status": "Active"},
		"name",
	)
	if existing:
		return existing

	start = today()
	membership = frappe.get_doc({
		"doctype": "CEU Membership",
		"member": user_email,
		"plan": _ensure_ppt_employee_plan(),
		"membership_type": "PPT Employee",
		"status": "Active",
		"start_date": start,
		"end_date": add_years(start, 50),
		"credit_balance": 0.0,
	})
	membership.insert(ignore_permissions=True)
	return membership.name


@frappe.whitelist()
def invite_lms_member(
	email: str,
	first_name: str = "",
	last_name: str = "",
	roles: list[str] | str | None = None,
	company: str | None = None,
):
	"""Server-side replacement for the multi-step "add new member" flow that
	previously fired three calls from NewMemberModal.vue (frappe.client.insert
	+ save_role + add_member_to_company). Creates the User with
	`send_welcome_email=0` so we can deliver an LMS-branded welcome ourselves
	via the editable Email Template system.

	Frappe's stock welcome includes a `/update-password?key=...` magic link;
	we generate the same key but wrap it in our own template + brand. The
	standard /update-password page logs the user in after they set a password.
	"""
	frappe.only_for(LMS_MODERATOR_ROLES)

	email = (email or "").strip()
	if not email:
		frappe.throw(_("Email is required."))

	if isinstance(roles, str):
		try:
			roles = json.loads(roles)
		except (TypeError, ValueError):
			roles = [roles]
	roles = roles or []
	allowed_roles = {"Moderator", "LMS Student"}
	if not roles or not all(r in allowed_roles for r in roles):
		frappe.throw(_("Select at least one valid role."))

	if frappe.db.exists("User", email):
		frappe.throw(_("A user with this email already exists."))

	user = frappe.get_doc({
		"doctype": "User",
		"email": email,
		"first_name": (first_name or "").strip() or None,
		"last_name": (last_name or "").strip() or None,
		"enabled": 1,
		"send_welcome_email": 0,
		"user_type": "Website User",
		"roles": [{"role": role} for role in roles],
	})
	user.flags.ignore_permissions = True
	user.insert()

	if _is_ppt_employee_email(email):
		# PPT staff don't get a company assignment — they get a PPT Employee
		# membership that grants free enrollment via the existing credit system.
		company = None
		_mint_ppt_employee_membership(email)
	elif company:
		add_member_to_company(user_email=email, company_name=company)

	# Use Frappe's canonical reset_password() helper. It generates the key,
	# stores sha256_hash(key) in `reset_password_key` (the form
	# frappe.www.update_password expects for verification), sets the
	# `last_reset_password_key_generated_on` timestamp, and returns the full
	# absolute URL — including `&password_expired=true`. We tack on
	# `redirect_to=/lms` so successful password-set drops the user into the
	# Vue app instead of /app.
	setup_url = user.reset_password(send_email=False, password_expired=True) + "&redirect_to=/lms"

	full_name = " ".join(filter(None, [first_name, last_name])).strip() or email
	inviter_name = (
		frappe.db.get_value("User", frappe.session.user, "full_name")
		or frappe.session.user
	)
	role_label = "Instructor" if "Moderator" in roles else "Student"

	lms_send_template_mail(
		recipients=[email],
		default_subject=f"Welcome to PPT4ed, {first_name or full_name}",
		jinja_template="lms_member_welcome",
		args={
			"first_name": first_name or full_name,
			"full_name": full_name,
			"inviter_name": inviter_name,
			"setup_url": setup_url,
			"role_label": role_label,
			"company": company,
		},
		template_name="LMS Member Welcome",
		now=True,
		retry=3,
	)

	return {
		"status": "invited",
		"user": user.name,
		"name": user.name,
	}


@frappe.whitelist()
def get_members(start: int = 0, search: str = None):
	frappe.only_for(["Moderator"])
	filters = {"enabled": 1, "name": ["not in", ["Administrator", "Guest"]]}
	or_filters = {}

	if search:
		or_filters["full_name"] = ["like", f"%{search}%"]
		or_filters["email"] = ["like", f"%{search}%"]

	members = frappe.get_all(
		"User",
		filters=filters,
		fields=["name", "full_name", "user_image", "username", "last_active"],
		or_filters=or_filters,
		page_length=20,
		start=start,
	)

	for member in members:
		roles = frappe.get_all(
			"Has Role",
			{
				"parent": member.name,
				"parenttype": "User",
			},
			pluck="role",
		)
		if "Moderator" in roles:
			member.role = "Moderator"
		elif "LMS Student" in roles:
			member.role = "LMS Student"

	return members


def check_app_permission():
	"""Check if the user has permission to access the app."""
	if frappe.session.user == "Administrator":
		return True

	return has_lms_role()


@frappe.whitelist()
def save_evaluation_details(
	member: str,
	course: str,
	date: str,
	start_time: str,
	end_time: str,
	status: str,
	batch_name: str = None,
	evaluator: str = None,
	rating: float = 0,
	summary: str = None,
):
	"""
	Save evaluation details for a member against a course.
	"""
	frappe.only_for(["Moderator"])
	evaluation = frappe.db.exists("LMS Certificate Evaluation", {"member": member, "course": course})

	details = {
		"date": date,
		"start_time": start_time,
		"end_time": end_time,
		"status": status,
		"rating": rating / 5,
		"summary": summary,
		"batch_name": batch_name,
	}

	if evaluation:
		frappe.db.set_value("LMS Certificate Evaluation", evaluation, details)
		return evaluation
	else:
		doc = frappe.new_doc("LMS Certificate Evaluation")
		details.update(
			{
				"member": member,
				"course": course,
				"evaluator": evaluator,
			}
		)
		doc.update(details)
		doc.insert()
		return doc.name


@frappe.whitelist()
def save_certificate_details(
	member: str,
	issue_date: str,
	template: str,
	course: str = None,
	batch_name: str = None,
	evaluator: str = None,
	expiry_date: str = None,
	published: bool = True,
):
	"""
	Save certificate details for a member against a course.
	"""
	frappe.only_for(["Moderator"])
	certificate = frappe.db.exists("LMS Certificate", {"member": member, "course": course})

	details = {
		"published": published,
		"issue_date": issue_date,
		"expiry_date": expiry_date,
		"template": template,
		"event_name": batch_name,
	}

	if certificate:
		frappe.db.set_value("LMS Certificate", certificate, details)
		return certificate
	else:
		doc = frappe.new_doc("LMS Certificate")
		details.update(
			{
				"member": member,
				"course": course,
				"evaluator": evaluator,
			}
		)
		doc.update(details)
		doc.insert()
		return doc.name


@frappe.whitelist()
def delete_documents(doctype: str, documents: list):
	frappe.only_for("Moderator")
	meta = frappe.get_meta(doctype)
	non_lms_allowed = ["Payment Gateway", "Email Template"]
	if meta.module != "LMS" and doctype not in non_lms_allowed:
		frappe.throw(_("Deletion not allowed for {0}").format(doctype))
	for doc in documents:
		if not isinstance(doc, str) or not doc.strip():
			frappe.throw(_("Invalid document name"))
		frappe.delete_doc(doctype, doc)


def get_transformed_fields(meta: list, data: dict = None):
	transformed_fields = []
	for row in meta:
		if row.fieldtype not in ["Column Break", "Section Break"]:
			if row.fieldtype in ["Attach", "Attach Image"]:
				fieldtype = "Upload"
				if data and data.get(row.fieldname):
					data[row.fieldname] = get_file_info(data.get(row.fieldname))
			elif row.fieldtype == "Check":
				fieldtype = "checkbox"
			else:
				fieldtype = row.fieldtype

			field = {
				"label": row.label,
				"name": row.fieldname,
				"type": fieldtype,
			}

			if row.reqd:
				field["reqd"] = 1

			if row.options:
				field["options"] = row.options

			if row.default:
				field["default"] = row.default

			if row.description:
				field["description"] = row.description

			transformed_fields.append(field)

	return transformed_fields


@frappe.whitelist()
def get_new_gateway_fields(doctype: str):
	frappe.only_for("Moderator")
	try:
		meta = frappe.get_meta(doctype).fields
	except Exception:
		frappe.throw(_("{0} not found").format(doctype))

	transformed_fields = get_transformed_fields(meta)

	return transformed_fields


@frappe.whitelist()
def get_announcements(batch: str):
	roles = frappe.get_roles()
	is_batch_student = frappe.db.exists(
		"LMS Event Registration", {"event": batch, "member": frappe.session.user}
	)
	is_admin = "Moderator" in roles

	if not (is_batch_student or is_admin):
		frappe.throw(
			_("You do not have permission to access announcements for this event."), frappe.PermissionError
		)

	communications = frappe.get_all(
		"Communication",
		filters={
			"reference_doctype": "LMS Event",
			"reference_name": batch,
		},
		fields=[
			"name",
			"subject",
			"content",
			"recipients",
			"cc",
			"communication_date",
			"sender",
			"sender_full_name",
		],
		order_by="communication_date desc",
	)

	for communication in communications:
		communication.image = frappe.get_cached_value("User", communication.sender, "user_image")

	return communications


@frappe.whitelist()
def post_event_announcement(event: str, subject: str, body: str):
	"""Post an announcement to an event. Records a Communication doc, then
	enqueues a single BCC email to enrolled students plus an in-app
	Notification Log fan-out (mirrors the PR #43 published-event pattern).
	"""
	if not can_modify_event(event):
		frappe.throw(
			_("You do not have permission to post announcements for this event."),
			frappe.PermissionError,
		)

	subject = (subject or "").strip()
	body = (body or "").strip()
	if not subject:
		frappe.throw(_("Subject is required."))
	if not body:
		frappe.throw(_("Announcement body is required."))

	students = frappe.get_all(
		"LMS Event Registration", {"event": event}, pluck="member"
	)
	if not students:
		frappe.throw(_("This event has no enrolled attendees yet."))

	event_doc = frappe.db.get_value(
		"LMS Event", event, ["name", "title"], as_dict=True
	)
	if not event_doc:
		frappe.throw(_("Event not found."))

	sender = frappe.session.user
	sender_email = frappe.db.get_value("User", sender, "email") or sender
	sender_full_name = frappe.db.get_value("User", sender, "full_name") or sender

	communication = frappe.get_doc(
		{
			"doctype": "Communication",
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Sent",
			"subject": subject,
			"content": body,
			"sender": sender,
			"sender_full_name": sender_full_name,
			"recipients": sender_email,
			"reference_doctype": "LMS Event",
			"reference_name": event,
			"communication_date": now(),
		}
	)
	communication.flags.ignore_permissions = True
	communication.insert()

	frappe.enqueue(
		"lms.lms.api._fan_out_event_announcement",
		queue="short",
		timeout=300,
		event=event_doc.name,
		event_title=event_doc.title,
		subject=subject,
		body=body,
		sender=sender,
		sender_email=sender_email,
		sender_full_name=sender_full_name,
		students=students,
	)

	return communication.name


@frappe.whitelist()
def delete_event_announcement(communication: str):
	"""Delete an event announcement (stored as a Communication record).
	Permitted for users who can_modify_event the linked event."""
	row = frappe.db.get_value(
		"Communication",
		communication,
		["name", "reference_doctype", "reference_name"],
		as_dict=True,
	)
	if not row or row.reference_doctype != "LMS Event":
		frappe.throw(_("Announcement not found."))

	if not can_modify_event(row.reference_name):
		frappe.throw(
			_("You do not have permission to delete announcements for this event."),
			frappe.PermissionError,
		)

	frappe.delete_doc("Communication", row.name, ignore_permissions=True)
	return row.name


@frappe.whitelist()
def submit_event_survey(event: str, results, quiz: str = None):
	"""Submit the post-event feedback survey for an event the caller is enrolled in.

	Mirrors `submit_quiz` but keys the submission to the event (not a course)
	and skips the course-progress side effect of `save_progress_after_quiz`.
	On success, auto-mints the event certificate. The `quiz` arg is accepted
	(and ignored) so the frontend Quiz component can pass its standard params
	without modification — the survey quiz is always derived from the event.
	"""
	from lms.lms.doctype.lms_quiz.lms_quiz import create_submission, process_results
	from lms.lms.doctype.lms_event.lms_event import maybe_auto_mint_event_certificate

	if isinstance(results, str):
		results = json.loads(results)

	event_doc = frappe.db.get_value(
		"LMS Event",
		event,
		["name", "title", "certification", "survey_quiz"],
		as_dict=True,
	)
	if not event_doc:
		frappe.throw(_("Event not found."))
	if not event_doc.certification or not event_doc.survey_quiz:
		frappe.throw(_("This event does not have a feedback survey."))

	user = frappe.session.user
	if user == "Guest":
		frappe.throw(_("You must be logged in to submit a survey."), frappe.PermissionError)

	is_enrolled = frappe.db.exists(
		"LMS Event Registration", {"event": event, "member": user}
	)
	if not is_enrolled:
		frappe.throw(_("You are not enrolled in this event."), frappe.PermissionError)

	details = get_event_details(event)
	if not details.get("survey_open"):
		frappe.throw(_("The feedback survey is not yet available for this event."))

	if frappe.db.exists(
		"LMS Quiz Submission",
		{"event_name": event, "member": user, "quiz": event_doc.survey_quiz},
	):
		frappe.throw(_("You have already submitted the survey for this event."))

	quiz_details = frappe.db.get_value(
		"LMS Quiz",
		event_doc.survey_quiz,
		[
			"name",
			"total_marks",
			"passing_percentage",
			"lesson",
			"course",
			"enable_negative_marking",
			"marks_to_cut",
			"is_survey",
		],
		as_dict=1,
	)
	if not quiz_details or not quiz_details.is_survey:
		frappe.throw(_("Survey quiz misconfigured."))

	data = process_results(results, quiz_details)
	submission = create_submission(
		event_doc.survey_quiz,
		data["results"],
		quiz_details.total_marks,
		quiz_details.passing_percentage,
	)
	submission.db_set("event_name", event, update_modified=False)
	# The shared survey quiz may have a course set via fetch_from; clear it so
	# license/CEU lookups branch on event_name cleanly.
	submission.db_set("course", None, update_modified=False)

	cert_name = maybe_auto_mint_event_certificate(user, event)

	# Match the shape returned by lms.lms.doctype.lms_quiz.lms_quiz.submit_quiz
	# so the shared Quiz Vue component can read quizSubmission.data uniformly.
	return {
		"score": 0,
		"score_out_of": quiz_details.total_marks,
		"submission": submission.name,
		"pass": True,
		"percentage": 100,
		"is_open_ended": data.get("is_open_ended", False),
		"is_survey": True,
		"certificate": cert_name,
	}


@frappe.whitelist()
def submit_event_quiz(event: str, results, quiz: str = None):
	"""Submit a scored attempt at an event's credit quiz (Online Quiz mode).

	Mirrors `submit_quiz` but keys the submission to the event so the credit
	gate can find it, and never touches course progress. Attempt limits come
	from the quiz's `max_attempts` (enforced by the submission controller).
	On a passing score, auto-mints the certificate if the survey is already
	in; otherwise the cert mints when the survey lands. The `quiz` arg is
	accepted (and ignored) so the shared Quiz component can pass its standard
	params — the credit quiz is always derived from the event.
	"""
	from lms.lms.doctype.lms_event.lms_event import (
		CREDIT_VERIFICATION_ONLINE,
		get_credit_event_doc,
		get_credit_verification,
		maybe_auto_mint_event_certificate,
	)
	from lms.lms.doctype.lms_quiz.lms_quiz import create_submission, process_results

	if isinstance(results, str):
		results = json.loads(results)

	event_doc = get_credit_event_doc(event)
	if not event_doc:
		frappe.throw(_("Event not found."))
	if (
		not event_doc.certification
		or get_credit_verification(event_doc) != CREDIT_VERIFICATION_ONLINE
		or not event_doc.credit_quiz
	):
		frappe.throw(_("This event does not have an online credit quiz."))

	user = frappe.session.user
	if user == "Guest":
		frappe.throw(_("You must be logged in to take the quiz."), frappe.PermissionError)

	if not frappe.db.exists("LMS Event Registration", {"event": event, "member": user}):
		frappe.throw(_("You are not enrolled in this event."), frappe.PermissionError)

	details = get_event_details(event)
	if not details.get("credit_quiz_open"):
		frappe.throw(_("The quiz is not yet available for this event."))

	quiz_details = frappe.db.get_value(
		"LMS Quiz",
		event_doc.credit_quiz,
		[
			"name",
			"total_marks",
			"passing_percentage",
			"lesson",
			"course",
			"enable_negative_marking",
			"marks_to_cut",
			"is_survey",
		],
		as_dict=1,
	)
	if not quiz_details or quiz_details.is_survey:
		frappe.throw(_("Credit quiz misconfigured."))

	data = process_results(results, quiz_details)
	score = data["score"]
	score_out_of = quiz_details.total_marks
	percentage = (score / score_out_of) * 100 if score_out_of else 0

	submission = create_submission(
		event_doc.credit_quiz,
		data["results"],
		score_out_of,
		quiz_details.passing_percentage,
	)
	submission.db_set("event_name", event, update_modified=False)
	# A quiz reused from a course carries course via fetch_from; clear it so
	# nothing downstream mistakes this for lesson progress.
	submission.db_set("course", None, update_modified=False)

	passed = percentage >= (quiz_details.passing_percentage or 0)
	cert_name = maybe_auto_mint_event_certificate(user, event) if passed else None

	return {
		"score": score,
		"score_out_of": score_out_of,
		"submission": submission.name,
		"pass": passed,
		"percentage": percentage,
		"is_open_ended": data.get("is_open_ended", False),
		"is_survey": False,
		"certificate": cert_name,
	}


@frappe.whitelist()
def get_event_survey_qr(event: str):
	"""Return a base64 PNG QR code that points at the event detail page.
	Restricted to instructors/admins (anyone who can_modify_event)."""
	if not can_modify_event(event):
		frappe.throw(
			_("You do not have permission to access this event's QR code."),
			frappe.PermissionError,
		)

	import base64
	import io

	import qrcode

	event_url = frappe.utils.get_url(get_lms_route(f"events/{event}"))
	img = qrcode.make(event_url, box_size=10, border=2)
	buf = io.BytesIO()
	img.save(buf, format="PNG")
	encoded = base64.b64encode(buf.getvalue()).decode("ascii")

	return {
		"url": event_url,
		"data_uri": f"data:image/png;base64,{encoded}",
	}


@frappe.whitelist()
def export_event_attendees_csv(event: str):
	"""Build a CSV of an event's attendees with their professional license info.
	Returned as JSON ({filename, csv}) so the frontend can trigger a Blob download.
	Restricted to instructors/admins (can_modify_event)."""
	if not can_modify_event(event):
		frappe.throw(
			_("You do not have permission to export attendees for this event."),
			frappe.PermissionError,
		)

	import csv as csv_module
	import io

	rows = frappe.db.sql(
		"""
		SELECT
			u.first_name,
			u.last_name,
			u.email,
			u.professional_license_number,
			u.license_type,
			u.license_state
		FROM `tabLMS Event Registration` reg
		JOIN `tabUser` u ON u.name = reg.member
		WHERE reg.event = %s
		ORDER BY u.last_name, u.first_name
		""",
		event,
		as_dict=True,
	)

	buf = io.StringIO()
	writer = csv_module.writer(buf)
	writer.writerow(
		[
			"First Name",
			"Last Name",
			"Email",
			"License Number",
			"License State",
			"License Type",
		]
	)
	for r in rows:
		writer.writerow(
			[
				r.first_name or "",
				r.last_name or "",
				r.email or "",
				r.professional_license_number or "",
				r.license_state or "",
				r.license_type or "",
			]
		)

	title = frappe.db.get_value("LMS Event", event, "title") or event
	safe_title = re.sub(r"[^\w\-]+", "_", title).strip("_") or "event"
	filename = f"{safe_title}_attendees_{frappe.utils.today()}.csv"

	return {
		"filename": filename,
		"csv": buf.getvalue(),
		"count": len(rows),
	}


@frappe.whitelist()
def export_event_survey_responses_csv(event: str):
	"""Build a CSV of an event's survey responses in wide format — one row per
	submission, one column per question. Returned as JSON ({filename, csv}) so
	the frontend can trigger a Blob download. Restricted to can_modify_event."""
	if not can_modify_event(event):
		frappe.throw(
			_("You do not have permission to export survey responses for this event."),
			frappe.PermissionError,
		)

	event_doc = frappe.db.get_value(
		"LMS Event", event, ["title", "survey_quiz"], as_dict=True
	)
	if not event_doc or not event_doc.survey_quiz:
		frappe.throw(_("This event has no survey configured."))

	import csv as csv_module
	import io

	questions = frappe.get_all(
		"LMS Quiz Question",
		filters={"parent": event_doc.survey_quiz, "parenttype": "LMS Quiz"},
		fields=["question", "question_detail", "idx"],
		order_by="idx asc",
	)

	submissions = frappe.get_all(
		"LMS Quiz Submission",
		filters={"event_name": event, "quiz": event_doc.survey_quiz},
		fields=["name", "member", "member_name", "creation"],
		order_by="creation desc",
	)

	answers_by_submission = {}
	if submissions:
		result_rows = frappe.get_all(
			"LMS Quiz Result",
			filters={"parent": ["in", [s.name for s in submissions]]},
			fields=["parent", "question_name", "answer"],
		)
		for r in result_rows:
			answers_by_submission.setdefault(r.parent, {})[r.question_name] = r.answer

	member_info = {}
	if submissions:
		users = frappe.get_all(
			"User",
			filters={"name": ["in", [s.member for s in submissions]]},
			fields=["name", "first_name", "last_name", "email"],
		)
		member_info = {u.name: u for u in users}

	buf = io.StringIO()
	writer = csv_module.writer(buf)
	header = ["First Name", "Last Name", "Email", "Submitted On"] + [
		q.question_detail or q.question for q in questions
	]
	writer.writerow(header)

	for s in submissions:
		user = member_info.get(s.member, frappe._dict())
		answers = answers_by_submission.get(s.name, {})
		row = [
			user.first_name or "",
			user.last_name or "",
			user.email or s.member or "",
			frappe.utils.format_datetime(s.creation, "yyyy-MM-dd HH:mm"),
		]
		for q in questions:
			row.append(answers.get(q.question, "") or "")
		writer.writerow(row)

	safe_title = re.sub(r"[^\w\-]+", "_", event_doc.title or event).strip("_") or "event"
	filename = f"{safe_title}_survey_responses_{frappe.utils.today()}.csv"

	return {
		"filename": filename,
		"csv": buf.getvalue(),
		"count": len(submissions),
	}


def _fan_out_event_announcement(
	event,
	event_title,
	subject,
	body,
	sender,
	sender_email,
	sender_full_name,
	students,
):
	"""Background job: send the BCC email and create in-app notifications."""
	from frappe.desk.doctype.notification_log.notification_log import make_notification_logs

	brand_name = frappe.db.get_single_value("Website Settings", "app_name") or "PPT4Ed"
	brand_logo = frappe.db.get_single_value("Website Settings", "banner_image")
	event_url = frappe.utils.get_url(get_lms_route(f"events/{event}"))

	args = {
		"brand_name": brand_name,
		"brand_logo": brand_logo,
		"event_title": event_title,
		"event_url": event_url,
		"instructor_name": sender_full_name,
		"announcement_subject": subject,
		"announcement_body": body,
	}

	lms_send_template_mail(
		recipients=[sender_email],
		default_subject=f"[{event_title}] {subject}",
		jinja_template="event_announcement",
		args=args,
		template_name="Event Announcement",
		bcc=students,
		reply_to=sender_email,
		reference_doctype="LMS Event",
		reference_name=event,
	)

	notification = frappe._dict(
		{
			"subject": _("{0} posted an announcement in {1}").format(
				frappe.bold(sender_full_name), frappe.bold(event_title)
			),
			"email_content": subject,
			"document_type": "LMS Event",
			"document_name": event,
			"from_user": sender,
			"type": "Alert",
			"link": get_lms_route(f"events/{event}#announcements"),
		}
	)
	make_notification_logs(notification, students)


@frappe.whitelist()
def delete_course(course: str):
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to delete this course."), frappe.PermissionError)

	frappe.db.delete("LMS Enrollment", {"course": course})
	frappe.db.delete("LMS Course Progress", {"course": course})
	frappe.db.delete("LMS Certificate", {"course": course})
	frappe.db.delete("Batch Course", {"course": course})
	frappe.db.delete("LMS Course Review", {"course": course})
	frappe.db.set_value("LMS Quiz", {"course": course}, {"course": None, "lesson": None})
	frappe.db.set_value("LMS Quiz Submission", {"course": course}, "course", None)

	chapters = frappe.get_all("Course Chapter", {"course": course}, pluck="name")
	frappe.db.delete("Chapter Reference", {"parent": course})

	for chapter in chapters:
		lessons = frappe.get_all("Course Lesson", {"chapter": chapter}, pluck="name")

		frappe.db.delete("Lesson Reference", {"parent": chapter})

		for lesson in lessons:
			topics = frappe.get_all(
				"Discussion Topic",
				{"reference_doctype": "Course Lesson", "reference_docname": lesson},
				pluck="name",
			)

			for topic in topics:
				frappe.db.delete("Discussion Reply", {"topic": topic})
				frappe.db.delete("Discussion Topic", topic)

			frappe.delete_doc("Course Lesson", lesson)

	for chapter in chapters:
		frappe.delete_doc("Course Chapter", chapter)

	frappe.delete_doc("LMS Course", course)


# Records that mean real people or money are attached to an event. An event
# with any of these can never be deleted; it has to be unpublished instead.
EVENT_DELETE_BLOCKERS = (
	("LMS Event Registration", {"event": "{event}"}, "registered attendee(s)"),
	(
		"LMS Payment",
		{"payment_for_document_type": "LMS Event", "payment_for_document": "{event}"},
		"payment record(s)",
	),
	("LMS Certificate", {"event_name": "{event}"}, "issued certificate(s)"),
	("LMS Certificate Request", {"event_name": "{event}"}, "certificate request(s)"),
	("LMS Quiz Submission", {"event_name": "{event}"}, "quiz or survey submission(s)"),
	("LMS Enrollment", {"enrollment_from_event": "{event}"}, "course enrollment(s)"),
	("LMS Live Class", {"event_name": "{event}"}, "live class(es)"),
	("LMS Upsell Offer", {"original_event": "{event}"}, "upsell offer(s)"),
)


def get_event_delete_blockers(event: str) -> list[str]:
	"""Human-readable reasons this event must not be deleted (empty = safe)."""
	blockers = []
	for doctype, filters, label in EVENT_DELETE_BLOCKERS:
		if not frappe.db.table_exists(doctype):
			continue
		resolved = {key: (event if value == "{event}" else value) for key, value in filters.items()}
		count = frappe.db.count(doctype, resolved)
		if count:
			blockers.append(f"{count} {label}")
	return blockers


@frappe.whitelist(methods=["POST"])
def delete_event(event: str):
	"""Delete an event that nobody has registered for, paid for or earned
	anything from. Anything with attendee data is refused outright, so a
	stray click can never wipe a real event's roster."""
	if frappe.session.user == "Guest" or not can_modify_event(event):
		frappe.throw(_("You do not have permission to delete this event."), frappe.PermissionError)

	# Lock the row so a registration cannot land between the check and the delete.
	if not frappe.db.get_value("LMS Event", event, "name", for_update=True):
		frappe.throw(_("Event not found."), frappe.DoesNotExistError)

	blockers = get_event_delete_blockers(event)
	if blockers:
		frappe.throw(
			_("This event cannot be deleted because it has {0}. Cancel it instead.").format(
				", ".join(blockers)
			),
			title=_("Event has attendee data"),
		)

	from lms.lms.event_materials import delete_materials_for_event

	delete_materials_for_event(event)
	delete_batch_discussions(event)
	# delete_doc (not a raw SQL delete) removes the child tables and re-checks
	# every remaining link, so an unanticipated reference also stops the delete.
	frappe.delete_doc("LMS Event", event, ignore_permissions=True)
	return event


@frappe.whitelist(methods=["POST"])
def delete_batch(batch: str):
	"""Legacy name; same guarded behaviour as delete_event."""
	return delete_event(batch)


def delete_batch_discussions(batch: str):
	topics = frappe.get_all(
		"Discussion Topic",
		{"reference_doctype": "LMS Event", "reference_docname": batch},
		pluck="name",
	)

	for topic in topics:
		frappe.db.delete("Discussion Reply", {"topic": topic})
		frappe.db.delete("Discussion Topic", topic)


def give_discussions_permission():
	doctypes = ["Discussion Topic", "Discussion Reply"]
	roles = ["LMS Student", "Moderator"]
	for doctype in doctypes:
		for role in roles:
			if not frappe.db.exists("Custom DocPerm", {"parent": doctype, "role": role}):
				frappe.get_doc(
					{
						"doctype": "Custom DocPerm",
						"parent": doctype,
						"role": role,
						"read": 1,
						"write": 1,
						"create": 1,
						"delete": 1,
						"if_owner": 0 if role == "Moderator" else 1,
					}
				).save()


@frappe.whitelist()
def upsert_chapter(
	title: str,
	course: str,
	is_scorm_package: bool,
	scorm_package: dict = None,
	name: str = None,
	is_bonus: bool = False,
):
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to modify this chapter."), frappe.PermissionError)

	values = frappe._dict(
		{
			"title": title,
			"course": course,
			"is_scorm_package": is_scorm_package,
			"is_bonus": 1 if is_bonus else 0,
		}
	)

	if is_scorm_package:
		scorm_package = frappe._dict(scorm_package)
		extract_path = extract_package(course, title, scorm_package)

		values.update(
			{
				"scorm_package": scorm_package.name,
				"scorm_package_path": extract_path.split("public")[1],
				"manifest_file": get_manifest_file(extract_path).split("public")[1],
				"launch_file": get_launch_file(extract_path).split("public")[1],
			}
		)

	if name:
		chapter = frappe.get_doc("Course Chapter", name)
	else:
		chapter = frappe.new_doc("Course Chapter")

	chapter.update(values)
	# Role gate above (can_modify_course) already authorized this; the
	# Course Chapter doctype perm table omits Global Admin (see
	# feedback_global_admin_doctype_perms), so the framework's perm check
	# would otherwise 403 for them.
	chapter.save(ignore_permissions=True)

	if is_scorm_package and not len(chapter.lessons):
		add_lesson(title, chapter.name, course, 1)

	return chapter


def extract_package(course: str, title: str, scorm_package: dict):
	package = frappe.get_doc("File", scorm_package.name)
	zip_path = package.get_full_path()
	scorm_root = os.path.realpath(frappe.get_site_path("public", "scorm"))
	extract_path = frappe.get_site_path("public", "scorm", course, title)

	if not os.path.realpath(extract_path).startswith(scorm_root + os.sep):
		frappe.throw(_("Invalid course or chapter name"))

	with zipfile.ZipFile(zip_path, "r") as zf:
		dest = os.path.realpath(extract_path)
		for name in zf.namelist():
			target = os.path.realpath(os.path.join(extract_path, name))
			if not target.startswith(dest + os.sep) and target != dest:
				frappe.throw(_("Invalid file path in package"))
		zf.extractall(extract_path)

	return extract_path


def check_for_malicious_code(zip_path):
	suspicious_patterns = [
		# Unsafe inline JavaScript
		r'on(click|load|mouseover|error|submit|focus|blur|change|keyup|keydown|keypress|resize)=".*?"',  # Inline event handlers (e.g., onerror, onclick)
		r'<script.*?src=["\']http',  # External script tags
		r"eval\(",  # Usage of eval()
		r"Function\(",  # Usage of Function constructor
		r"(btoa|atob)\(",  # Base64 encoding/decoding
		# Dangerous XML patterns
		r"<!ENTITY",  # XXE-related
		r"<\?xml-stylesheet .*?>",  # External stylesheets in XML
	]

	with zipfile.ZipFile(zip_path, "r") as zf:
		for file_name in zf.namelist():
			if file_name.endswith((".html", ".js", ".xml")):
				with zf.open(file_name) as file:
					content = file.read().decode("utf-8", errors="ignore")
					for pattern in suspicious_patterns:
						if re.search(pattern, content):
							frappe.throw(_("Suspicious pattern found in {0}: {1}").format(file_name, pattern))


def get_manifest_file(extract_path: str):
	manifest_file = None
	for root, _dirs, files in os.walk(extract_path):
		for file in files:
			if file == "imsmanifest.xml":
				manifest_file = os.path.join(root, file)
				break
		if manifest_file:
			break
	return manifest_file


def get_launch_file(extract_path: str):
	launch_file = None
	manifest_file = get_manifest_file(extract_path)

	if manifest_file:
		with open(manifest_file) as file:
			data = file.read()
			dom = parseString(data)
			resource = dom.getElementsByTagName("resource")
			for res in resource:
				if (
					res.getAttribute("adlcp:scormtype") == "sco"
					or res.getAttribute("adlcp:scormType") == "sco"
				):
					launch_file = res.getAttribute("href")
					break

		if launch_file:
			launch_file = os.path.join(os.path.dirname(manifest_file), launch_file)

	return launch_file


def add_lesson(title: str, chapter: str, course: str, idx: int):
	lesson = frappe.new_doc("Course Lesson")
	lesson.update(
		{
			"title": title,
			"chapter": chapter,
			"course": course,
		}
	)
	lesson.insert()

	lesson_reference = frappe.new_doc("Lesson Reference")
	lesson_reference.update(
		{
			"lesson": lesson.name,
			"idx": idx,
			"parent": chapter,
			"parenttype": "Course Chapter",
			"parentfield": "lessons",
		}
	)
	lesson_reference.insert()


@frappe.whitelist()
def delete_chapter(chapter: str):
	course = frappe.db.get_value("Course Chapter", chapter, "course")
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to delete this chapter."), frappe.PermissionError)

	chapterInfo = frappe.db.get_value(
		"Course Chapter", chapter, ["is_scorm_package", "scorm_package_path"], as_dict=True
	)

	if chapterInfo.is_scorm_package:
		delete_scorm_package(chapterInfo.scorm_package_path)

	course = frappe.db.get_value("Chapter Reference", {"chapter": chapter}, "parent")

	# Cascade-delete each lesson in this chapter through the same purge path
	# so we never orphan linked Quizzes / Notes / Watch Durations / Progress.
	# Previously this used `frappe.db.delete("Course Lesson", {"chapter": chapter})`
	# which bypasses Frappe's link check and left dangling references everywhere.
	lessons = frappe.get_all("Course Lesson", {"chapter": chapter}, pluck="name")
	for lesson in lessons:
		_purge_lesson_links(lesson)
		frappe.delete_doc("Course Lesson", lesson)

	frappe.db.delete("Chapter Reference", {"chapter": chapter})
	frappe.db.delete("Lesson Reference", {"parent": chapter})
	frappe.db.delete("Course Chapter", chapter)

	# reset chapter reference index after deletion
	if course:
		chapters = frappe.get_all(
			"Chapter Reference", filters={"parent": course}, fields=["name"], order_by="idx asc"
		)

		i = 1
		for chapter in chapters:
			frappe.db.set_value("Chapter Reference", chapter.name, "idx", i)
			i += 1


def delete_scorm_package(scorm_package_path: str):
	scorm_package_path = frappe.get_site_path("public", scorm_package_path[1:])
	if os.path.exists(scorm_package_path):
		shutil.rmtree(scorm_package_path)


@frappe.whitelist()
def mark_lesson_progress(course: str, chapter_number: int, lesson_number: int):
	chapter_name = frappe.get_value("Chapter Reference", {"parent": course, "idx": chapter_number}, "chapter")
	lesson_name = frappe.get_value(
		"Lesson Reference", {"parent": chapter_name, "idx": lesson_number}, "lesson"
	)
	save_progress(lesson_name, course)


@frappe.whitelist()
def get_heatmap_data(member: str, base_days: int = 200):
	if not has_moderator_role():
		frappe.throw(_("You do not have permission to access heatmap data."), frappe.PermissionError)

	base_date, start_date, number_of_days, days = calculate_date_ranges(base_days)
	date_count = initialize_date_count(days)

	lesson_completions, quiz_submissions, assignment_submissions = fetch_activity_data(member, start_date)
	count_dates(lesson_completions, date_count)
	count_dates(quiz_submissions, date_count)
	count_dates(assignment_submissions, date_count)

	heatmap_data, labels, total_activities, weeks = prepare_heatmap_data(
		start_date, number_of_days, date_count
	)

	return {
		"heatmap_data": heatmap_data,
		"labels": labels,
		"total_activities": total_activities,
		"weeks": weeks,
	}


def calculate_date_ranges(base_days: int):
	today = format_date(now(), "YYYY-MM-dd")
	day_today = get_datetime(today).strftime("%w")
	padding_end = 6 - cint(day_today)

	base_date = add_days(today, -base_days)
	day_of_base_date = cint(get_datetime(base_date).strftime("%w"))
	start_date = add_days(base_date, -day_of_base_date)
	number_of_days = base_days + day_of_base_date + padding_end
	days = [add_days(start_date, i) for i in range(number_of_days + 1)]

	return base_date, start_date, number_of_days, days


def initialize_date_count(days: list):
	return {format_date(day, "YYYY-MM-dd"): 0 for day in days}


def fetch_activity_data(member: str, start_date: str):
	lesson_completions = frappe.get_all(
		"LMS Course Progress",
		fields=["creation"],
		filters={"member": member, "creation": [">=", start_date], "status": "Complete"},
	)

	quiz_submissions = frappe.get_all(
		"LMS Quiz Submission",
		fields=["creation"],
		filters={"member": member, "creation": [">=", start_date]},
	)

	assignment_submissions = frappe.get_all(
		"LMS Assignment Submission",
		fields=["creation"],
		filters={"member": member, "creation": [">=", start_date]},
	)

	return lesson_completions, quiz_submissions, assignment_submissions


def count_dates(data: list, date_count: dict):
	for entry in data:
		date = format_date(entry.creation, "YYYY-MM-dd")
		if date in date_count:
			date_count[date] += 1


def prepare_heatmap_data(start_date: str, number_of_days: int, date_count: dict):
	days_of_week = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
	heatmap_data = {day: [] for day in days_of_week}
	week_count = -(number_of_days // -7)
	labels = [None] * week_count
	last_seen_month = None
	sorted_dates = sorted(date_count.keys())

	for date in sorted_dates:
		activity_count = date_count[date]
		day_of_week = get_datetime(date).strftime("%a")
		current_month = get_datetime(date).strftime("%b")
		column_index = get_week_difference(start_date, date)

		if 0 <= column_index < week_count:
			heatmap_data[day_of_week].append(
				{
					"date": date,
					"count": activity_count,
					"label": f"{activity_count} activities on {format_date(date, 'dd MMM')}",
				}
			)

			if last_seen_month != current_month:
				labels[column_index] = current_month
				last_seen_month = current_month

	for index, label in enumerate(labels):
		if not label:
			labels[index] = ""

	formatted_heatmap_data = [{"name": day, "data": heatmap_data[day]} for day in days_of_week]

	total_activities = sum(date_count.values())
	return formatted_heatmap_data, labels, total_activities, week_count


def get_week_difference(start_date: str, current_date: str) -> int:
	diff_in_days = date_diff(current_date, start_date)
	return diff_in_days // 7


@frappe.whitelist()
def get_notifications(filters: dict = None):
	filters = frappe._dict(filters or {})
	filters.for_user = frappe.session.user
	notifications = frappe.get_all(
		"Notification Log",
		filters,
		[
			"subject",
			"from_user",
			"link",
			"read",
			"name",
			"creation",
			"document_type",
			"document_name",
			"type",
			"email_content",
		],
		order_by="creation desc",
	)

	for notification in notifications:
		notification = update_document_details(notification)
		notification = update_user_details(notification)

	return notifications


def update_user_details(notification: dict) -> dict:
	if (
		notification.document_details
		and len(notification.document_details.get("instructors", []))
		and not is_mention(notification)
	):
		from_user_details = notification.document_details["instructors"][0]
	else:
		from_user_details = frappe.db.get_value(
			"User", notification.from_user, ["full_name", "user_image"], as_dict=1
		)
	notification["from_user_details"] = from_user_details
	return notification


def is_mention(notification: dict) -> bool:
	if notification.type == "Mention":
		return True
	if "mentioned you" in notification.subject.lower():
		return True
	return False


def update_document_details(notification: dict) -> dict:
	if notification.document_type == "LMS Course":
		details = frappe.db.get_value(
			"LMS Course", notification.document_name, ["title", "video_link", "short_introduction"], as_dict=1
		)
		instructors = get_instructors("LMS Course", notification.document_name)
		details["instructors"] = instructors
		notification["document_details"] = details

	elif notification.document_type == "LMS Event":
		details = frappe.db.get_value(
			"LMS Event",
			notification.document_name,
			[
				"title",
				"description as short_introduction",
				"video_link",
				"start_date",
				"end_date",
				"start_time",
				"timezone",
			],
			as_dict=1,
		)
		instructors = get_instructors("LMS Event", notification.document_name)
		details["instructors"] = instructors
		notification["document_details"] = details
	return notification


@frappe.whitelist(allow_guest=True)
def get_lms_settings():
	allowed_fields = [
		"allow_guest_access",
		"prevent_skipping_videos",
		"contact_us_email",
		"contact_us_url",
		"livecode_url",
		"disable_pwa",
		"allow_job_posting",
		"demo_data_present",
	]

	settings = frappe._dict()
	for field in allowed_fields:
		settings[field] = frappe.get_cached_value("LMS Settings", None, field)

	return settings


@frappe.whitelist()
def cancel_evaluation(evaluation: dict):
	evaluation = frappe._dict(evaluation)
	if evaluation.member != frappe.session.user:
		frappe.throw(_("You do not have permission to cancel this evaluation."), frappe.PermissionError)

	if not frappe.db.exists(
		"LMS Certificate Request",
		{
			"name": evaluation.name,
			"member": frappe.session.user,
		},
	):
		frappe.throw(_("You do not have permission to cancel this evaluation."), frappe.PermissionError)

	frappe.db.set_value("LMS Certificate Request", evaluation.name, "status", "Cancelled")
	events = frappe.get_all(
		"Event Participants",
		{
			"email": evaluation.member,
		},
		["parent", "name"],
	)

	for event in events:
		info = frappe.db.get_value("Event", event.parent, ["starts_on", "subject"], as_dict=1)
		date = str(info.starts_on).split(" ")[0]

		if date == str(evaluation.date.format("YYYY-MM-DD")) and evaluation.member_name in info.subject:
			communication = frappe.db.get_value(
				"Communication",
				{"reference_doctype": "Event", "reference_name": event.parent},
				"name",
			)
			if communication:
				frappe.delete_doc("Communication", communication, ignore_permissions=True)

			frappe.delete_doc("Event Participants", event.name, ignore_permissions=True)
			frappe.delete_doc("Event", event.parent, ignore_permissions=True)


@frappe.whitelist()
def get_certification_details(course: str):
	certificate = frappe.db.get_value(
		"LMS Certificate",
		{"member": frappe.session.user, "course": course},
		["name", "template"],
		as_dict=1,
	)

	return {
		"certificate": certificate,
	}


@frappe.whitelist()
def save_role(user: str, role: str, value: int):
	frappe.only_for("Moderator")
	if role not in LMS_ROLES:
		frappe.throw(_("You do not have permission to modify this role."), frappe.PermissionError)

	if role == "Moderator":
		return save_evaluator_role(user, value)

	if cint(value):
		if not frappe.db.exists("Has Role", {"parent": user, "role": role}):
			doc = frappe.new_doc("Has Role")
			doc.parent = user
			doc.parenttype = "User"
			doc.parentfield = "roles"
			doc.role = role
			doc.save(ignore_permissions=True)
	else:
		frappe.db.delete("Has Role", {"parent": user, "role": role})
	frappe.clear_cache(user=user)
	return True


def save_evaluator_role(user: str, value: int):
	frappe.only_for("Moderator")
	if cint(value):
		if not frappe.db.exists("Has Role", {"parent": user, "role": "Moderator"}):
			doc = frappe.new_doc("Has Role")
			doc.parent = user
			doc.parenttype = "User"
			doc.parentfield = "roles"
			doc.role = "Moderator"
			doc.save(ignore_permissions=True)
		if not frappe.db.exists("Course Evaluator", {"evaluator": user}):
			doc = frappe.new_doc("Course Evaluator")
			doc.evaluator = user
			doc.save(ignore_permissions=True)
	else:
		frappe.db.delete("Has Role", {"parent": user, "role": "Moderator"})
		if frappe.db.exists("Course Evaluator", {"evaluator": user}):
			frappe.db.delete("Course Evaluator", {"evaluator": user})
	frappe.clear_cache(user=user)
	return True


@frappe.whitelist()
def capture_user_persona(responses: str):
	frappe.only_for("System Manager")
	data = frappe.parse_json(responses)
	data = json.dumps(data)
	response = frappe.integrations.utils.make_post_request(
		"https://school.frappe.io/api/method/capture-persona",
		data={"response": data},
	)
	if response.get("message").get("name"):
		frappe.db.set_single_value("LMS Settings", "persona_captured", True)
	return response


@frappe.whitelist()
def get_meta_info(type: str, route: str):
	if frappe.db.exists("Website Meta Tag", {"parent": f"{type}/{route}"}):
		meta_tags = frappe.get_all(
			"Website Meta Tag",
			{
				"parent": f"{type}/{route}",
			},
			["name", "key", "value"],
		)

		return meta_tags

	return []


@frappe.whitelist()
def update_meta_info(meta_type: str, route: str, meta_tags: list):
	frappe.only_for(["Moderator"])
	validate_meta_data_permissions(meta_type)
	validate_meta_tags(meta_tags)

	parent_name = f"{meta_type}/{route}"
	for tag in meta_tags:
		existing_tag = frappe.db.exists(
			"Website Meta Tag",
			{
				"parent": parent_name,
				"parenttype": "Website Route Meta",
				"parentfield": "meta_tags",
				"key": tag["key"],
			},
		)
		if existing_tag:
			if not tag.get("value"):
				frappe.db.delete("Website Meta Tag", existing_tag)
				continue
			frappe.db.set_value("Website Meta Tag", existing_tag, "value", tag["value"])
		elif tag.get("value"):
			tag_properties = {
				"parent": parent_name,
				"parenttype": "Website Route Meta",
				"parentfield": "meta_tags",
				"key": tag["key"],
				"value": tag["value"],
			}

			parent_exists = frappe.db.exists("Website Route Meta", parent_name)
			if not parent_exists:
				create_meta(parent_name, tag_properties)
			else:
				create_meta_tag(tag_properties)


def validate_meta_tags(meta_tags: list):
	if not isinstance(meta_tags, list):
		frappe.throw(_("Meta tags should be a list."))


def create_meta(parent_name: str, tag_properties: dict):
	route_meta = frappe.new_doc("Website Route Meta")
	route_meta.update(
		{
			"__newname": parent_name,
		}
	)
	route_meta.append("meta_tags", tag_properties)
	route_meta.insert()


def create_meta_tag(tag_properties: dict):
	new_tag = frappe.new_doc("Website Meta Tag")
	new_tag.update(tag_properties)
	new_tag.insert()


def validate_meta_data_permissions(meta_type: str):
	roles = frappe.get_roles()

	if meta_type == "courses":
		if "Moderator" not in roles:
			frappe.throw(_("You do not have permission to update meta tags."))

	elif meta_type == "events":
		if not ("Moderator" in roles):
			frappe.throw(_("You do not have permission to update meta tags."))


@frappe.whitelist()
def create_programming_exercise_submission(exercise: str, submission: str, code: str, test_cases: list):
	frappe.only_for(["Moderator"])
	if submission == "new":
		return make_new_exercise_submission(exercise, code, test_cases)
	else:
		update_exercise_submission(submission, code, test_cases)


def make_new_exercise_submission(exercise: str, code: str, test_cases: list):
	submission = frappe.new_doc("LMS Programming Exercise Submission")
	submission.exercise = exercise
	submission.member = frappe.session.user
	submission.code = code

	for test_case in test_cases:
		submission.append(
			"test_cases",
			{
				"input": test_case.get("input"),
				"output": test_case.get("output"),
				"expected_output": test_case.get("expected_output"),
				"status": test_case.get("status", test_case.get("status", "Failed")),
			},
		)

	submission.status = get_exercise_status(test_cases)
	submission.insert()
	return submission.name


def update_exercise_submission(submission: str, code: str, test_cases: list):
	member = frappe.db.get_value("LMS Programming Exercise Submission", submission, "member")
	if member != frappe.session.user:
		frappe.throw(_("You do not have permission to update this submission."), frappe.PermissionError)

	update_test_cases(test_cases, submission)
	status = get_exercise_status(test_cases)
	frappe.db.set_value("LMS Programming Exercise Submission", submission, {"status": status, "code": code})


def get_exercise_status(test_cases: list):
	if not test_cases:
		return "Failed"

	if all(row.get("status", "Failed") == "Passed" for row in test_cases):
		return "Passed"
	else:
		return "Failed"


def update_test_cases(test_cases: list, submission: str):
	frappe.db.delete("LMS Test Case Submission", {"parent": submission})
	for row in test_cases:
		test_case = frappe.new_doc("LMS Test Case Submission")
		test_case.update(
			{
				"parent": submission,
				"parenttype": "LMS Programming Exercise Submission",
				"parentfield": "test_cases",
				"input": row.get("input"),
				"output": row.get("output"),
				"expected_output": row.get("expected_output"),
				"status": row.get("status", "Failed"),
			}
		)
		test_case.insert()


@frappe.whitelist()
def track_video_watch_duration(lesson: str, videos: list):
	"""
	Track the watch duration of videos in a lesson.
	"""
	if not isinstance(videos, list):
		videos = json.loads(videos)

	for video in videos:
		filters = {
			"lesson": lesson,
			"source": video.get("source"),
			"member": frappe.session.user,
		}
		# `completed` latches at 1 — once the user reached the end of this video
		# source we never demote it back to 0 even if a later track call (which
		# can happen on every navigation away) reports completed: false.
		reported_completed = 1 if video.get("completed") else 0
		existing_record = frappe.db.get_value(
			"LMS Video Watch Duration",
			filters,
			["name", "watch_time", "completed"],
			as_dict=True,
		)
		if existing_record:
			updates = {}
			if flt(existing_record.watch_time) < flt(video.get("watch_time")):
				updates["watch_time"] = video.get("watch_time")
			if reported_completed and not existing_record.completed:
				updates["completed"] = 1
			if updates:
				frappe.db.set_value("LMS Video Watch Duration", filters, updates)
		else:
			track_new_watch_time(lesson, video, reported_completed)


def track_new_watch_time(lesson: str, video: dict, completed: int = 0):
	doc = frappe.new_doc("LMS Video Watch Duration")
	doc.lesson = lesson
	doc.source = video.get("source")
	doc.watch_time = video.get("watch_time")
	doc.completed = completed
	doc.member = frappe.session.user
	doc.save()


@frappe.whitelist()
def get_course_progress_distribution(course: str):
	if not can_modify_course(course):
		frappe.throw(
			_("You do not have permission to access this course's progress data."), frappe.PermissionError
		)

	all_progress = frappe.get_all(
		"LMS Enrollment",
		{
			"course": course,
		},
		pluck="progress",
	)

	average_progress = get_average_course_progress(all_progress)
	progress_distribution = get_progress_distribution(all_progress)

	return {
		"average_progress": average_progress,
		"progress_distribution": progress_distribution,
	}


def get_average_course_progress(progress_list: list):
	if not progress_list:
		return 0
	average_progress = sum(progress_list) / len(progress_list)
	return flt(average_progress, frappe.get_system_settings("float_precision") or 3)


def get_progress_distribution(progressList: list):
	distribution = [
		{
			"name": "Just Started (0-30%)",
			"value": len([p for p in progressList if 0 <= p < 30]),
		},
		{
			"name": "In Progress (30-60%)",
			"value": len([p for p in progressList if 30 <= p < 60]),
		},
		{
			"name": "Advanced (60-99%)",
			"value": len([p for p in progressList if 60 <= p < 100]),
		},
		{
			"name": "Completed (100%)",
			"value": len([p for p in progressList if p == 100]),
		},
	]

	return distribution


@frappe.whitelist(allow_guest=True)
def get_pwa_manifest():
	title = frappe.db.get_single_value("Website Settings", "app_name") or "PPT4ed Learning"
	banner_image = frappe.db.get_single_value("Website Settings", "banner_image")

	manifest = {
		"name": title,
		"short_name": title,
		"description": "PPT4ed Learning Management System for pediatric therapy education",
		"start_url": get_lms_route(),
		"icons": [
			{
				"src": banner_image or "/assets/lms/frontend/manifest/manifest-icon-192.maskable.png",
				"sizes": "192x192",
				"type": "image/png",
				"purpose": "maskable any",
			}
		],
	}

	return Response(json.dumps(manifest), status=200, content_type="application/manifest+json")


@frappe.whitelist()
def get_profile_details(username: str):
	details = frappe.db.get_value(
		"User",
		{"username": username},
		[
			"first_name",
			"last_name",
			"full_name",
			"name",
			"username",
			"user_image",
			"bio",
			"headline",
			"language",
			"cover_image",
			"open_to",
			"linkedin",
			"github",
			"twitter",
			"email",
			"mobile_no",
			"professional_license_number",
			"license_type",
			"license_state",
			"signature_text",
			"credentials",
			"notification_audience",
			"marketing_consent",
		],
		as_dict=True,
	)
	roles = frappe.get_roles(details.name)
	if not has_lms_role():
		frappe.throw(
			_("User does not have permission to access this user's profile details."), frappe.PermissionError
		)
	details.roles = roles
	return details


@frappe.whitelist()
def get_streak_info():
	all_dates = fetch_activity_dates(frappe.session.user)
	streak, longest_streak = calculate_streaks(all_dates)
	current_streak = calculate_current_streak(all_dates, streak)

	return {
		"current_streak": current_streak,
		"longest_streak": longest_streak,
	}


def fetch_activity_dates(user: str):
	doctypes = [
		"LMS Course Progress",
		"LMS Quiz Submission",
		"LMS Assignment Submission",
		"LMS Programming Exercise Submission",
	]

	all_dates = []
	for dt in doctypes:
		all_dates.extend(frappe.get_all(dt, {"member": user}, pluck="creation"))

	return sorted({d.date() if hasattr(d, "date") else d for d in all_dates})


def calculate_streaks(all_dates: list):
	streak = 0
	longest_streak = 0
	prev_day = None

	for d in all_dates:
		if d.weekday() in (5, 6):
			continue

		if prev_day:
			expected = prev_day + timedelta(days=1)
			while expected.weekday() in (5, 6):
				expected += timedelta(days=1)

			streak = streak + 1 if d == expected else 1
		else:
			streak = 1

		longest_streak = max(longest_streak, streak)
		prev_day = d

	return streak, longest_streak


def calculate_current_streak(all_dates: list, streak: int):
	if not all_dates:
		return 0

	last_date = all_dates[-1]
	today = getdate()

	ref_day = today
	while ref_day.weekday() in (5, 6):
		ref_day -= timedelta(days=1)

	if last_date == ref_day or last_date == ref_day - timedelta(days=1):
		return streak
	return 0


@frappe.whitelist()
def get_my_live_classes():
	my_live_classes = []

	batches = frappe.get_all(
		"LMS Event Registration",
		{
			"member": frappe.session.user,
		},
		order_by="creation desc",
		pluck="event",
	)

	live_class_details = frappe.get_all(
		"LMS Live Class",
		filters={
			"date": [">=", getdate()],
			"event_name": ["in", batches],
		},
		fields=[
			"name",
			"title",
			"description",
			"time",
			"date",
			"duration",
			"attendees",
			"start_url",
			"join_url",
			"owner",
		],
		limit=2,
		order_by="date",
	)

	if len(live_class_details):
		for live_class in live_class_details:
			live_class.course_title = frappe.db.get_value("LMS Course", live_class.course, "title")

			my_live_classes.append(live_class)

	return my_live_classes


@frappe.whitelist()
def get_created_courses():
	created_courses = []
	roles = frappe.get_roles()

	CourseInstructor = frappe.qb.DocType("Course Instructor")
	Course = frappe.qb.DocType("LMS Course")

	base_query = (
		frappe.qb.from_(CourseInstructor)
		.join(Course)
		.on(CourseInstructor.parent == Course.name)
		.select(Course.name)
		.orderby(Course.published_on, order=frappe.qb.desc)
		.limit(3)
	)

	query = base_query.where(CourseInstructor.instructor == frappe.session.user)
	results = query.run(as_dict=True)

	if not len(results) and ("Moderator" in roles):
		results = base_query.run(as_dict=True)

	courses = [row["name"] for row in results]
	for course in courses:
		course_details = get_course_details(course)
		created_courses.append(course_details)

	return created_courses


@frappe.whitelist()
def get_created_batches():
	created_batches = []

	CourseInstructor = frappe.qb.DocType("Course Instructor")
	Batch = frappe.qb.DocType("LMS Event")

	query = (
		frappe.qb.from_(CourseInstructor)
		.join(Batch)
		.on(CourseInstructor.parent == Batch.name)
		.select(Batch.name)
		.where(CourseInstructor.instructor == frappe.session.user)
		.where(Batch.start_date >= getdate())
		.orderby(Batch.start_date, order=frappe.qb.asc)
		.limit(4)
	)

	results = query.run(as_dict=True)
	batches = [row["name"] for row in results]

	for batch in batches:
		batch_details = get_event_details(batch)
		created_batches.append(batch_details)

	return created_batches


@frappe.whitelist()
def get_admin_live_classes():
	CourseInstructor = frappe.qb.DocType("Course Instructor")
	LMSLiveClass = frappe.qb.DocType("LMS Live Class")

	query = (
		frappe.qb.from_(CourseInstructor)
		.join(LMSLiveClass)
		.on(CourseInstructor.parent == LMSLiveClass.event_name)
		.select(
			LMSLiveClass.name,
			LMSLiveClass.title,
			LMSLiveClass.description,
			LMSLiveClass.time,
			LMSLiveClass.date,
			LMSLiveClass.duration,
			LMSLiveClass.attendees,
			LMSLiveClass.start_url,
			LMSLiveClass.join_url,
			LMSLiveClass.owner,
		)
		.where(CourseInstructor.instructor == frappe.session.user)
		.where(LMSLiveClass.date >= getdate())
		.orderby(LMSLiveClass.date, order=frappe.qb.asc)
		.limit(4)
	)
	results = query.run(as_dict=True)
	return results


@frappe.whitelist()
def get_admin_evals():
	evals = frappe.get_all(
		"LMS Certificate Request",
		{
			"evaluator": frappe.session.user,
			"date": [">=", getdate()],
			"status": "Upcoming",
		},
		[
			"name",
			"date",
			"start_time",
			"course",
			"evaluator",
			"google_meet_link",
			"member",
			"member_name",
		],
		limit=4,
		order_by="date asc",
	)

	for evaluation in evals:
		evaluation.course_title = frappe.db.get_value("LMS Course", evaluation.course, "title")

	return evals


@frappe.whitelist()
def get_my_courses():
	my_courses = []
	courses = get_my_latest_courses()

	if not len(courses):
		courses = get_featured_home_courses()

	if not len(courses):
		courses = get_popular_courses()

	for course in courses:
		my_courses.append(get_course_details(course))

	return my_courses


def get_my_latest_courses():
	enrolled = frappe.get_all(
		"LMS Enrollment",
		{"member": frappe.session.user},
		order_by="modified desc",
		pluck="course",
	)
	if not enrolled:
		return []
	non_resource = set(
		frappe.get_all(
			"LMS Course",
			filters={
				"name": ["in", enrolled],
				"course_type": ["!=", "Resource"],
			},
			pluck="name",
		)
	)
	return [c for c in enrolled if c in non_resource][:3]


def get_featured_home_courses():
	return frappe.get_all(
		"LMS Course",
		{"published": 1, "featured": 1, "course_type": ["!=", "Resource"]},
		order_by="published_on desc",
		limit=3,
		pluck="name",
	)


def get_popular_courses():
	return frappe.get_all(
		"LMS Course",
		{
			"published": 1,
			"course_type": ["!=", "Resource"],
		},
		order_by="enrollments desc",
		limit=3,
		pluck="name",
	)


@frappe.whitelist()
def get_my_resources():
	if frappe.session.user == "Guest":
		return []

	enrolled = frappe.get_all(
		"LMS Enrollment",
		{"member": frappe.session.user},
		order_by="modified desc",
		pluck="course",
	)
	if not enrolled:
		return []

	resource_set = set(
		frappe.get_all(
			"LMS Course",
			filters={
				"name": ["in", enrolled],
				"course_type": "Resource",
				"published": 1,
			},
			pluck="name",
		)
	)
	if not resource_set:
		return []

	ordered = [c for c in enrolled if c in resource_set][:3]
	return [get_course_details(name) for name in ordered]


@frappe.whitelist()
def get_my_batches():
	my_batches = []
	batches = get_my_latest_batches()

	if not len(batches):
		batches = get_upcoming_batches()

	for batch in batches:
		batch_details = get_event_details(batch)
		if batch_details:
			my_batches.append(batch_details)

	return my_batches


def get_my_latest_batches():
	return frappe.get_all(
		"LMS Event Registration",
		{
			"member": frappe.session.user,
		},
		order_by="creation desc",
		limit=4,
		pluck="event",
	)


def get_upcoming_batches():
	return frappe.get_all(
		"LMS Event",
		{
			"published": 1,
			"start_date": [">=", getdate()],
		},
		order_by="start_date asc",
		limit=4,
		pluck="name",
	)


@frappe.whitelist()
def delete_programming_exercise(exercise: str):
	frappe.only_for(["Moderator"])
	frappe.db.delete("LMS Programming Exercise Submission", {"exercise": exercise})
	frappe.db.delete("LMS Programming Exercise", exercise)


@frappe.whitelist()
def get_lesson_completion_stats(course: str):
	roles = frappe.get_roles()
	if "Moderator" not in roles:
		frappe.throw(_("You do not have permission to access lesson completion stats."))

	CourseProgress = frappe.qb.DocType("LMS Course Progress")
	LessonReference = frappe.qb.DocType("Lesson Reference")
	ChapterReference = frappe.qb.DocType("Chapter Reference")
	Lesson = frappe.qb.DocType("Course Lesson")

	rows = (
		frappe.qb.from_(LessonReference)
		.join(ChapterReference)
		.on(LessonReference.parent == ChapterReference.chapter)
		.join(Lesson)
		.on(LessonReference.lesson == Lesson.name)
		.left_join(CourseProgress)
		.on(
			(CourseProgress.lesson == LessonReference.lesson)
			& (CourseProgress.course == course)
			& (CourseProgress.status == "Complete")
		)
		.select(
			LessonReference.idx,
			ChapterReference.idx.as_("chapter_idx"),
			CourseProgress.lesson,
			Lesson.title,
			Lesson.name.as_("lesson_name"),
			fn.Count(CourseProgress.name).as_("completion_count"),
		)
		.where(ChapterReference.parent == course)
		.groupby(LessonReference.lesson)
		.orderby(ChapterReference.idx, LessonReference.idx)
		.run(as_dict=True)
	)

	return rows


@frappe.whitelist()
def get_course_assessment_progress(course: str, member: str):
	if not can_modify_course(course):
		frappe.throw(
			_("You do not have permission to access this course's assessment data."), frappe.PermissionError
		)

	quizzes = get_course_quiz_progress(course, member)
	assignments = get_course_assignment_progress(course, member)
	programming_exercises = get_course_programming_exercise_progress(course, member)

	return {
		"quizzes": quizzes,
		"assignments": assignments,
		"exercises": programming_exercises,
	}


def get_course_quiz_progress(course: str, member: str):
	quizzes = get_assessment_from_lesson(course, "quiz")
	attempts = []

	for quiz in quizzes:
		submissions = frappe.get_all(
			"LMS Quiz Submission",
			{
				"quiz": quiz,
				"member": member,
			},
			["name", "score", "percentage", "quiz", "quiz_title"],
			order_by="creation desc",
			limit=1,
		)
		if len(submissions):
			attempts.append(submissions[0])
		else:
			attempts.append(
				{
					"quiz": quiz,
					"quiz_title": frappe.db.get_value("LMS Quiz", quiz, "title"),
					"score": 0,
					"percentage": 0,
				}
			)

	return attempts


def get_course_assignment_progress(course: str, member: str):
	assignments = get_assessment_from_lesson(course, "assignment")
	submissions = []

	for assignment in assignments:
		assignment_subs = frappe.get_all(
			"LMS Assignment Submission",
			{
				"assignment": assignment,
				"member": member,
			},
			["name", "status", "assignment", "assignment_title"],
			order_by="creation desc",
			limit=1,
		)
		if len(assignment_subs):
			submissions.append(assignment_subs[0])
		else:
			submissions.append(
				{
					"assignment": assignment,
					"assignment_title": frappe.db.get_value("LMS Assignment", assignment, "title"),
					"status": "Not Submitted",
				}
			)

	return submissions


def get_course_programming_exercise_progress(course: str, member: str):
	exercises = get_assessment_from_lesson(course, "program")
	submissions = []

	for exercise in exercises:
		exercise_subs = frappe.get_all(
			"LMS Programming Exercise Submission",
			{
				"exercise": exercise,
				"member": member,
			},
			["name", "status", "exercise", "exercise_title"],
			order_by="creation desc",
			limit=1,
		)
		if len(exercise_subs):
			submissions.append(exercise_subs[0])
		else:
			submissions.append(
				{
					"exercise": exercise,
					"exercise_title": frappe.db.get_value("LMS Programming Exercise", exercise, "title"),
					"status": "Not Attempted",
				}
			)

	return submissions


def get_assessment_from_lesson(course: str, assessmentType: str):
	assessments = []
	lessons = frappe.get_all("Course Lesson", {"course": course}, ["name", "title", "content"])

	for lesson in lessons:
		if lesson.content:
			content = json.loads(lesson.content)
			for block in content.get("blocks", []):
				if block.get("type") == assessmentType:
					data_field = "exercise" if assessmentType == "program" else assessmentType
					quiz_name = block.get("data", {}).get(data_field)
					assessments.append(quiz_name)

	return assessments


@frappe.whitelist()
def get_badges(member: str):
	if not has_lms_role():
		frappe.throw(_("You do not have permission to access badges."), frappe.PermissionError)

	badges = frappe.get_all(
		"LMS Badge Assignment",
		{"member": member},
		["name", "member", "badge", "badge_image", "badge_description", "issued_on"],
	)

	return badges


@frappe.whitelist()
def clear_demo_data():
	frappe.only_for("Moderator")
	quiz_title = "Do you know Frappe Learning?"
	if frappe.db.exists("LMS Quiz", {"title": quiz_title}):
		frappe.db.delete("LMS Quiz", {"title": quiz_title})

	demo_course = frappe.get_all("LMS Course", {"title": "A guide to Frappe Learning"}, pluck="name")

	if len(demo_course):
		delete_course(demo_course[0])

	users = ["ash@ipp.com", "john.doe@example.com", "jane.smith@example.com", "jannat@example.com"]
	for user in users:
		if frappe.db.exists("User", user):
			frappe.delete_doc("User", user, ignore_permissions=True)

	frappe.db.set_single_value("LMS Settings", "demo_data_present", False)


@frappe.whitelist()
def search_users_by_role(txt: str = "", roles: str | list | None = None, page_length: int = 10):
	"""Returns users with `roles` in search_link format"""
	frappe.only_for(["Moderator"])
	if not roles:
		return []

	if isinstance(roles, str):
		roles = json.loads(roles)

	invalid_roles = set(roles) - set(LMS_ROLES)
	if invalid_roles:
		frappe.throw(_("Cannot search for roles: {0}").format(", ".join(invalid_roles)))

	users_with_roles = frappe.get_all(
		"Has Role",
		filters={"role": ["in", roles], "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)

	if not users_with_roles:
		return []

	results = frappe.get_all(
		"User",
		filters=[
			["name", "in", users_with_roles],
			["name", "not in", ["Administrator", "Guest"]],
			["enabled", "=", 1],
		],
		or_filters=[
			["full_name", "like", f"%{txt}%"],
			["name", "like", f"%{txt}%"],
		],
		fields=["name", "full_name"],
		limit_page_length=cint(page_length),
		order_by="full_name asc",
	)

	return [
		{"value": r.name, "description": r.full_name or r.name, "label": r.full_name or r.name}
		for r in results
	]


@frappe.whitelist()
def add_member_to_company(user_email, company_name):
	"""Add a user to a company's member list (admin action)."""
	frappe.only_for(LMS_MODERATOR_ROLES)

	company = frappe.get_doc("Company Account", company_name)

	existing = [m for m in company.members if m.user == user_email]
	if existing:
		frappe.throw(_("User is already a member of this company"))

	company.append("members", {
		"user": user_email,
		"status": "Active",
		"joined_on": frappe.utils.today(),
	})
	company.save(ignore_permissions=True)


@frappe.whitelist()
def get_companies():
	"""Get list of all companies for admin view."""
	frappe.only_for(LMS_MODERATOR_ROLES)

	companies = frappe.get_all(
		"Company Account",
		fields=["name", "company_name", "status", "billing_email", "max_seats"],
		order_by="company_name asc"
	)

	for c in companies:
		c["member_count"] = frappe.db.count(
			"Company Member",
			{"parent": c.name, "parenttype": "Company Account", "status": "Active"}
		)

	return companies


@frappe.whitelist()
def create_company_account(company_name, admin_email, max_seats=0):
	"""Create a new Company Account and invite the admin."""
	frappe.only_for(LMS_MODERATOR_ROLES)

	if frappe.db.exists("Company Account", company_name):
		frappe.throw(_("A company with this name already exists"))

	company = frappe.get_doc({
		"doctype": "Company Account",
		"company_name": company_name,
		"billing_email": admin_email,
		"status": "Active",
		"max_seats": max_seats,
	}).insert(ignore_permissions=True)

	invite = frappe.get_doc({
		"doctype": "Company Invite",
		"company": company.name,
		"email": admin_email,
		"role": "Admin",
		"status": "Pending",
	}).insert(ignore_permissions=True)

	inviter_name = (
		frappe.db.get_value("User", frappe.session.user, "full_name")
		or frappe.session.user
	)
	accept_url = frappe.utils.get_url(f"/lms/invite/{invite.token}")
	lms_send_template_mail(
		recipients=[admin_email],
		default_subject=f"You're invited to manage {company_name} on PPT4ed",
		jinja_template="company_admin_invite",
		args={
			"company_name": company_name,
			"inviter_name": inviter_name,
			"invitee_email": admin_email,
			"accept_url": accept_url,
			"expires_on": invite.expires_on,
			"role": "Admin",
		},
		template_name="Company Admin Invite",
		now=True,
		retry=3,
	)

	return {"company": company.name, "invite": invite.name}


@frappe.whitelist(allow_guest=True)
def get_membership_plans():
	"""Get active membership plans for the public pricing page.

	`PPT Employee` plans are internal-only — they're created automatically
	when a PPT4ed staffer logs in, never purchased — so we hide them from
	the public listing. The admin settings UI still sees them via
	`get_all_membership_plans`.
	"""
	plans = frappe.get_all(
		"CEU Membership Plan",
		filters={"active": 1, "plan_type": ["!=", "PPT Employee"]},
		fields=["name", "title", "plan_type", "ceu_hours", "price", "description", "stripe_price_id", "display_order", "is_recommended"],
		order_by="price asc"
	)
	return plans


@frappe.whitelist()
def get_all_membership_plans():
	"""Get all membership plans for admin settings view (includes inactive)."""
	frappe.only_for(LMS_MODERATOR_ROLES)

	return frappe.get_all(
		"CEU Membership Plan",
		fields=["name", "title", "plan_type", "ceu_hours", "price", "description", "stripe_price_id", "active", "display_order", "is_recommended"],
		order_by="price asc"
	)


@frappe.whitelist()
def create_membership_plan(title, plan_type, price, ceu_hours=0, description=None, stripe_price_id=None, display_order=0, is_recommended=0):
	"""Create a new membership plan."""
	frappe.only_for(["System Manager"])

	doc = frappe.get_doc({
		"doctype": "CEU Membership Plan",
		"title": title,
		"plan_type": plan_type,
		"price": float(price),
		"ceu_hours": float(ceu_hours) if ceu_hours else 0,
		"description": description or "",
		"stripe_price_id": stripe_price_id or "",
				"active": 1,
		"display_order": int(display_order) if display_order else 0,
		"is_recommended": int(is_recommended) if is_recommended else 0
	})
	doc.insert(ignore_permissions=True)
	return doc.as_dict()


@frappe.whitelist()
def update_membership_plan(plan_name, **kwargs):
	"""Update an existing membership plan."""
	frappe.only_for(["System Manager"])

	allowed_fields = {"title", "plan_type", "price", "ceu_hours", "description", "stripe_price_id", "active", "display_order", "is_recommended"}
	doc = frappe.get_doc("CEU Membership Plan", plan_name)

	for field, value in kwargs.items():
		if field in allowed_fields:
			doc.set(field, value)

	doc.save(ignore_permissions=True)
	return doc.as_dict()


@frappe.whitelist()
def delete_membership_plan(plan_name):
	"""Delete a membership plan. Fails if any membership references it."""
	frappe.only_for(["System Manager"])

	linked = frappe.db.count("CEU Membership", {"plan": plan_name})
	if linked:
		frappe.throw(
			_("Can't delete '{0}' because {1} membership(s) still reference it. Click 'Hide' instead to remove it from the pricing page while keeping existing memberships intact.").format(
				plan_name, linked
			)
		)

	frappe.delete_doc("CEU Membership Plan", plan_name, ignore_permissions=True)
	return {"status": "deleted"}


@frappe.whitelist(methods=["POST"])
def register_for_free_event(event: str):
	"""Register the logged-in user for a free, self-enrollable event.

	EventOverlay.vue's "Enroll Now" button used to call a method that no
	longer exists (lms.lms.utils.enroll_in_event, lost in the Batch→Event
	rename), so this path was dead. Rebuilt here with the license gate every
	CEU-bearing registration now carries."""
	from lms.lms.license import require_complete_license

	if frappe.session.user == "Guest":
		frappe.throw(_("Please log in to register."), frappe.AuthenticationError)

	row = frappe.db.get_value(
		"LMS Event",
		event,
		["published", "paid_event", "allow_self_enrollment", "seat_count", "start_date", "start_time"],
		as_dict=True,
	)
	if not row or not row.published:
		frappe.throw(_("Event not found."))
	if row.paid_event:
		frappe.throw(_("This event requires payment. Please use Register Now."))
	# Same window the event page uses for `accept_enrollments` (lms.lms.utils
	# get_event_details): a future start date, or today before the start time.
	from frappe.utils import getdate, nowtime
	window_open = row.start_date > getdate() or (
		row.start_date == getdate() and str(row.start_time) > nowtime()
	)
	if not (row.allow_self_enrollment and window_open):
		frappe.throw(_("This event is not open for registration."))

	require_complete_license(frappe.session.user)

	if frappe.db.exists("LMS Event Registration", {"event": event, "member": frappe.session.user}):
		return {"status": "registered", "already_registered": True}

	if row.seat_count and frappe.db.count("LMS Event Registration", {"event": event}) >= row.seat_count:
		frappe.throw(_("There are no seats available for this event."))

	registration = frappe.get_doc({
		"doctype": "LMS Event Registration",
		"event": event,
		"member": frappe.session.user,
		"member_name": frappe.db.get_value("User", frappe.session.user, "full_name"),
	}).insert(ignore_permissions=True)
	return {"status": "registered", "registration": registration.name}


@frappe.whitelist()
def claim_resource(resource_name: str):
	"""Explicitly enroll the current user in a free resource. Idempotent.

	Each call records a deliberate claim — surfaced as engagement signal in
	resource analytics. New signups arriving via `signup_and_enroll` are
	already auto-claimed during signup, so the in-app `Claim` button is the
	primary call site for already-logged-in visitors.
	"""
	course_type = frappe.db.get_value("LMS Course", resource_name, "course_type")
	if course_type != "Resource":
		frappe.throw(_("This is not a resource."))

	existing = frappe.db.exists(
		"LMS Enrollment", {"course": resource_name, "member": frappe.session.user}
	)
	if existing:
		return {"enrollment": existing, "already_enrolled": True}

	enrollment = frappe.get_doc({
		"doctype": "LMS Enrollment",
		"course": resource_name,
		"member": frappe.session.user,
	})
	enrollment.insert(ignore_permissions=True)

	return {"enrollment": enrollment.name, "already_enrolled": False}


def _validate_signup_inputs(email, password, full_name):
	"""Shared input validation for signup_and_enroll + start_ppt_signup."""
	from frappe.utils import validate_email_address

	email = (email or "").strip().lower()
	full_name = (full_name or "").strip()

	if not validate_email_address(email):
		frappe.throw(_("Please enter a valid email address."))
	if not full_name:
		frappe.throw(_("Please enter your name."))
	if not password or len(password) < 8:
		frappe.throw(_("Password must be at least 8 characters."))

	return email, full_name


def _validate_signup_target(target_type, target_slug, intent):
	"""Validate target_type/target_slug/intent for the signup flow. Returns
	(plan_name, plan_price_id) for membership intents; (None, None) otherwise.
	Throws if anything is invalid so we never persist user state for a doomed flow."""
	if target_type == "course":
		if not target_slug or not frappe.db.exists("LMS Course", target_slug):
			frappe.throw(_("Course not found."))
		if not frappe.db.get_value("LMS Course", target_slug, "published"):
			frappe.throw(_("Course is not available."))
	elif target_type == "event":
		if not target_slug or not frappe.db.exists("LMS Event", target_slug):
			frappe.throw(_("Event not found."))
		if not frappe.db.get_value("LMS Event", target_slug, "published"):
			frappe.throw(_("Event is not available."))
	elif target_type == "resource":
		# Resources share the LMS Course doctype; reject if it isn't the
		# Resource flavor so a stray slug can't masquerade as one.
		resource_meta = frappe.db.get_value(
			"LMS Course", target_slug, ["published", "course_type"], as_dict=True
		) if target_slug else None
		if not resource_meta:
			frappe.throw(_("Resource not found."))
		if resource_meta.course_type != "Resource":
			frappe.throw(_("Resource not found."))
		if not resource_meta.published:
			frappe.throw(_("Resource is not available."))
	elif target_type is not None:
		frappe.throw(_("Invalid target type."))

	plan_name = None
	plan_price_id = None
	if intent and intent.startswith("membership:"):
		plan_name = intent.split(":", 1)[1]
		plan = frappe.db.get_value(
			"CEU Membership Plan",
			plan_name,
			["name", "stripe_price_id", "active"],
			as_dict=True,
		)
		if not plan or not plan.active:
			frappe.throw(_("Membership plan is not available."))
		if not plan.stripe_price_id:
			frappe.throw(_("Membership plan is not configured for purchase."))
		plan_price_id = plan.stripe_price_id

	return plan_name, plan_price_id


def _create_signup_user(
	email, full_name, password, target_type, target_slug, license=None, marketing_consent=False
):
	"""Create the User row and persist signup attribution. Used by the immediate
	(non-PPT) signup path AND by verify_ppt_signup after email verification.

	`license` is the dict from lms.lms.license.normalize_license (or None when
	the target did not require one); it lands on the User custom fields the
	attendee export and certificate read.

	`marketing_consent` is the newsletter checkbox on the signup form. It is
	recorded with the time it was given and is what lets the Mailchimp sync
	add this person to an audience."""
	from lms.lms.profile import as_consent, marketing_consent_values

	parts = full_name.split(None, 1)
	first_name = parts[0]
	last_name = parts[1] if len(parts) > 1 else ""

	user = frappe.get_doc({
		"doctype": "User",
		"email": email,
		"first_name": first_name,
		"last_name": last_name,
		"enabled": 1,
		"send_welcome_email": 0,
		"user_type": "Website User",
		"new_password": password,
		**(license or {}),
		**(marketing_consent_values(1) if as_consent(marketing_consent) else {}),
	})
	user.flags.ignore_permissions = True
	user.flags.ignore_password_policy = True
	user.insert()
	user.add_roles("LMS Student")

	# Persist signup attribution so reports can answer "which entry point
	# drove this signup?". `target_slug` is the doc name (resource/course/event
	# slug); `signup_source_type` is the doctype label. Direct signups (no
	# target) keep the User default of 'Direct'.
	attribution_type = {"course": "Course", "event": "Event", "resource": "Resource"}.get(target_type or "")
	if attribution_type and target_slug:
		frappe.db.set_value(
			"User",
			email,
			{
				"signup_source": target_slug,
				"signup_source_type": attribution_type,
			},
			update_modified=False,
		)

	# The entry point above says which page they signed up on. This says how
	# they reached the site at all (UTM tags / referring site). Both callers
	# run in the new visitor's own request, so the cookie read here is theirs.
	from lms.lms.traffic_source import save_signup_traffic_source
	save_signup_traffic_source(email)

	return user


def _finalize_signup_enrollment(email, full_name, target_type, target_slug, intent, plan_name, plan_price_id):
	"""Post-login branch: turn an intent + target into a free enrollment or a
	landing page (returns {status:'logged_in', redirect_to}), or, for
	membership intents only, a Stripe checkout (returns
	{status:'checkout_required', checkout_url}). Paid courses and events do not
	go to Stripe from here: the buyer lands on the course/event page and starts
	checkout there, where coupons and the order bump are offered. Caller has
	already called login_as(email)."""
	# PPT staff bypass every paywall via credit_source. Membership was minted
	# by User.after_insert; _mint_ppt_employee_membership is idempotent so the
	# second call here just returns the existing name.
	is_ppt_employee = _is_ppt_employee_email(email)
	ppt_membership_name = _mint_ppt_employee_membership(email) if is_ppt_employee else None

	if intent and intent.startswith("membership:"):
		from lms.lms.ceu_stripe import create_subscription_checkout
		result = create_subscription_checkout(plan_name, plan_price_id, email)
		return {"status": "checkout_required", "checkout_url": result["url"]}

	if target_type == "course":
		is_paid = bool(frappe.db.get_value("LMS Course", target_slug, "paid_course"))
		if is_paid and is_ppt_employee:
			from lms.lms.ceu_enrollment import enroll_ppt_employee
			enroll_ppt_employee(target_slug, ppt_membership_name)
			return {"status": "logged_in", "redirect_to": f"/lms/courses/{target_slug}"}
		if is_paid:
			# Paid signups no longer jump straight into Stripe. The new account
			# lands on the course page, where the coupon box and order bump
			# live, and starts checkout from there.
			return {"status": "logged_in", "redirect_to": f"/lms/courses/{target_slug}?signup=complete"}
		if not frappe.db.exists("LMS Enrollment", {"course": target_slug, "member": email}):
			frappe.get_doc({
				"doctype": "LMS Enrollment",
				"course": target_slug,
				"member": email,
			}).insert(ignore_permissions=True)
		return {"status": "logged_in", "redirect_to": f"/lms/courses/{target_slug}"}

	if target_type == "event":
		is_paid = bool(frappe.db.get_value("LMS Event", target_slug, "paid_event"))
		if is_paid and is_ppt_employee:
			from lms.lms.ceu_enrollment import register_ppt_employee_for_event
			register_ppt_employee_for_event(target_slug, ppt_membership_name)
			return {"status": "logged_in", "redirect_to": f"/lms/events/{target_slug}"}
		if is_paid:
			# Same as paid courses: land on the event page, checkout from there.
			return {"status": "logged_in", "redirect_to": f"/lms/events/{target_slug}?signup=complete"}
		if not frappe.db.exists("LMS Event Registration", {"event": target_slug, "member": email}):
			frappe.get_doc({
				"doctype": "LMS Event Registration",
				"event": target_slug,
				"member": email,
				"member_name": full_name,
			}).insert(ignore_permissions=True)
		return {"status": "logged_in", "redirect_to": f"/lms/events/{target_slug}"}

	if target_type == "resource":
		# Auto-claim during signup so the visitor lands on the resource page
		# already enrolled — no extra click after signup, but the in-app
		# "Claim this Resource" button still exists for users who arrive
		# already-logged-in via a different entry point.
		if not frappe.db.exists("LMS Enrollment", {"course": target_slug, "member": email}):
			frappe.get_doc({
				"doctype": "LMS Enrollment",
				"course": target_slug,
				"member": email,
			}).insert(ignore_permissions=True)
		return {"status": "logged_in", "redirect_to": f"/lms/resources/{target_slug}"}

	return {"status": "logged_in", "redirect_to": "/lms"}


def _consume_ppt_signup_token(token: str) -> str:
	"""Validate a PPT signup verification token; on success, create the User,
	log them in, run the original enrollment intent, and return the URL to
	redirect them to. On any failure (missing/expired/used/race), return a
	fallback URL — never throw, since this is on a critical user-facing path.
	Callers (www page + tests) take the returned URL and 302 to it."""
	from frappe.utils import get_datetime, now_datetime

	failure_redirect = "/lms?signup_verification=failed"

	if not token:
		return failure_redirect

	row_name = frappe.db.get_value("PPT Enrollment Verification", {"token": token}, "name")
	if not row_name:
		return failure_redirect

	verification = frappe.get_doc("PPT Enrollment Verification", row_name)

	if verification.used:
		# Token already consumed — send them to /login as their next best step.
		return "/login"

	if get_datetime(verification.expires_on) < now_datetime():
		return failure_redirect

	# Mark used FIRST and commit so a refresh / double-click can't double-create.
	verification.db_set("used", 1, commit=True)

	email = verification.email
	full_name = verification.full_name or email
	password = verification.get_password("password")
	target_type = verification.target_type or None
	target_slug = verification.target_slug or None
	intent = verification.intent or None
	# License was validated at signup time; carry it onto the User as-is.
	license = None
	if verification.get("professional_license_number"):
		license = {
			"license_type": verification.license_type,
			"license_state": verification.license_state,
			"professional_license_number": verification.professional_license_number,
		}

	# Race: someone signed up with the same email through another path between
	# `start_ppt_signup` and clicking the link. Just send them to /login.
	if frappe.db.exists("User", email):
		return "/login"

	# Re-validate target — the course/event might have been unpublished while
	# the email sat in their inbox. On failure, create the user anyway (so
	# they get their PPT Employee membership and access) but skip enrollment.
	try:
		plan_name, plan_price_id = _validate_signup_target(target_type, target_slug, intent)
	except frappe.ValidationError:
		_create_signup_user(email, full_name, password, None, None, license=license)
		frappe.db.commit()
		frappe.local.login_manager.login_as(email)
		return "/lms?signup_target_expired=1"

	_create_signup_user(email, full_name, password, target_type, target_slug, license=license)
	frappe.db.commit()
	frappe.local.login_manager.login_as(email)

	result = _finalize_signup_enrollment(
		email=email,
		full_name=full_name,
		target_type=target_type,
		target_slug=target_slug,
		intent=intent,
		plan_name=plan_name,
		plan_price_id=plan_price_id,
	)
	# Frappe's www page rendering doesn't auto-commit after get_context, so the
	# enrollment / ledger inserts done by _finalize_signup_enrollment get rolled
	# back at end-of-request unless we explicitly persist them here.
	frappe.db.commit()
	return result.get("checkout_url") or result.get("redirect_to") or "/lms"


def _start_ppt_signup_verification(email, password, full_name, target_type, target_slug, intent, license=None):
	"""Hold a pending PPT-domain signup until the user proves email ownership.

	The User row is NOT created here — only after the user clicks the verification
	link in the email (handled by lms/www/verify_ppt_signup.py). This blocks ex-
	employees from minting a PPT Employee membership against an old inbox they
	no longer control. Site-wide 2FA already blocks the *return-visit* login;
	this gate closes the session-#1 hole that login_as opens for fresh signups."""
	# Invalidate any previous pending tokens for this email so a stale link
	# from an earlier attempt can't be replayed.
	for old in frappe.get_all(
		"PPT Enrollment Verification",
		filters={"email": email, "used": 0},
		pluck="name",
	):
		frappe.delete_doc("PPT Enrollment Verification", old, force=True, ignore_permissions=True)

	verification = frappe.get_doc({
		"doctype": "PPT Enrollment Verification",
		"email": email,
		"full_name": full_name,
		"password": password,
		"target_type": target_type or "",
		"target_slug": target_slug or "",
		"intent": intent or "",
		# Held here (already validated) so the User gets it once the link is clicked.
		**(license or {}),
	})
	verification.flags.ignore_permissions = True
	verification.insert()

	from frappe.utils import get_url
	verify_url = get_url(f"/verify_ppt_signup?token={verification.token}")

	first_name = (full_name.split(None, 1) or [full_name])[0]
	lms_send_template_mail(
		recipients=[email],
		default_subject="Verify your PPT4Ed email to finish signing up",
		jinja_template="ppt_signup_verification",
		args={
			"first_name": first_name,
			"verify_url": verify_url,
			"expires_minutes": 15,
		},
		template_name="PPT Signup Verification",
		now=True,
		retry=3,
	)

	return {"status": "verification_sent", "email": email}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def signup_and_enroll(
	email: str,
	password: str,
	full_name: str,
	target_type: str | None = None,
	target_slug: str | None = None,
	intent: str | None = None,
	license_type: str | None = None,
	license_state: str | None = None,
	professional_license_number: str | None = None,
	marketing_consent: bool | int | str | None = None,
):
	"""Public signup. Creates a free LMS Student, logs them in, then either
	enrolls them in `target_slug` or returns a Stripe checkout URL.

	`target_type`: 'course' | 'event' | 'resource' | None
	`intent`: 'free' | 'paid' | f'membership:{plan_name}' | None

	The three license fields are mandatory when the target is CEU-bearing
	(see lms.lms.license.license_required_for_target): every event, any paid
	or CEU-hour course, and membership purchases. Resource claims and bare
	signups ignore them.

	For non-PPT emails: uses `login_as` so the freshly-created session skips
	a 2FA reprompt. For @ppt4ed.com / @ppt4kids.com emails: routes through an
	email-verification gate (no User row until the link in the email is clicked)
	so an ex-employee with a dead inbox can't mint themselves a PPT Employee
	membership.
	"""
	from lms.lms.license import (
		license_required_for_intent,
		license_required_for_target,
		normalize_license,
	)

	email, full_name = _validate_signup_inputs(email, password, full_name)

	if frappe.db.exists("User", email):
		# Frontend pivots to the Log In tab with email prefilled.
		return {"status": "exists"}

	plan_name, plan_price_id = _validate_signup_target(target_type, target_slug, intent)

	license = None
	if license_required_for_target(target_type, target_slug) or license_required_for_intent(intent):
		license = normalize_license(license_type, license_state, professional_license_number)
	elif (professional_license_number or "").strip():
		# Not required for this target, but the visitor offered it: keep it,
		# as long as it is a complete triple.
		license = normalize_license(license_type, license_state, professional_license_number)

	if _is_ppt_employee_email(email):
		return _start_ppt_signup_verification(
			email=email,
			password=password,
			full_name=full_name,
			target_type=target_type,
			target_slug=target_slug,
			intent=intent,
			license=license,
		)

	_create_signup_user(
		email,
		full_name,
		password,
		target_type,
		target_slug,
		license=license,
		marketing_consent=marketing_consent,
	)
	frappe.db.commit()
	frappe.local.login_manager.login_as(email)

	return _finalize_signup_enrollment(
		email=email,
		full_name=full_name,
		target_type=target_type,
		target_slug=target_slug,
		intent=intent,
		plan_name=plan_name,
		plan_price_id=plan_price_id,
	)


# ---------------------------------------------------------------------------
# LMS Category — tree admin
# ---------------------------------------------------------------------------

def _require_category_admin():
	if not any(role in frappe.get_roles() for role in LMS_MODERATOR_ROLES):
		frappe.throw(_("You are not permitted to manage categories."), frappe.PermissionError)


def _category_resource_count(names):
	"""Map of category name -> count of LMS Course records (any type) under it.

	Reads from the LMS Course Category child table (the new multi-category
	source of truth). A single course assigned to N categories contributes 1
	to each — we COUNT(DISTINCT parent) to avoid double-counting if a row
	repeats. The legacy `LMS Course.category` Link column is no longer
	consulted; the migration patch copied its values into the child table.
	"""
	if not names:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT category, COUNT(DISTINCT parent) AS n
		FROM `tabLMS Course Category`
		WHERE category IN %(names)s AND parenttype = 'LMS Course'
		GROUP BY category
		""",
		{"names": tuple(names)},
		as_dict=True,
	)
	return {r.category: r.n for r in rows}


@frappe.whitelist(allow_guest=True)
def get_category_tree():
	"""Full nested tree of LMS Category nodes. Each node carries direct + subtree
	resource counts so the admin UI can warn before delete and the folder-browse UI
	can show '(N items)' on folder cards.
	"""
	rows = frappe.get_all(
		"LMS Category",
		fields=["name", "category", "parent_lms_category", "is_group", "lft", "rgt"],
		order_by="lft asc",
	)
	direct_counts = _category_resource_count([r.name for r in rows])

	# Pre-compute subtree counts using lft/rgt: a node's subtree = nodes where
	# their lft is between this node's lft and rgt.
	subtree_counts = {}
	for r in rows:
		descendants = [
			d.name for d in rows
			if d.lft >= r.lft and d.rgt <= r.rgt
		]
		subtree_counts[r.name] = sum(direct_counts.get(d, 0) for d in descendants)

	nodes_by_name = {}
	for r in rows:
		nodes_by_name[r.name] = {
			"name": r.name,
			"label": r.category,
			"parent": r.parent_lms_category,
			"is_group": bool(r.is_group),
			"direct_resource_count": direct_counts.get(r.name, 0),
			"subtree_resource_count": subtree_counts.get(r.name, 0),
			"children": [],
		}

	roots = []
	for r in rows:
		node = nodes_by_name[r.name]
		if r.parent_lms_category and r.parent_lms_category in nodes_by_name:
			nodes_by_name[r.parent_lms_category]["children"].append(node)
		else:
			roots.append(node)

	return roots


@frappe.whitelist(allow_guest=True)
def get_category_children(parent: str | None = None):
	"""Direct children of `parent` (or top-level if not given), with resource counts.
	Used by the folder-browse UI on /lms/resources.
	"""
	filters = {"parent_lms_category": parent} if parent else {"parent_lms_category": ["in", ["", None]]}
	rows = frappe.get_all(
		"LMS Category",
		filters=filters,
		fields=["name", "category", "is_group", "lft", "rgt"],
		order_by="category asc",
	)
	if not rows:
		return []

	# Subtree resource counts via lft/rgt range
	results = []
	for r in rows:
		count = frappe.db.sql(
			"""
			SELECT COUNT(*) FROM `tabLMS Course`
			WHERE category IN (
				SELECT name FROM `tabLMS Category`
				WHERE lft >= %(lft)s AND rgt <= %(rgt)s
			)
			""",
			{"lft": r.lft, "rgt": r.rgt},
		)[0][0]
		results.append({
			"name": r.name,
			"label": r.category,
			"is_group": bool(r.is_group),
			"subtree_resource_count": count or 0,
		})
	return results


@frappe.whitelist(allow_guest=True)
def get_category_options(search: str | None = None):
	"""Flat list of all categories with full path labels, for picker dropdowns.

	Returns [{value: name, label: 'Parent › Child', is_group: bool}], sorted by path.
	Optional case-insensitive substring filter on the path string.
	"""
	rows = frappe.get_all(
		"LMS Category",
		fields=["name", "category", "parent_lms_category", "is_group", "lft"],
		order_by="lft asc",
	)
	label_by_name = {r.name: r.category for r in rows}
	parent_by_name = {r.name: r.parent_lms_category for r in rows}

	def path(name):
		parts = []
		current = name
		for _ in range(20):
			if not current:
				break
			parts.insert(0, label_by_name.get(current, current))
			current = parent_by_name.get(current)
		return " › ".join(parts)

	out = [
		{
			"value": r.name,
			"label": path(r.name),
			"is_group": bool(r.is_group),
		}
		for r in rows
	]
	if search:
		s = search.lower()
		out = [o for o in out if s in o["label"].lower()]
	return out


@frappe.whitelist(allow_guest=True)
def get_category_breadcrumbs(name: str):
	"""Ancestor chain root → ... → self. Each item: {name, label}."""
	if not name or not frappe.db.exists("LMS Category", name):
		return []
	crumbs = []
	current = name
	# Cap at 20 to prevent runaway in case of corrupted tree.
	for _ in range(20):
		doc = frappe.db.get_value(
			"LMS Category",
			current,
			["name", "category", "parent_lms_category"],
			as_dict=True,
		)
		if not doc:
			break
		crumbs.insert(0, {"name": doc.name, "label": doc.category})
		if not doc.parent_lms_category:
			break
		current = doc.parent_lms_category
	return crumbs


@frappe.whitelist()
def create_category(label: str, parent: str | None = None, is_group: int = 0):
	_require_category_admin()
	label = (label or "").strip()
	if not label:
		frappe.throw(_("Category name is required."))
	if frappe.db.exists("LMS Category", label):
		frappe.throw(_("A category named {0} already exists.").format(label))
	if parent and not frappe.db.exists("LMS Category", parent):
		frappe.throw(_("Parent category {0} does not exist.").format(parent))

	# ignore_permissions: _require_category_admin() above is the auth gate. The
	# LMS Category doctype only lists Moderator + System Manager in its
	# permissions; Global Admin gets in via the role check, not doctype perms.
	doc = frappe.get_doc({
		"doctype": "LMS Category",
		"category": label,
		"parent_lms_category": parent or None,
		"is_group": 1 if cint(is_group) else 0,
	}).insert(ignore_permissions=True)

	# If we just attached a child to a parent that wasn't a group yet, flip the
	# parent's is_group flag so the UI knows it's now expandable.
	if parent:
		parent_doc = frappe.get_doc("LMS Category", parent)
		if not parent_doc.is_group:
			parent_doc.is_group = 1
			parent_doc.save(ignore_permissions=True)

	return {"name": doc.name, "label": doc.category, "parent": doc.parent_lms_category}


@frappe.whitelist()
def rename_category(name: str, new_label: str):
	_require_category_admin()
	new_label = (new_label or "").strip()
	if not new_label:
		frappe.throw(_("New name is required."))
	if not frappe.db.exists("LMS Category", name):
		frappe.throw(_("Category {0} does not exist.").format(name))
	if new_label == name:
		return {"name": name}
	if frappe.db.exists("LMS Category", new_label):
		frappe.throw(_("A category named {0} already exists.").format(new_label))

	# frappe.rename_doc cascades the rename to all Link fields pointing at this
	# doc (including LMS Course.category and LMS Category.parent_lms_category).
	frappe.rename_doc("LMS Category", name, new_label, merge=False, ignore_permissions=True)
	return {"name": new_label}


@frappe.whitelist()
def move_category(name: str, new_parent: str | None = None):
	_require_category_admin()
	if not frappe.db.exists("LMS Category", name):
		frappe.throw(_("Category {0} does not exist.").format(name))
	if new_parent and not frappe.db.exists("LMS Category", new_parent):
		frappe.throw(_("Parent category {0} does not exist.").format(new_parent))
	if new_parent == name:
		frappe.throw(_("A category cannot be its own parent."))

	# Prevent cycles: refuse if new_parent is a descendant of name.
	if new_parent:
		node = frappe.db.get_value("LMS Category", name, ["lft", "rgt"], as_dict=True)
		parent_lft = frappe.db.get_value("LMS Category", new_parent, "lft")
		if node and parent_lft and node.lft < parent_lft < node.rgt:
			frappe.throw(_("Cannot move a category into one of its own descendants."))

	doc = frappe.get_doc("LMS Category", name)
	doc.parent_lms_category = new_parent or None
	doc.save(ignore_permissions=True)

	# Keep is_group flags in sync.
	if new_parent:
		parent_doc = frappe.get_doc("LMS Category", new_parent)
		if not parent_doc.is_group:
			parent_doc.is_group = 1
			parent_doc.save(ignore_permissions=True)
	return {"name": name, "parent": new_parent or None}


@frappe.whitelist()
def delete_category(name: str, force: int = 0):
	_require_category_admin()
	if not frappe.db.exists("LMS Category", name):
		return {"deleted": False}

	node = frappe.db.get_value("LMS Category", name, ["lft", "rgt"], as_dict=True)
	descendant_names = frappe.get_all(
		"LMS Category",
		filters={"lft": [">=", node.lft], "rgt": ["<=", node.rgt]},
		pluck="name",
	)
	# Count distinct LMS Course parents that point at any descendant via the
	# new LMS Course Category child table.
	resource_count = 0
	if descendant_names:
		row = frappe.db.sql(
			"""
			SELECT COUNT(DISTINCT parent) AS n
			FROM `tabLMS Course Category`
			WHERE category IN %(names)s AND parenttype = 'LMS Course'
			""",
			{"names": tuple(descendant_names)},
			as_dict=True,
		)
		resource_count = (row[0].n if row else 0) or 0
	child_count = len(descendant_names) - 1  # exclude self

	if not cint(force) and (child_count > 0 or resource_count > 0):
		return {
			"deleted": False,
			"requires_force": True,
			"child_count": child_count,
			"resource_count": resource_count,
		}

	# Force-delete: drop the child-table assignments so resources stay intact
	# but no longer belong to any of the deleted categories. Also clear the
	# legacy `category` column in case it still holds a deleted value.
	if descendant_names and resource_count:
		frappe.db.sql(
			"""DELETE FROM `tabLMS Course Category` WHERE category IN %(names)s AND parenttype = 'LMS Course'""",
			{"names": tuple(descendant_names)},
		)
		frappe.db.sql(
			"""UPDATE `tabLMS Course` SET category = NULL WHERE category IN %(names)s""",
			{"names": tuple(descendant_names)},
		)
	for child_name in sorted(
		descendant_names,
		key=lambda n: frappe.db.get_value("LMS Category", n, "lft") or 0,
		reverse=True,
	):
		frappe.delete_doc("LMS Category", child_name, ignore_permissions=True, force=True)
	return {"deleted": True, "orphaned_resources": resource_count}
