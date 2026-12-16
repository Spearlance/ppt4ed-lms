"""The price on the course page is the price checkout charges.

Regression (2026-12-16): a course priced at $45 in the course form could not be
bought because the form writes `course_price` and checkout read `amount_usd`.
"""

import frappe
from frappe.tests import IntegrationTestCase

from lms.lms import ceu_upsell
from lms.lms.ceu_coupon import course_usd_price, item_usd_price


class TestCourseCheckoutPrice(IntegrationTestCase):
	def tearDown(self):
		frappe.db.rollback()

	def _course(self, **fields):
		course = frappe.get_doc(
			{
				"doctype": "LMS Course",
				"title": f"Checkout Price {frappe.generate_hash(length=8)}",
				"short_introduction": "Checkout price test.",
				"description": "Checkout price test.",
				"instructors": [{"instructor": "Administrator"}],
				"paid_course": 1,
				"currency": "USD",
				**fields,
			}
		)
		return course.insert(ignore_permissions=True)

	def test_form_price_is_purchasable(self):
		course = self._course(course_price=45, published=1)
		self.assertEqual(course.amount_usd, 45)
		self.assertEqual(item_usd_price("LMS Course", course.name), 45)

	def test_price_change_reaches_checkout(self):
		course = self._course(course_price=45, published=1)
		course.reload()
		course.course_price = 60
		course.save(ignore_permissions=True)
		self.assertEqual(item_usd_price("LMS Course", course.name), 60)

	def test_row_written_without_validation_still_sells_at_page_price(self):
		course = self._course(course_price=45, published=1)
		frappe.db.set_value("LMS Course", course.name, "amount_usd", 0)
		self.assertEqual(item_usd_price("LMS Course", course.name), 45)
		offer = ceu_upsell.describe_offer(course.name, 50)
		self.assertEqual((offer["list_price_usd"], offer["offer_price_cents"]), (45, 2250))

	def test_cannot_publish_paid_course_without_price(self):
		course = self._course(course_price=0, published=0)
		course.published = 1
		with self.assertRaises(frappe.ValidationError):
			course.save(ignore_permissions=True)

	def test_non_usd_course_needs_usd_amount(self):
		self.assertEqual(
			course_usd_price(frappe._dict(currency="INR", course_price=4000, amount_usd=0)), 0
		)
		self.assertEqual(
			course_usd_price(frappe._dict(currency="INR", course_price=4000, amount_usd=48)), 48
		)

	def test_free_course_publishes_without_price(self):
		course = self._course(paid_course=0, course_price=0, published=1)
		self.assertEqual(course.published, 1)
