app_name = "ledger_relay"
app_title = "Ledger Relay"
app_publisher = "Print Relay"
app_description = "Send ERPNext books to TallyPrime, without typing anything twice"
app_email = "305712058+divyagrawal73-collab@users.noreply.github.com"
app_license = "gpl-3.0"
app_logo_url = "/assets/ledger_relay/images/ledger-relay-logo.svg"
required_apps = ["erpnext"]

add_to_apps_screen = [
	{
		"name": "ledger_relay",
		"logo": "/assets/ledger_relay/images/ledger-relay-logo.svg",
		"title": "Ledger Relay",
		"route": "/app/ledger-relay",
		"has_permission": "ledger_relay.install.has_app_permission",
	}
]

after_install = "ledger_relay.install.after_install"
before_uninstall = "ledger_relay.install.before_uninstall"

auth_hooks = ["ledger_relay.api.agent.guard"]

# These lists follow the books. They must not stop anybody from deleting a document.
ignore_links_on_delete = ["Tally Voucher", "Tally Ledger", "Tally Check"]

scheduler_events = {
	"cron": {"*/5 * * * *": ["ledger_relay.sync.scan_all"]},
	"daily": ["ledger_relay.check.start_daily"],
}
