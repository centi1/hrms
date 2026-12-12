"""Employee login help over WhatsApp (2026-12-12).

An employee sends their employee ID (e.g. "2946", "AP005" or "LOGIN 2946") to the company WhatsApp number.
If the number it comes from matches the mobile (Employee.cell_number) on that employee's record, on any
group site, the employee gets a one-time "set your password" link: Frappe's own reset link, valid for the
site's reset-link expiry. Nobody's password is ever read or sent.

- A sender whose number is not on any employee record gets no answer (customers typing a number see nothing).
- A known employee number with a wrong ID, a number shared by two employees, an admin account
  (System Manager / HR Manager) or more than DAILY_LIMIT requests a day gets one generic "contact HR" reply.
- Every link issued leaves a comment on the Employee record; the link text is blanked in the stored
  WhatsApp message once sent, so it cannot be read later from the chat history.

Flow: WA Message on_submit (the site that owns the WhatsApp number) -> background job -> POST to
issue_link on every site over the internal backend, authenticated by `wa_login_secret` in
common_site_config.json -> reply on WhatsApp.
"""

import hmac
import re

import frappe
import requests
from frappe.utils import cint, get_sites, getdate

ID_RE = re.compile(r"^(?:login)?([a-z]{0,5}\d{1,7})$", re.I)
BLOCKED_ROLES = {"System Manager", "HR Manager", "Administrator"}
DAILY_LIMIT = 3
BACKEND = "http://backend:8000"
FAIL_TEXT = "Sorry, we could not verify you for a login link. Please contact HR."


def _mobile10(value) -> str:
	digits = re.sub(r"\D", "", value or "")
	return digits[-10:] if len(digits) >= 10 else ""


def parse_employee_id(text) -> str | None:
	m = ID_RE.match(re.sub(r"\s+", "", text or ""))
	return m.group(1).upper() if m else None


def on_wa_message(doc, method=None):
	"""WA Message on_submit: queue a login-link request when an incoming text looks like an employee ID."""
	if doc.direction != "Incoming" or not frappe.conf.get("wa_login_secret"):
		return
	employee_id = parse_employee_id(doc.message)
	if not employee_id:
		return
	wa_id = frappe.db.get_value("WA Profile", doc.to, "wa_id") or frappe.db.get_value(
		"WA Profile", doc.to, "phone_number"
	)
	mobile = _mobile10(wa_id)
	if not mobile:
		return
	frappe.enqueue(
		"hrms.api.wa_login.process_request",
		queue="short",
		enqueue_after_commit=True,
		employee_id=employee_id,
		mobile=mobile,
		profile=doc.to,
		account=doc.whatsapp_account,
	)


def process_request(employee_id, mobile, profile, account):
	frappe.set_user("Administrator")
	secret = frappe.conf.get("wa_login_secret")
	answers = []
	for site in get_sites():
		try:
			r = requests.post(
				f"{BACKEND}/api/method/hrms.api.wa_login.issue_link",
				headers={"Host": site, "X-WA-Login-Secret": secret},
				data={"employee_id": employee_id, "mobile": mobile},
				timeout=30,
			)
			if r.status_code == 200:
				answers.append(r.json().get("message") or {})
		except requests.RequestException:
			frappe.log_error(title=f"WhatsApp login link: {site} not reachable")

	issued = [a for a in answers if a.get("result") == "ok"]
	known = any(a.get("known_mobile") for a in answers)
	if issued:
		for a in issued:
			text = (
				f"Hi {a['name']}, your login ID is {a['username']}.\n\n"
				f"Set a new password here (one use only, valid {a['minutes']} minutes):\n{a['link']}\n\n"
				"If you did not ask for this, ignore this message and inform HR."
			)
			out = _reply(profile, account, text)
			if out:
				frappe.db.set_value(
					"WA Message",
					out.name,
					"message",
					f"[Login link for {a['username']} sent - hidden]",
					update_modified=False,
				)
	elif known:
		_reply(profile, account, FAIL_TEXT)
	frappe.db.commit()


def _reply(profile, account, text):
	try:
		out = frappe.get_doc(
			{
				"doctype": "WA Message",
				"direction": "Outgoing",
				"to": profile,
				"whatsapp_account": account,
				"message": text,
			}
		)
		out.flags.ignore_permissions = True
		out.insert()
		out.submit()
		return out
	except Exception:
		frappe.log_error(title="WhatsApp login link: reply not sent")


@frappe.whitelist(allow_guest=True, methods=["POST"])
def issue_link(employee_id: str, mobile: str):
	"""Called by process_request on every site. Answers only to the shared secret."""
	secret = frappe.conf.get("wa_login_secret") or ""
	given = frappe.get_request_header("X-WA-Login-Secret") or ""
	if not secret or not hmac.compare_digest(secret, given):
		raise frappe.PermissionError

	mobile = _mobile10(mobile)
	if not mobile or not frappe.db.table_exists("Employee"):
		return {"result": "nomatch", "known_mobile": False}

	holders = frappe.db.sql_list(
		"""select name from `tabEmployee` where status = 'Active'
		and right(regexp_replace(ifnull(cell_number, ''), '[^0-9]', ''), 10) = %s""",
		mobile,
	)
	known = bool(holders)
	emp = frappe.db.get_value(
		"Employee",
		{"name": employee_id, "status": "Active"},
		["name", "employee_name", "user_id", "cell_number"],
		as_dict=True,
	)
	if not emp or _mobile10(emp.cell_number) != mobile:
		return {"result": "nomatch", "known_mobile": known}

	def refuse(why):
		_note(emp.name, f"WhatsApp login link refused: {why}.")
		return {"result": "refused", "known_mobile": True}

	if len(holders) > 1:
		return refuse("this mobile number is on more than one employee record")
	if not emp.user_id or not frappe.db.get_value("User", emp.user_id, "enabled"):
		return refuse("no active login")
	if BLOCKED_ROLES & set(frappe.get_roles(emp.user_id)):
		return refuse("admin accounts are reset by the administrator")

	key = f"wa_login_link:{emp.name}:{getdate()}"
	count = cint(frappe.cache.get_value(key)) + 1
	frappe.cache.set_value(key, count, expires_in_sec=86400)
	if count > DAILY_LIMIT:
		return refuse(f"more than {DAILY_LIMIT} requests today")

	user = frappe.get_doc("User", emp.user_id)
	link = user._reset_password()
	minutes = (cint(frappe.get_system_settings("reset_password_link_expiry_duration")) // 60) or 20
	_note(emp.name, "Login link sent over WhatsApp to the mobile number on this record.")
	return {
		"result": "ok",
		"known_mobile": True,
		"name": emp.employee_name,
		"username": user.username or emp.name,
		"link": link,
		"minutes": minutes,
	}


def _note(employee, text):
	frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Info",
			"reference_doctype": "Employee",
			"reference_name": employee,
			"content": text,
		}
	).insert(ignore_permissions=True)
