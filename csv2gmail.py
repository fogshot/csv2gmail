"""Create reviewable Gmail payment-reminder drafts from hledger receivables.

The module deliberately keeps accounting facts in hledger and communication
history in an append-only JSON Lines file.  No code path sends an email.
"""

from __future__ import annotations

import argparse
import base64
import csv
import importlib
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from pathlib import Path
from string import Formatter
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


RECEIVABLE_PREFIX = "assets:forderungen:mitgliedsbeitraege:"
RAW_HTML_PATTERN = re.compile(r"<\s*/?\s*[a-zA-Z!][^>]*>")
ALLOWED_TEMPLATE_FIELDS = {
	"member_id",
	"account",
	"outstanding_amount",
	"claims_total",
	"payments_total",
	"reporting_date",
	"due_date",
	"reminder_level",
	"account_holder",
	"iban",
	"bic",
	"payment_reference",
	"signature",
}


class ReminderError(Exception):
	"""A user-facing configuration, accounting, or integration error."""


@dataclass(frozen=True)
class Contact:
	member_id: str
	full_name: str
	display_name: str
	email: str
	properties: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Receivable:
	member_id: str
	account: str
	balance: Decimal
	due_date: Optional[date] = None
	claims_total: Decimal = Decimal("0")
	payments_total: Decimal = Decimal("0")


@dataclass(frozen=True)
class ReminderEvent:
	member_id: str
	event: str
	occurred_at: datetime
	level: int
	balance: Decimal
	reporting_date: date
	metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EscalationLevel:
	level: int
	minimum_overdue_days: int
	cooldown_days: int
	template: str
	subject: str
	automatic: bool = True


@dataclass(frozen=True)
class Candidate:
	receivable: Receivable
	contact: Contact
	level: Optional[EscalationLevel]
	reason: str


def parse_decimal(value: Any) -> Decimal:
	"""Parse amounts emitted by hledger, including German-formatted EUR values."""
	text = str(value).strip().replace("€", "").replace("EUR", "").strip()
	text = text.replace("\u2212", "-").replace("\u00a0", " ").replace(" ", "")
	if not text:
		raise ReminderError("An amount is empty.")
	if "," in text and "." in text:
		if text.rfind(",") > text.rfind("."):
			text = text.replace(".", "").replace(",", ".")
		else:
			text = text.replace(",", "")
	elif "," in text:
		text = text.replace(".", "").replace(",", ".")
	try:
		return Decimal(text)
	except InvalidOperation as exc:
		raise ReminderError("Invalid amount: {!r}.".format(value)) from exc


def parse_iso_date(value: str, label: str = "date") -> date:
	try:
		return date.fromisoformat(value)
	except (TypeError, ValueError) as exc:
		raise ReminderError("{} must use YYYY-MM-DD: {!r}.".format(label, value)) from exc


def euro(amount: Decimal) -> str:
	"""Format a decimal using the German currency convention."""
	amount = amount.quantize(Decimal("0.01"))
	sign = "-" if amount < 0 else ""
	integer, fraction = "{:.2f}".format(abs(amount)).split(".")
	grouped = ".".join(reversed([integer[max(0, index - 3):index] for index in range(len(integer), 0, -3)]))
	return "{}{} ,{} €".format(sign, grouped, fraction).replace(" ,", ",")


def load_json(path: Path, label: str) -> Mapping[str, Any]:
	try:
		value = json.loads(path.read_text(encoding="utf-8"))
	except FileNotFoundError as exc:
		raise ReminderError("{} does not exist: {}".format(label, path)) from exc
	except json.JSONDecodeError as exc:
		raise ReminderError("{} is not valid JSON: {}".format(label, exc)) from exc
	if not isinstance(value, dict):
		raise ReminderError("{} must contain a JSON object.".format(label))
	return value


