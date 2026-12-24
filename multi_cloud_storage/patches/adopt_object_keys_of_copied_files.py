# Copyright (c) 2026, GARP ERP and contributors
# For license information, please see license.txt

import frappe

from multi_cloud_storage.controller import OBJECT_KEY_FIELD, _adopt_object_key

BATCH_SIZE = 500


def execute():
	"""
	Give File rows copied before controller.adopt_object_key existed the key
	of the object they name.

	Until then a copied row (an amended document's attachment, a file
	attached again) had no key, so deleting the original deleted the object
	the copy still shows. Each row gets the key under the same rule as a new
	copy: only if its owner may read a row that holds the key, and only one
	with the same is_private value.

	Nothing is deleted or uploaded. A row that cannot be resolved is logged
	and left as it was, so one bad row does not stop the migration.
	"""
	if not frappe.db.has_column("File", OBJECT_KEY_FIELD):
		return

	adopted = 0
	failed = 0
	last_name = ""
	while True:
		# Keyset paging on name: a row that gets its key leaves the filter,
		# which would make an offset skip rows.
		names = frappe.get_all(
			"File",
			filters=[
				["name", ">", last_name],
				["is_folder", "=", 0],
				[OBJECT_KEY_FIELD, "is", "not set"],
				["file_url", "is", "set"],
				["file_url", "not like", "/files/%"],
				["file_url", "not like", "/private/files/%"],
			],
			pluck="name",
			order_by="name asc",
			limit=BATCH_SIZE,
		)
		if not names:
			break
		last_name = names[-1]

		for name in names:
			try:
				doc = frappe.get_doc("File", name)
				if _adopt_object_key(doc, doc.owner):
					adopted += 1
			except Exception:
				failed += 1
				frappe.log_error(
					title=f"MultiCloud Storage: key of copied file {name}",
					message=frappe.get_traceback(),
				)

	if adopted or failed:
		print(
			f"multi_cloud_storage: {adopted} copied file(s) got their object key, {failed} failed (see Error Log)"
		)
