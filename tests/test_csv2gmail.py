import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import csv2gmail as app


class Csv2GmailTests(unittest.TestCase):
    def setUp(self):
        self.contact = app.Contact(
            "member-0042",
            "Max Mustermann",
            "Max Mustermann",
            "max@example.org",
            {"full_name": "Max Mustermann", "display_name": "Max Mustermann", "email": "max@example.org", "salutation": "Herr Mustermann"},
        )
        self.receivable = app.Receivable(
            "member-0042",
            "assets:forderungen:mitgliedsbeitraege:member-0042",
            Decimal("40"),
            date(2026, 1, 1),
            Decimal("120"),
            Decimal("80"),
        )
        self.levels = [
            app.EscalationLevel(1, 14, 0, "reminder-1.md", "Erinnerung für {display_name}"),
            app.EscalationLevel(2, 14, 30, "reminder-2.md", "Zweite Erinnerung"),
        ]

    def test_parse_balance_csv_and_german_amount(self):
        rows = app.parse_balance_csv(
            'account,balance\nassets:forderungen:mitgliedsbeitraege:member-0042,"40,00 €"\n'
        )
        self.assertEqual(rows[0].member_id, "member-0042")
        self.assertEqual(rows[0].balance, Decimal("40.00"))
        self.assertEqual(app.euro(Decimal("1234.5")), "1.234,50 €")

    def test_eligible_first_reminder_after_grace_period(self):
        candidate = app.select_candidate(
            self.receivable,
            self.contact,
            self.levels,
            [],
            [(date(2026, 1, 1), Decimal("120")), (date(2026, 2, 10), Decimal("-80"))],
            date(2026, 1, 15),
        )
        self.assertEqual(candidate.reason, "eligible")
        self.assertEqual(candidate.level.level, 1)

    def test_payment_after_sent_reminder_suppresses_follow_up(self):
        event = app.ReminderEvent(
            "member-0042", "sent", datetime(2026, 2, 1, tzinfo=timezone.utc), 1,
            Decimal("120"), date(2026, 2, 1), {},
        )
        candidate = app.select_candidate(
            self.receivable,
            self.contact,
            self.levels,
            [event],
            [(date(2026, 1, 1), Decimal("120")), (date(2026, 2, 10), Decimal("-80"))],
            date(2026, 3, 5),
        )
        self.assertIn("payment posted", candidate.reason)

    def test_cooldown_uses_sent_not_draft(self):
        draft = app.ReminderEvent(
            "member-0042", "draft_created", datetime(2026, 2, 1, tzinfo=timezone.utc), 1,
            Decimal("120"), date(2026, 2, 1), {},
        )
        candidate = app.select_candidate(
            self.receivable, self.contact, self.levels, [draft],
            [(date(2026, 1, 1), Decimal("120"))], date(2026, 2, 20),
        )
        self.assertEqual(candidate.reason, "eligible")
        self.assertEqual(candidate.level.level, 1)

    def test_rendered_message_has_plain_and_html_bodies(self):
        with tempfile.TemporaryDirectory() as directory:
            template = Path(directory) / "reminder.md"
            template.write_text("Guten Tag {salutation},\n\n**{outstanding_amount}**", encoding="utf-8")
            candidate = app.Candidate(self.receivable, self.contact, self.levels[0], "eligible")
            message = app.message_for(candidate, {"payment": {}, "signature": "Test"}, template, date(2026, 7, 14))
        self.assertEqual(message["To"], "max@example.org")
        self.assertIn("40,00", message.get_body(preferencelist=("plain",)).get_content())
        self.assertIn("<strong>", message.get_body(preferencelist=("html",)).get_content())

    def test_template_rejects_raw_html_and_unknown_variables(self):
        with self.assertRaises(app.ReminderError):
            app.render_template("<script>alert(1)</script>", {})
        with self.assertRaises(app.ReminderError):
            app.render_template("Hello {missing}", {})

    def test_events_are_append_only_and_loadable(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.jsonl"
            event = app.ReminderEvent(
                "member-0042", "sent", datetime(2026, 7, 14, tzinfo=timezone.utc), 1,
                Decimal("40"), date(2026, 7, 14), {"note": "manual confirmation"},
            )
            app.append_event(state, event)
            loaded = app.load_events(state)
        self.assertEqual(loaded, [event])


if __name__ == "__main__":
    unittest.main()