def load_contacts(path: Path) -> Mapping[str, Contact]:
	raw = load_json(path, "Contacts file")
	entries = raw.get("contacts", raw)
	if not isinstance(entries, dict):
		raise ReminderError("Contacts must be an object keyed by member ID.")
	contacts: Dict[str, Contact] = {}
	for member_id, value in entries.items():
		if not isinstance(member_id, str) or not isinstance(value, dict):
			raise ReminderError("Each contact must have a string member ID and object value.")
		required = ("full_name", "display_name", "email")
		missing = [name for name in required if not isinstance(value.get(name), str) or not value[name].strip()]
		if missing:
			raise ReminderError("Contact {} is missing {}.".format(member_id, ", ".join(missing)))
		if "@" not in value["email"]:
			raise ReminderError("Contact {} has an invalid email address.".format(member_id))
		properties = {key: str(item) for key, item in value.items() if isinstance(key, str)}
		contacts[member_id] = Contact(member_id, value["full_name"], value["display_name"], value["email"], properties)
	return contacts


def load_levels(settings: Mapping[str, Any]) -> List[EscalationLevel]:
	policy = settings.get("policy", {})
	if not isinstance(policy, dict) or not isinstance(policy.get("levels"), list):
		raise ReminderError("Settings require policy.levels as a list.")
	levels: List[EscalationLevel] = []
	for item in policy["levels"]:
		if not isinstance(item, dict):
			raise ReminderError("Each policy level must be an object.")
		try:
			level = EscalationLevel(
				level=int(item["level"]),
				minimum_overdue_days=int(item.get("minimum_overdue_days", 0)),
				cooldown_days=int(item.get("cooldown_days", 0)),
				template=str(item["template"]),
				subject=str(item["subject"]),
				automatic=bool(item.get("automatic", True)),
			)
		except (KeyError, TypeError, ValueError) as exc:
			raise ReminderError("Invalid policy level: {}".format(item)) from exc
		if level.level < 1 or level.minimum_overdue_days < 0 or level.cooldown_days < 0:
			raise ReminderError("Policy levels and day values must be non-negative (level at least 1).")
		levels.append(level)
	levels.sort(key=lambda item: item.level)
	if not levels or [item.level for item in levels] != list(range(1, len(levels) + 1)):
		raise ReminderError("Policy levels must be consecutive and start at 1.")
	return levels


def load_events(path: Path) -> List[ReminderEvent]:
	if not path.exists():
		return []
	events: List[ReminderEvent] = []
	for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
		if not line.strip():
			continue
		try:
			raw = json.loads(line)
			event = ReminderEvent(
				member_id=str(raw["member_id"]),
				event=str(raw["event"]),
				occurred_at=datetime.fromisoformat(str(raw["occurred_at"])),
				level=int(raw["level"]),
				balance=parse_decimal(raw["balance"]),
				reporting_date=parse_iso_date(str(raw["reporting_date"]), "event reporting_date"),
				metadata=dict(raw.get("metadata", {})),
			)
		except (KeyError, TypeError, ValueError, ReminderError) as exc:
			raise ReminderError("Invalid reminder state at line {}: {}".format(line_number, exc)) from exc
		if event.event not in {"draft_created", "sent", "suppressed"} or event.level < 1:
			raise ReminderError("Invalid reminder event at line {}.".format(line_number))
		events.append(event)
	for member_id in {event.member_id for event in events}:
		member_events = [event for event in events if event.member_id == member_id]
		if member_events != sorted(member_events, key=lambda event: event.occurred_at):
			raise ReminderError("Reminder events for {} are not chronological.".format(member_id))
	return events


def append_event(path: Path, event: ReminderEvent) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	raw = {
		"member_id": event.member_id,
		"event": event.event,
		"occurred_at": event.occurred_at.isoformat(),
		"level": event.level,
		"balance": str(event.balance),
		"reporting_date": event.reporting_date.isoformat(),
		"metadata": dict(event.metadata),
	}
	with path.open("a", encoding="utf-8", newline="\n") as handle:
		handle.write(json.dumps(raw, ensure_ascii=False, sort_keys=True) + "\n")


