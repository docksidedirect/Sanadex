# Sanadex security release — what changed and how to deploy safely

This release closes the findings in the 26 December 2026 audit. It is a
security hard cut: **do not deploy it without a database backup and without
setting the required secrets first**.

## What is fixed

| Audit item | Fix |
| --- | --- |
| F1 — every sign-up shared one company | Each sign-up creates its own company, owner role and seeded chart/stores/treasuries. Every query is scoped by the session's company at the DB-connection layer. By-id access to another company returns 404. |
| F2 — trial restarts | Email must be verified before login/trial start; e-mail and phone are unique; a cookie-independent trial fingerprint (HMAC of User-Agent, Accept-Language and /24 IP prefix) blocks a trial signup when a stored guard shows a trial started from it in the last 30 days; refused attempts are recorded with their reason; paid-plan requests stay on admin review and manual company creation is the override; sign-up is limited to 3/day per address (10/hour); Turnstile is required; passwords are 10+ chars, letter+digit, and checked against 10,000 known passwords. |
| F3 — ledger never posted | Invoices, payments, receipts, payroll, damages, withdrawals, credit notes, opening/adjusting stock and service collections write balanced double-entry journals. Cancellation reverses the journal; the trial balance, P&L, balance sheet and cash-flow statement read the ledger; a reconciliation screen compares ledger vs operational balances. |
| F4 — new owner had no keys | Sign-up creates an Owner role. Owner can add staff, manage roles, settings and company backups. Settings are owner-only. New staff have a temporary password that must be changed on first login. |
| F5 — CSRF / CSP / headers | Every POST gets a per-session CSRF token (missing/invalid → HTTP 419), a nonce-based CSP, `default-src 'self'`, includeSubDomains HSTS, COOP/CORP, no product name in the `Server` header. |
| F6 — account lifecycle | One-time password reset, two-factor authentication (TOTP + recovery codes), revocable server-side sessions, session list, sign-out-other-devices/everywhere and a tenant-scoped audit log. |
| Admin delete | Platform admin(s) can permanently delete any account from Licence → Users; deleting a tenant owner removes that company and all its data immediately. CLI: `python manage.py delete-account --username NAME --yes`. Last admin/self-delete are refused. |

## Behaviour you must expect on the first upgraded start

1. **Legacy shared accounts are locked.** Accounts created under the old
   one-shared-company model are flagged `legacy_shared=1` and `active=0` in
   the same migration. They cannot log in. The platform admin can delete them
   from Licence → Users, or remove all of them at once:
   `python manage.py delete-account --all-legacy --yes`.
   Legitimate customers must be reviewed and re-onboarded manually; there is
   no safe way to automatically split mixed historical books. Their existing
   data remains in company 1 for the admin to review/purge.
2. **Self sign-up stays closed until all of these are set:** SMTP, Cloudflare
   Turnstile keys, a public URL, and the platform "allow signup" switch.
3. **Weak passwords are refused at login.** This includes the old `admin123`.
   Set `SANADEX_ADMIN_PASSWORD` to a strong value before deploying, or use
   `python manage.py reset-admin`.
4. **New sign-ups have no phone verification yet** until either Twilio is
   configured or the platform admin uses Licence → Users → "Verify phone
   manually". Invoices cannot be saved before the company phone is verified.
5. **Company owners get a company-only backup export.** The full SQLite file
   and Google Drive configuration remain platform-admin-only.
6. **New users must enroll 2FA at first login.** Accounts created after this
   release (company owners and staff) are flagged `require_2fa=1`; they must
   add the key to an authenticator app and confirm a code before using the
   application. The existing platform admin and pre-existing accounts are not
   affected.
7. **The trial fingerprint ignores the device cookie.** Clearing the cookie no
   longer creates a fresh trial. The gate hashes only the User-Agent,
   Accept-Language and /24 IP prefix, uses a 30-day looked-back window, applies
   to trial-plan signups only and records refused attempts in
   `signup_guards.reason`. Existing guard rows are automatically re-keyed from
   their stored request fields on upgrade.

> **Engine note:** tenant isolation is enforced by SQLite connection-scoped
> views. SQL Server (`SANADEX_DB=mssql`) is deliberately fail-closed for normal
> users until an equivalent SQL Server row-level-security policy is deployed;
> do not switch engines for this release. The live instance is on SQLite.

## Required production environment

Generate each secret separately (do not reuse one value):

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Set at least:

```dotenv
SANADEX_SECRET=<48+ random characters>
SANADEX_LICENSE_SECRET=<different 48+ random characters>
SANADEX_ADMIN_PASSWORD=<strong password, 10+ chars, letter + digit>
SANADEX_PUBLIC_URL=https://sanadex.wanis.online
SANADEX_FORCE_HTTPS=1
SANADEX_TRUST_PROXY=1
```

Keep `ADMIN_PASSWORD.txt` and `.env` off the server/webroot after setup. The
`.dockerignore` now excludes `.env` and that file from the image.

For self sign-up, add:

```dotenv
SANADEX_SMTP_HOST=...
SANADEX_SMTP_PORT=587
SANADEX_SMTP_USER=...
SANADEX_SMTP_PASSWORD=...
SANADEX_SMTP_FROM=...
SANADEX_SMTP_TLS=starttls
SANADEX_PUBLIC_URL=https://sanadex.wanis.online
SANADEX_TURNSTILE_SITE_KEY=...
SANADEX_TURNSTILE_SECRET_KEY=...
```

Optional phone OTP (Twilio):

```dotenv
SANADEX_TWILIO_ACCOUNT_SID=...
SANADEX_TWILIO_AUTH_TOKEN=...
SANADEX_TWILIO_FROM=+...
```

## Suggested order of operations

1. **Take a full backup** of the live database and download it.
2. Set the environment variables above in the hosting panel (Coolify/Compose)
   or in the `.env` next to the app.
3. Deploy the new code / restart the service.
4. Login as the platform admin. If `admin123` was still in use, the login is
   refused by design; run `python manage.py reset-admin` from the server
   console and use the new password.
5. Open **Licence → Self sign-up gate**: confirm SMTP/Turnstile are "Ready".
   Delete the audit/farm accounts and any locked legacy accounts. Leave
   self sign-up off until verification is fully configured.
6. To onboard a legitimate customer while self sign-up is off, use
   **Licence → Create a company manually** (or
   `python manage.py create-tenant --company ... --full-name ... --username ...
   --email ... --phone ...`). Give the owner the temporary password; they must
   change it on first login.
7. Turn on self sign-up only after sending yourself a test sign-up and
   confirming the activation email arrives.
8. Verify: create two throwaway companies and confirm neither sees the
   other's customer/invoice; confirm an invoice appears in Journals and Trial
   Balance; confirm a POST without a token returns 419.

## Verification checklist

- `/healthz` returns minimal readiness JSON (no user counts).
- `POST /invoice/1/cancel` without a CSRF token returns **419**.
- A second company cannot access the first company's customer by URL.
- An invoice creates a balanced journal, sets `invoices.journal_id`, and shows
  in Trial Balance / P&L.
- Cancelling a sale creates a reversing journal.
- Password reset link is one-time, expires in 30 minutes and clears sessions.
- Owner can open **Users, Roles, Backup and Audit**; Staff cannot open Users,
  Roles, Backup or Settings.
- Owner opening **Backup** gets the redacted company ZIP, not the raw SQLite
  file or Google Drive secrets.
- A missing/invalid CSRF token returns 419, CSP reports only nonce-matched
  scripts, and the response no longer contains `Server: Sanadex`.
