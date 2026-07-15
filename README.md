# hledger → Gmail payment-reminder drafts

`csv2gmail.py` reads per-member receivable balances from an hledger journal, applies a reminder policy, renders Markdown templates into safe HTML plus a plain-text alternative, and creates **Gmail drafts only**. It never sends messages.

## Accounting convention

Give every member a stable ID and use exactly one receivable account below:

```hledger
assets:forderungen:mitgliedsbeitraege:<member-id>
```

Record a fee claim as a positive balance in that account and record a payment as a negative balance in the same account:

```hledger
2026-01-01 * Mitgliedsbeitrag 2026 – Max Mustermann
    assets:forderungen:mitgliedsbeitraege:member-0042    €120,00
    revenues:ideell:beitraege                            €-120,00

2026-02-10 * Zahlung Mitgliedsbeitrag – Max Mustermann
    assets:bank:giro                                     €80,00
    assets:forderungen:mitgliedsbeitraege:member-0042   €-80,00
```

The outstanding amount is the positive balance. The earliest positive receivable posting supplies the default due date for the initial overdue-age check. If payments must be allocated to separate claims, add an explicit claim-reference/due-date convention before relying on automatic escalation.

## Configuration

Copy the files in [examples](examples) outside version control and replace all sample values:

- `contacts.json`: map stable member IDs to `full_name`, `display_name`, `email`, and optional additional string properties, such as `salutation`. Every contact property is available to templates.
- `settings.json`: payment details, sender, threshold, and consecutive escalation levels.
- `templates/`: Markdown templates named by `policy.levels[].template`.
- `reminder-state.jsonl`: created automatically after a draft or a confirmed send. It is append-only and contains personal communication history.

Template variables use Python `{name}` syntax. Built-in fields are `{member_id}`, `{account}`, `{outstanding_amount}`, `{claims_total}`, `{payments_total}`, `{reporting_date}`, `{due_date}`, `{reminder_level}`, `{account_holder}`, `{iban}`, `{bic}`, `{payment_reference}`, and `{signature}`. Raw HTML is rejected. Links must use Markdown and are sanitized to `https` or `mailto` URLs.

## Installation

Install [hledger](https://hledger.org) and ensure `hledger` is on `PATH`. Install Python dependencies in the selected environment:

```text
pip install -r csv2gmail/requirements.txt
```

For Gmail, create a Google Cloud **Desktop app** OAuth client, enable the Gmail API, and save its downloaded client file as a private `credentials.json`. The first draft creation opens a browser login and writes a refresh token to private `token.json`. Both files are ignored by Git; do not commit or share them.

## Dry run

Dry run is the default and does not contact Gmail:

```text
python csv2gmail/csv2gmail.py --journal corpshausverein/all.journal --contacts private/contacts.json --settings private/settings.json --template-dir private/templates --state-file private/reminder-state.jsonl --reporting-date 2026-07-14
```

`--reporting-date` is an inclusive accounting cut-off. Claims and payments dated later are excluded; when omitted, it defaults to the local current date.

The preview prints each eligible or suppressed member and, for eligible members, the subject and both MIME bodies.

## Gmail drafts and reminder history

Create drafts only after inspecting a dry run:

```text
python csv2gmail/csv2gmail.py ... --create-drafts --credentials private/credentials.json --token private/token.json
```

A successful API response appends a `draft_created` event. Creating a draft does **not** advance reminder level or start a cooldown. Review and send the message manually in Gmail, then explicitly record that fact:

```text
python csv2gmail/csv2gmail.py --state-file private/reminder-state.jsonl --reporting-date 2026-07-14 --record-sent member-0042 --level 1 --balance 40.00
```

Only `sent` events advance escalation. Gmail sent-message detection is intentionally not implemented.

The policy suppresses a follow-up if a payment was posted after the prior confirmed reminder. A further optional `--only-if-no-payment-since YYYY-MM-DD` filter suppresses any member who paid after that cut-off. `--force` is conspicuous and bypasses policy safeguards; use it only after reviewing the preview.

## Test

```text
python -m unittest discover -s csv2gmail/tests
```