def run_hledger(executable: str, journal: Path, arguments: Sequence[str]) -> str:
	command = [executable, "-f", str(journal), *arguments]
	try:
		completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", check=False)
	except FileNotFoundError as exc:
		raise ReminderError("hledger executable was not found: {}".format(executable)) from exc
	if completed.returncode:
		detail = completed.stderr.strip() or completed.stdout.strip() or "no diagnostic output"
		raise ReminderError("hledger failed: {}".format(detail))
	return completed.stdout


def find_hledger(executable: str) -> str:
	resolved = shutil.which(executable)
	if not resolved:
		raise ReminderError("hledger executable was not found: {}".format(executable))
	return resolved


def csv_rows(text: str) -> List[Mapping[str, str]]:
	rows = list(csv.reader(text.splitlines()))
	if not rows:
		return []
	headers = [value.strip().lower() for value in rows[0]]
	return [dict(zip(headers, row)) for row in rows[1:] if any(cell.strip() for cell in row)]


def row_value(row: Mapping[str, str], *names: str) -> Optional[str]:
	for name in names:
		if name in row and row[name].strip():
			return row[name].strip()
	return None


def parse_balance_csv(text: str, prefix: str = RECEIVABLE_PREFIX) -> List[Receivable]:
	receivables: List[Receivable] = []
	for row in csv_rows(text):
		account = row_value(row, "account", "account name")
		amount = row_value(row, "balance", "amount", "total")
		if account is None or amount is None:
			raise ReminderError("hledger balance CSV must contain account and balance columns.")
		if not account.startswith(prefix):
			continue
		member_id = account[len(prefix):]
		if not member_id or ":" in member_id:
			raise ReminderError("Invalid member receivable account: {}".format(account))
		balance = parse_decimal(amount)
		if balance > 0:
			receivables.append(Receivable(member_id, account, balance))
	return sorted(receivables, key=lambda item: item.member_id)


def parse_register_csv(text: str, prefix: str = RECEIVABLE_PREFIX) -> Mapping[str, List[Tuple[date, Decimal]]]:
	postings: Dict[str, List[Tuple[date, Decimal]]] = {}
	for row in csv_rows(text):
		account = row_value(row, "account", "account name")
		amount = row_value(row, "amount", "change")
		posting_date = row_value(row, "date", "primary date")
		if account is None or amount is None or posting_date is None or not account.startswith(prefix):
			continue
		member_id = account[len(prefix):]
		postings.setdefault(member_id, []).append((parse_iso_date(posting_date, "hledger posting date"), parse_decimal(amount)))
	return postings


def query_receivables(executable: str, journal: Path, reporting_date: date) -> List[Receivable]:
	end_date = reporting_date + timedelta(days=1)
	balance_csv = run_hledger(
		executable,
		journal,
		["balance", RECEIVABLE_PREFIX, "--flat", "--no-total", "--end", end_date.isoformat(), "-O", "csv"],
	)
	balances = parse_balance_csv(balance_csv)
	register_csv = run_hledger(
		executable,
		journal,
		["register", RECEIVABLE_PREFIX, "--end", end_date.isoformat(), "-O", "csv"],
	)
	postings = parse_register_csv(register_csv)
	enriched: List[Receivable] = []
	for receivable in balances:
		entries = postings.get(receivable.member_id, [])
		claims = sum((amount for _, amount in entries if amount > 0), Decimal("0"))
		payments = -sum((amount for _, amount in entries if amount < 0), Decimal("0"))
		due_dates = [entry_date for entry_date, amount in entries if amount > 0]
		enriched.append(Receivable(receivable.member_id, receivable.account, receivable.balance, min(due_dates) if due_dates else None, claims, payments))
	return enriched


def has_payment_after(entries: Iterable[Tuple[date, Decimal]], after: date, until: date) -> bool:
	return any(amount < 0 and after < entry_date <= until for entry_date, amount in entries)


