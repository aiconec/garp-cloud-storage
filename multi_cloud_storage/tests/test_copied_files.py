# Copyright (c) 2026, GARP ERP and contributors
# For license information, please see license.txt

"""
A File row copied from another (an amended document's attachment, a file
attached again from the library) names the same stored object. The object
must stay until the last row that names it is deleted, and every copy must
keep serving it.
"""

from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

import frappe
from frappe.tests import IntegrationTestCase

from multi_cloud_storage import controller
from multi_cloud_storage.controller import OBJECT_KEY_FIELD

PUBLIC_BASE = "https://bucket.test/public"
MEMBER = "mcs-member@example.com"
READER = "mcs-reader@example.com"
OUTSIDER = "mcs-outsider@example.com"


class FakeBackend:
	"""Stands in for S3Backend: keeps objects in memory and records deletes."""

	def __init__(self):
		self.objects = {}
		self.deleted = []

	def key_generator(self, file_name, parent_doctype, parent_name):
		return f"tests/{parent_doctype}/{frappe.generate_hash(length=12)}_{file_name}"

	def upload(self, file_path, key, content_type, is_private, file_name=None):
		with open(file_path, "rb") as f:
			self.objects[key] = f.read()

	def delete(self, key, bucket_type="private"):
		self.deleted.append(key)
		self.objects.pop(key, None)

	def get_url(self, key, file_name=None, bucket_type="private"):
		return f"https://bucket.test/signed/{key}"

	def get_public_url(self, key):
		return f"{PUBLIC_BASE}/{key}"


