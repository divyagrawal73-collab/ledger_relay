import frappe

# Agents sign in as this user, which has no role and so can do nothing except ask
# for the work of its own connection. example.com is reserved: nobody can receive its mail.
AGENT_USER = "ledger-relay-agent@example.com"


def after_install():
	create_agent_user()


def before_uninstall():
	for name in frappe.get_all("Tally Connection", pluck="name"):
		frappe.db.set_value("Tally Connection", name, "user", None)
	frappe.delete_doc("User", AGENT_USER, ignore_missing=True, ignore_permissions=True, force=True)


def create_agent_user() -> str:
	if not frappe.db.exists("User", AGENT_USER):
		user = frappe.new_doc("User")
		user.update(
			{
				"email": AGENT_USER,
				"first_name": "Ledger Relay Agent",
				"user_type": "Website User",
				"send_welcome_email": 0,
				"enabled": 1,
			}
		)
		user.flags.no_welcome_mail = True
		user.insert(ignore_permissions=True)
	return AGENT_USER


def has_app_permission() -> bool:
	return bool({"System Manager", "Accounts Manager"} & set(frappe.get_roles()))