def latest_sent(events: Iterable[ReminderEvent], member_id: str) -> Optional[ReminderEvent]:
	sent = [event for event in events if event.member_id == member_id and event.event == "sent"]
	return max(sent, key=lambda event: event.occurred_at) if sent else None


def select_candidate(
	receivable: Receivable,
	contact: Contact,
	levels: Sequence[EscalationLevel],
	events: Sequence[ReminderEvent],
	postings: Iterable[Tuple[date, Decimal]],
	reporting_date: date,
	force: bool = False,
	no_payment_since: Optional[date] = None,
) -> Candidate:
	prior = latest_sent(events, receivable.member_id)
	level_number = 1 if prior is None else prior.level + 1
	if level_number > len(levels):
		return Candidate(receivable, contact, None, "maximum reminder level reached; manual review required")
	level = levels[level_number - 1]
	if not level.automatic and not force:
		return Candidate(receivable, contact, level, "this reminder level requires manual review")
	if receivable.due_date is None and not force:
		return Candidate(receivable, contact, level, "no claim date was available for this receivable")
	if receivable.due_date is not None and reporting_date < receivable.due_date + timedelta(days=level.minimum_overdue_days) and not force:
		return Candidate(receivable, contact, level, "minimum overdue age has not been reached")
	if prior is not None:
		sent_date = prior.occurred_at.date()
		if reporting_date < sent_date + timedelta(days=level.cooldown_days) and not force:
			return Candidate(receivable, contact, level, "reminder cooldown has not elapsed")
		if has_payment_after(postings, sent_date, reporting_date) and not force:
			return Candidate(receivable, contact, level, "payment posted after the last sent reminder")
	if no_payment_since is not None and has_payment_after(postings, no_payment_since, reporting_date) and not force:
		return Candidate(receivable, contact, level, "payment posted after the requested cutoff")
	return Candidate(receivable, contact, level, "eligible")


def template_fields(template: str) -> set[str]:
	fields = set()
	for _, field_name, _, _ in Formatter().parse(template):
		if field_name:
			fields.add(field_name.split(".", 1)[0].split("[", 1)[0])
	return fields


def render_template(template: str, context: Mapping[str, str]) -> str:
	if RAW_HTML_PATTERN.search(template):
		raise ReminderError("Raw HTML is not allowed in Markdown templates.")
	fields = template_fields(template)
	unknown = fields - set(context)
	if unknown:
		raise ReminderError("Template uses unknown variables: {}".format(", ".join(sorted(unknown))))
	try:
		return template.format_map(dict(context))
	except (KeyError, ValueError) as exc:
		raise ReminderError("Template could not be rendered: {}".format(exc)) from exc


def markdown_bodies(markdown_source: str) -> Tuple[str, str]:
	try:
		bleach = importlib.import_module("bleach")
		markdown = importlib.import_module("markdown")
	except ImportError as exc:
		raise ReminderError("Markdown rendering requires the packages in csv2gmail/requirements.txt.") from exc
	html = markdown.markdown(markdown_source, extensions=["sane_lists"])
	html = bleach.clean(
		html,
		tags=["p", "br", "strong", "em", "ul", "ol", "li", "a", "code", "blockquote", "h1", "h2", "h3"],
		attributes={"a": ["href", "title"]},
		protocols=["https", "mailto"],
		strip=True,
	)
	text = re.sub(r"!?(\[([^\]]*)\]\([^)]*\))", r"\2", markdown_source)
	text = re.sub(r"[*_`#>]", "", text)
	text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
	return text, html