class TestCopiedFiles(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# Plain users, with no role that reaches File.mcs_object_key (permlevel 1).
		for email in (MEMBER, READER, OUTSIDER):
			if not frappe.db.exists("User", email):
				frappe.get_doc(
					{
						"doctype": "User",
						"email": email,
						"first_name": email.split("@")[0],
						"send_welcome_email": 0,
					}
				).insert(ignore_permissions=True)

	def setUp(self):
		# The member owns the documents and the files; Administrator would
		# pass the permlevel check that strips the key from a copy.
		frappe.set_user(MEMBER)
		self.backend = FakeBackend()
		config = frappe._dict(
			enabled=1,
			storage_provider="Amazon S3",
			# A public base URL makes public files go to the bucket too.
			s3_public_base_url=PUBLIC_BASE,
		)
		for target, value in (
			("get_config", lambda: config),
			("get_backend", lambda config=None: self.backend),
		):
			patcher = patch.object(controller, target, value)
			patcher.start()
			self.addCleanup(patcher.stop)
		self.addCleanup(frappe.set_user, "Administrator")

	# -- helpers -----------------------------------------------------------

	def _todo(self, allocated_to=None):
		return frappe.get_doc(
			{"doctype": "ToDo", "description": "attachment holder", "allocated_to": allocated_to}
		).insert()

	def _upload(self, is_private=1, todo=None):
		todo = todo or self._todo()
		original = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"note-{frappe.generate_hash(length=6)}.txt",
				"attached_to_doctype": "ToDo",
				"attached_to_name": todo.name,
				"is_private": is_private,
				"content": frappe.generate_hash(length=32),
			}
		).insert()
		original.reload()
		key = original.get(OBJECT_KEY_FIELD)
		self.assertTrue(key, "the upload records its object key")
		self.assertIn(key, self.backend.objects)
		return original, key

	def _copy(self, original):
		"""A copy as Document.copy_attachments_from_amended_from makes it: from the URL only."""
		todo = self._todo()
		copy = frappe.get_doc(
			{
				"doctype": "File",
				"file_url": original.file_url,
				"file_name": original.file_name,
				"attached_to_doctype": "ToDo",
				"attached_to_name": todo.name,
				"is_private": original.is_private,
			}
		)
		copy.save()
		copy.reload()
		return copy

	def _delete(self, file_doc):
		frappe.delete_doc("File", file_doc.name, ignore_permissions=True)

	def _key_of_row(self, name):
		return frappe.db.get_value("File", name, OBJECT_KEY_FIELD)

	def _download(self, file_url):
		"""Call generate_file as the browser would for this file_url."""
		query = parse_qs(urlsplit(file_url).query)
		frappe.local.response = frappe._dict()
		controller.generate_file(key=query["key"][0], file_name=query.get("file_name", [""])[0])
		return frappe.local.response.get("location")

	# -- a copy names the same object -----------------------------------------

	def test_copy_of_private_file_records_the_same_object_key(self):
		original, key = self._upload()

		copy = self._copy(original)

		self.assertEqual(copy.get(OBJECT_KEY_FIELD), key)

	def test_attachment_copy_by_a_user_records_the_same_object_key(self):
		original, key = self._upload()
		todo = self._todo()

		copy = frappe.get_doc("File", original.name).create_attachment_copy("ToDo", todo.name)

		self.assertEqual(self._key_of_row(copy.name), key)

	def test_deleting_the_original_keeps_the_object_a_copy_still_shows(self):
		original, key = self._upload()
		copy = self._copy(original)

		self._delete(original)

		self.assertEqual(self.backend.deleted, [])
		self.assertIn(key, self.backend.objects)
		self.assertEqual(self._download(copy.file_url), f"https://bucket.test/signed/{key}")

	def test_deleting_the_last_row_deletes_the_object(self):
		original, key = self._upload()
		copy = self._copy(original)

		self._delete(original)
		self._delete(copy)

		self.assertEqual(self.backend.deleted, [key])
		self.assertNotIn(key, self.backend.objects)

	def test_deleting_a_copy_keeps_the_original(self):
		original, key = self._upload()
		copy = self._copy(original)

		self._delete(copy)

		self.assertEqual(self.backend.deleted, [])
		self.assertEqual(self._download(original.file_url), f"https://bucket.test/signed/{key}")

	def test_copy_of_public_file_records_the_same_object_key(self):
		original, key = self._upload(is_private=0)
		self.assertEqual(original.file_url, f"{PUBLIC_BASE}/{key}")
		copy = self._copy(original)

		self._delete(original)

		self.assertEqual(copy.get(OBJECT_KEY_FIELD), key)
		self.assertEqual(self.backend.deleted, [])

	def test_copy_of_public_file_with_a_quoted_url_records_the_same_object_key(self):
		# Google Cloud Storage quotes the object name in blob.public_url, and
		# File.before_insert unquotes the copy's file_url.
		self.backend.key_generator = lambda file_name, parent_doctype, parent_name: (
			f"tests/{parent_doctype} files/{frappe.generate_hash(length=12)}_{file_name}"
		)
		self.backend.get_public_url = lambda key: f"{PUBLIC_BASE}/{quote(key, safe='/~')}"
		original, key = self._upload(is_private=0)
		self.assertIn("%20", original.file_url)

		copy = self._copy(original)

		self.assertEqual(copy.get(OBJECT_KEY_FIELD), key)

	# -- what a row may not take over -------------------------------------------

	def test_user_who_cannot_read_the_file_gets_no_key(self):
		original, _key = self._upload()

		frappe.set_user(OUTSIDER)
		crafted = frappe.get_doc(
			{"doctype": "File", "file_url": original.file_url, "is_private": 1, "file_name": "x.txt"}
		).insert(ignore_permissions=True)
		frappe.set_user(MEMBER)

		self.assertFalse(self._key_of_row(crafted.name))
		self._delete(original)
		self.assertEqual(len(self.backend.deleted), 1, "the crafted row does not keep the object alive")

	def test_public_row_does_not_take_the_key_of_a_private_file(self):
		original, _key = self._upload()

		public = frappe.get_doc(
			{"doctype": "File", "file_url": original.file_url, "is_private": 0, "file_name": "x.txt"}
		).insert()

		self.assertFalse(self._key_of_row(public.name))

	def test_url_naming_an_unknown_object_gets_no_key(self):
		row = frappe.get_doc(
			{
				"doctype": "File",
				"file_url": "/api/method/multi_cloud_storage.controller.generate_file"
				"?key=private%3Atests/ToDo/unknown.txt&file_name=unknown.txt",
				"is_private": 1,
				"file_name": "unknown.txt",
			}
		).insert()

		self.assertFalse(self._key_of_row(row.name))

	def test_copy_holder_cannot_make_the_stored_file_public(self):
		original, _key = self._upload()
		copy = self._copy(original)

		copy.is_private = 0
		with self.assertRaises(frappe.PermissionError):
			copy.save()

		self.assertEqual(frappe.db.get_value("File", copy.name, "is_private"), 1)

	def test_a_local_file_can_still_change_privacy(self):
		todo = self._todo()
		with patch.object(controller, "get_backend", lambda config=None: None):
			local = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": f"local-{frappe.generate_hash(length=6)}.txt",
					"attached_to_doctype": "ToDo",
					"attached_to_name": todo.name,
					"is_private": 1,
					"content": frappe.generate_hash(length=32),
				}
			).insert()
		self.assertFalse(self._key_of_row(local.name), "cloud storage was off: the file stays local")

		local.is_private = 0
		local.save()

		self.assertEqual(frappe.db.get_value("File", local.name, "is_private"), 0)

	def test_many_copies_by_one_reader_do_not_lock_out_the_owner(self):
		original, key = self._upload(todo=self._todo(allocated_to=READER))

		frappe.set_user(READER)
		for _ in range(controller.MAX_ROWS_PER_KEY + 1):
			frappe.get_doc(
				{"doctype": "File", "file_url": original.file_url, "is_private": 1, "file_name": "x.txt"}
			).insert()
		frappe.set_user(MEMBER)

		self.assertEqual(self._download(original.file_url), f"https://bucket.test/signed/{key}")

	def test_guest_gets_no_key(self):
		original, _key = self._upload(is_private=0)

		frappe.set_user("Guest")
		row = frappe.get_doc(
			{"doctype": "File", "file_url": original.file_url, "is_private": 0, "file_name": "x.txt"}
		).insert(ignore_permissions=True)
		frappe.set_user(MEMBER)

		self.assertFalse(self._key_of_row(row.name))

	# -- rows copied before the fix -----------------------------------------------

	def test_patch_gives_an_existing_copy_its_key(self):
		from multi_cloud_storage.patches import adopt_object_keys_of_copied_files

		original, key = self._upload()
		copy = self._copy(original)
		frappe.db.set_value("File", copy.name, OBJECT_KEY_FIELD, None, update_modified=False)

		adopt_object_keys_of_copied_files.execute()

		self.assertEqual(self._key_of_row(copy.name), key)

	def test_patch_skips_a_row_whose_owner_cannot_read_the_file(self):
		from multi_cloud_storage.patches import adopt_object_keys_of_copied_files

		original, _key = self._upload()
		crafted = frappe.get_doc(
			{"doctype": "File", "file_url": original.file_url, "is_private": 1, "file_name": "x.txt"}
		).insert()
		frappe.db.set_value(
			"File", crafted.name, {"owner": OUTSIDER, OBJECT_KEY_FIELD: None}, update_modified=False
		)

		adopt_object_keys_of_copied_files.execute()

		self.assertFalse(self._key_of_row(crafted.name))