def message_for(candidate: Candidate, settings: Mapping[str, Any], template_path: Path, reporting_date: date) -> EmailMessage:
	if candidate.level is None:
		raise ReminderError("Cannot create a message for a suppressed candidate.")
	try:
		template = template_path.read_text(encoding="utf-8")
	except FileNotFoundError as exc:
		raise ReminderError("Reminder template does not exist: {}".format(template_path)) from exc
	payment = settings.get("payment", {})
	if not isinstance(payment, dict):
		raise ReminderError("Settings payment must be an object.")
	context = dict(candidate.contact.properties)
	context.update({
		"member_id": candidate.receivable.member_id,
		"account": candidate.receivable.account,
		"outstanding_amount": euro(candidate.receivable.balance),
		"claims_total": euro(candidate.receivable.claims_total),
		"payments_total": euro(candidate.receivable.payments_total),
		"reporting_date": reporting_date.isoformat(),
		"due_date": candidate.receivable.due_date.isoformat() if candidate.receivable.due_date else "",
		"reminder_level": str(candidate.level.level),
		"account_holder": str(payment.get("account_holder", "")),
		"iban": str(payment.get("iban", "")),
		"bic": str(payment.get("bic", "")),
		"payment_reference": "",
		"signature": str(settings.get("signature", "")),
	})
	context["payment_reference"] = render_template(
		str(payment.get("payment_reference", candidate.receivable.member_id)), context
	)
	rendered_markdown = render_template(template, context)
	text_body, html_body = markdown_bodies(rendered_markdown)
	subject = render_template(candidate.level.subject, context)
	message = EmailMessage()
	message["To"] = candidate.contact.email
	sender = settings.get("sender")
	if sender:
		message["From"] = str(sender)
	message["Subject"] = subject
	message.set_content(text_body, charset="utf-8")
	message.add_alternative(html_body, subtype="html", charset="utf-8")
	return message


def create_gmail_draft(credentials_path: Path, token_path: Path, message: EmailMessage) -> Mapping[str, Any]:
	try:
		Request = importlib.import_module("google.auth.transport.requests").Request
		Credentials = importlib.import_module("google.oauth2.credentials").Credentials
		InstalledAppFlow = importlib.import_module("google_auth_oauthlib.flow").InstalledAppFlow
		build = importlib.import_module("googleapiclient.discovery").build
	except ImportError as exc:
		raise ReminderError("Gmail drafts require the packages in csv2gmail/requirements.txt.") from exc
	scopes = ["https://www.googleapis.com/auth/gmail.compose"]
	credentials = None
	if token_path.exists():
		credentials = Credentials.from_authorized_user_file(str(token_path), scopes)
	if credentials and credentials.expired and credentials.refresh_token:
		credentials.refresh(Request())
	if not credentials or not credentials.valid:
		if not credentials_path.exists():
			raise ReminderError("OAuth client credentials do not exist: {}".format(credentials_path))
		credentials = InstalledAppFlow.from_client_secrets_file(str(credentials_path), scopes).run_local_server(port=0)
	token_path.parent.mkdir(parents=True, exist_ok=True)
	token_path.write_text(credentials.to_json(), encoding="utf-8")
	raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
	service = build("gmail", "v1", credentials=credentials)
	return service.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--journal", type=Path, help="hledger journal to query")
	parser.add_argument("--contacts", type=Path, help="JSON contacts file")
	parser.add_argument("--settings", type=Path, help="JSON settings file")
	parser.add_argument("--template-dir", type=Path, help="Directory containing Markdown templates")
	parser.add_argument("--state-file", type=Path, default=Path("reminder-state.jsonl"), help="Append-only reminder event file")
	parser.add_argument("--reporting-date", default=date.today().isoformat(), help="As-of date (YYYY-MM-DD; default: today)")
	parser.add_argument("--hledger", default="hledger", help="hledger executable")
	parser.add_argument("--create-drafts", action="store_true", help="Create Gmail drafts; otherwise preview only")
	parser.add_argument("--credentials", type=Path, default=Path("credentials.json"), help="Google OAuth client credentials")
	parser.add_argument("--token", type=Path, default=Path("token.json"), help="Cached Google OAuth token")
	parser.add_argument("--only-if-no-payment-since", help="Suppress candidates with payments after this date")
	parser.add_argument("--force", action="store_true", help="Bypass escalation eligibility safeguards")
	parser.add_argument("--record-sent", metavar="MEMBER_ID", help="Append a confirmed sent event without Gmail access")
	parser.add_argument("--level", type=int, help="Reminder level for --record-sent")
	parser.add_argument("--balance", help="Outstanding balance for --record-sent")
	return parser


def record_sent(args: argparse.Namespace) -> int:
	if args.level is None or args.level < 1 or args.balance is None:
		raise ReminderError("--record-sent requires --level LEVEL (at least 1) and --balance AMOUNT.")
	reporting_date = parse_iso_date(args.reporting_date, "reporting date")
	append_event(args.state_file, ReminderEvent(args.record_sent, "sent", datetime.now(timezone.utc), args.level, parse_decimal(args.balance), reporting_date))
	print("Recorded sent reminder level {} for {}.".format(args.level, args.record_sent))
	return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
	args = build_parser().parse_args(argv)
	try:
		if args.record_sent:
			return record_sent(args)
		required = ("journal", "contacts", "settings", "template_dir")
		missing = ["--" + item.replace("_", "-") for item in required if getattr(args, item) is None]
		if missing:
			raise ReminderError("Missing required options: {}".format(", ".join(missing)))
		reporting_date = parse_iso_date(args.reporting_date, "reporting date")
		no_payment_since = parse_iso_date(args.only_if_no_payment_since, "payment cutoff") if args.only_if_no_payment_since else None
		executable = find_hledger(args.hledger)
		contacts = load_contacts(args.contacts)
		settings = load_json(args.settings, "Settings file")
		levels = load_levels(settings)
		events = load_events(args.state_file)
		unknown_event_members = sorted({event.member_id for event in events} - set(contacts))
		if unknown_event_members:
			raise ReminderError("Reminder history contains unknown member IDs: {}".format(", ".join(unknown_event_members)))
		receivables = query_receivables(executable, args.journal, reporting_date)
		register_csv = run_hledger(executable, args.journal, ["register", RECEIVABLE_PREFIX, "--end", (reporting_date + timedelta(days=1)).isoformat(), "-O", "csv"])
		postings = parse_register_csv(register_csv)
		minimum = parse_decimal(settings.get("reminder_threshold", "0"))
		candidates: List[Candidate] = []
		for receivable in receivables:
			if receivable.balance <= minimum:
				print("SUPPRESSED {}: balance is not above the reminder threshold.".format(receivable.member_id))
				continue
			contact = contacts.get(receivable.member_id)
			if contact is None:
				raise ReminderError("Outstanding receivable has no contact: {}".format(receivable.member_id))
			candidates.append(select_candidate(receivable, contact, levels, events, postings.get(receivable.member_id, []), reporting_date, args.force, no_payment_since))
		for candidate in candidates:
			level_label = str(candidate.level.level) if candidate.level else "-"
			print("{} | level {} | {} | {}".format(candidate.reason.upper(), level_label, candidate.contact.email, euro(candidate.receivable.balance)))
			if candidate.reason != "eligible":
				continue
			message = message_for(candidate, settings, args.template_dir / candidate.level.template, reporting_date)
			if not args.create_drafts:
				print("Subject: {}\n--- plain text ---\n{}--- HTML ---\n{}\n".format(message["Subject"], message.get_body(preferencelist=("plain",)).get_content(), message.get_body(preferencelist=("html",)).get_content()))
				continue
			result = create_gmail_draft(args.credentials, args.token, message)
			append_event(args.state_file, ReminderEvent(candidate.receivable.member_id, "draft_created", datetime.now(timezone.utc), candidate.level.level, candidate.receivable.balance, reporting_date, {"gmail_draft_id": result.get("id", "")}))
			print("Created Gmail draft {} for {}.".format(result.get("id", "(unknown id)"), candidate.contact.email))
		return 0
	except ReminderError as exc:
		print("error: {}".format(exc), file=sys.stderr)
		return 2


if __name__ == "__main__":
	raise SystemExit(main())
