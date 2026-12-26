# -*- coding: utf-8 -*-
"""Sanadex.wanis.online - data layer.

Runs on SQLite out of the box (zero install) and can be pointed at Microsoft
SQL Server through pyodbc when ``SANADEX_DB=mssql`` is set.

The schema is declared once, as Python data, and rendered for the active
dialect, so both engines stay in sync and existing databases are upgraded in
place (missing columns are added, never dropped).
"""
import os
import io
import json
import re
import shutil
import sqlite3
import time
import zipfile

APP_NAME = 'Sanadex.wanis.online'
BASE = os.path.dirname(os.path.abspath(__file__))
DIALECT = (os.environ.get('SANADEX_DB') or 'sqlite').strip().lower()
MSSQL_DSN = os.environ.get('SANADEX_MSSQL_DSN', '')

if DIALECT in ('mssql', 'sqlserver', 'sql-server'):
    DIALECT = 'mssql'
else:
    DIALECT = 'sqlite'

DB_PATH = os.environ.get('SANADEX_DB_PATH') or os.path.join(BASE, 'sanadex.db')
BACKUP_DIR = os.environ.get('SANADEX_BACKUP_DIR') or os.path.join(BASE, 'backups')
UPLOAD_DIR = os.environ.get('SANADEX_UPLOAD_DIR') or os.path.join(BASE, 'uploads')
LEGACY_DB = os.path.join(BASE, 'sahm.db')
KEEP_BACKUPS = 40
SCHEMA_VERSION = 5

# --------------------------------------------------------------------------- #
# schema declaration:  table -> [(column, kind, default)]
# kind: int | real | str(200) | text | ts
# --------------------------------------------------------------------------- #
TABLES = {
    'company': [
        ('name', 'str', ''), ('phone', 'str', ''), ('address', 'str', ''), ('email', 'str', ''),
        ('tax_number', 'str', ''), ('cr_number', 'str', ''), ('logo', 'str', ''), ('currency', 'str', 'EGP'),
        ('company_type', 'str', 'retail'), ('lang', 'str', 'ar'), ('accent', 'str', 'clay'),
        ('inv_prefix', 'str', 'INV-'), ('inv_suffix', 'str', ''),
        ('pinv_prefix', 'str', 'PUR-'), ('pinv_suffix', 'str', ''),
        ('order_prefix', 'str', 'SO-'), ('vch_prefix', 'str', 'VCH-'),
        ('next_sale_no', 'int', 1), ('next_purchase_no', 'int', 1),
        ('next_order_no', 'int', 1), ('next_voucher_no', 'int', 1),
        ('tax_percent', 'real', 14), ('auto_backup', 'int', 0), ('backup_hours', 'int', 24),
        ('allow_signup', 'int', 1),
        ('last_backup', 'ts', 0), ('expiry_alert_days', 'int', 30), ('restrict_scope', 'int', 1),
        ('gdrive_enabled', 'int', 0), ('gdrive_client_id', 'str', ''), ('gdrive_client_secret', 'str', ''),
        ('gdrive_refresh_token', 'text', ''), ('gdrive_folder_id', 'str', ''),
        ('gdrive_last_sync', 'ts', 0), ('gdrive_email', 'str', ''),
        ('invoice_terms', 'text', ''), ('receipt_footer', 'str', ''),
        ('theme', 'str', 'light'), ('show_cost', 'int', 1),
        ('telegram_enabled', 'int', 0), ('telegram_token', 'text', ''),
        ('telegram_chat_id', 'str', ''), ('telegram_digest_hour', 'int', 21),
        ('public_url', 'str', ''),
        # Tenant/subscription state.  Platform company 1 is the admin's own row.
        ('owner_user_id', 'int', 0), ('status', 'str', 'active'),
        ('trial_started', 'ts', 0), ('trial_end', 'ts', 0),
        ('platform', 'int', 0), ('deleted_at', 'ts', 0),
        ('created_at', 'ts', 0),
        ('phone_norm', 'str', ''), ('phone_verified', 'int', 0),
        ('phone_verified_at', 'ts', 0),
    ],
    'roles': [
        ('name', 'str', ''), ('notes', 'str', ''), ('is_system', 'int', 0),
        ('is_owner', 'int', 0),
        ('p_sell', 'int', 0), ('p_buy', 'int', 0), ('p_inv', 'int', 0), ('p_treasury', 'int', 0),
        ('p_reports', 'int', 0), ('p_settings', 'int', 0), ('p_hr', 'int', 0), ('p_acc', 'int', 0),
        ('p_services', 'int', 0), ('p_inst', 'int', 0),
    ],
    'users': [
        ('username', 'str', ''), ('password', 'text', ''), ('full_name', 'str', ''), ('phone', 'str', ''),
        ('email', 'str', ''), ('role_id', 'int', 0), ('treasury_id', 'int', 0), ('store_id', 'int', 0),
        ('is_admin', 'int', 0), ('active', 'int', 1), ('lang', 'str', ''),
        ('created_at', 'ts', 0), ('last_login', 'ts', 0), ('notes', 'str', ''),
        ('trial_started', 'ts', 0), ('licensed', 'int', 0),
        # Identity, verification and session-hardening fields.
        ('email_norm', 'str', ''), ('phone_norm', 'str', ''),
        ('email_verified', 'int', 0), ('phone_verified', 'int', 0),
        ('email_verified_at', 'ts', 0), ('phone_verified_at', 'ts', 0),
        ('must_change_password', 'int', 0), ('totp_secret', 'str', ''),
        ('totp_enabled', 'int', 0), ('signup_fingerprint', 'str', ''),
        ('signup_ip', 'str', ''), ('legacy_shared', 'int', 0),
        ('password_changed_at', 'ts', 0), ('last_ip', 'str', ''),
        ('requested_plan', 'str', ''),
        ('require_2fa', 'int', 0),
    ],
    'stores': [('name', 'str', ''), ('location', 'str', ''), ('phone', 'str', ''),
               ('manager', 'str', ''), ('active', 'int', 1)],
    'treasuries': [('name', 'str', ''), ('ttype', 'str', 'cash'), ('balance', 'real', 0),
                   ('account_no', 'str', ''), ('iban', 'str', ''), ('bank_name', 'str', ''),
                   ('active', 'int', 1)],
    'treasury_transfers': [('tfrom', 'int', 0), ('tto', 'int', 0), ('amount', 'real', 0),
                           ('tdate', 'str', ''), ('note', 'str', ''), ('user_id', 'int', 0),
                           ('ttime', 'ts', 0), ('number', 'str', '')],
    'price_tiers': [('name', 'str', ''), ('percent', 'real', 0), ('is_default', 'int', 0),
                    ('notes', 'str', '')],
    'customers': [('name', 'str', ''), ('phone', 'str', ''), ('email', 'str', ''), ('address', 'str', ''),
                  ('tax_number', 'str', ''), ('tier_id', 'int', 0), ('credit_limit', 'real', 0),
                  ('opening_balance', 'real', 0), ('balance', 'real', 0), ('active', 'int', 1),
                  ('notes', 'str', '')],
    'suppliers': [('name', 'str', ''), ('phone', 'str', ''), ('email', 'str', ''), ('address', 'str', ''),
                  ('tax_number', 'str', ''), ('opening_balance', 'real', 0), ('balance', 'real', 0),
                  ('active', 'int', 1), ('notes', 'str', '')],
    'items': [('code', 'str', ''), ('name', 'str', ''), ('name_en', 'str', ''), ('category', 'str', ''),
              ('brand', 'str', ''), ('purchase_price', 'real', 0), ('sale_price', 'real', 0),
              ('min_price', 'real', 0), ('reorder_level', 'real', 0), ('has_expiry', 'int', 0),
              ('notes', 'str', ''), ('active', 'int', 1)],
    'item_units': [('item_id', 'int', 0), ('name', 'str', ''), ('factor', 'real', 1), ('barcode', 'str', ''),
                   ('sale_price', 'real', 0), ('purchase_price', 'real', 0), ('is_base', 'int', 0)],
    'item_batches': [('item_id', 'int', 0), ('store_id', 'int', 0), ('qty', 'real', 0),
                     ('expiry_date', 'str', ''), ('batch_no', 'str', '')],
    'stock_movements': [('item_id', 'int', 0), ('unit_id', 'int', 0), ('store_id', 'int', 0),
                        ('qty', 'real', 0), ('ref_type', 'str', ''), ('ref_id', 'int', 0),
                        ('mdate', 'str', ''), ('note', 'str', ''), ('user_id', 'int', 0)],
    'invoices': [('number', 'str', ''), ('itype', 'str', 'sale'), ('idate', 'str', ''),
                 ('due_date', 'str', ''), ('party_type', 'str', ''), ('party_id', 'int', 0),
                 ('store_id', 'int', 0), ('treasury_id', 'int', 0), ('subtotal', 'real', 0),
                 ('discount', 'real', 0), ('tax', 'real', 0), ('tax_percent', 'real', 0),
                 ('net', 'real', 0), ('paid', 'real', 0), ('status', 'str', 'paid'),
                 ('notes', 'str', ''), ('ref', 'str', ''), ('user_id', 'int', 0),
                 ('is_tax', 'int', 0), ('ctime', 'ts', 0), ('order_id', 'int', 0),
                 ('journal_id', 'int', 0)],
    'invoice_items': [('invoice_id', 'int', 0), ('item_id', 'int', 0), ('unit_id', 'int', 0),
                      ('qty', 'real', 0), ('price', 'real', 0), ('cost', 'real', 0),
                      ('discount', 'real', 0), ('total', 'real', 0), ('expiry_date', 'str', ''),
                      ('tier_pct', 'real', 0)],
    'doc_orders': [('number', 'str', ''), ('otype', 'str', 'sale'), ('party_id', 'int', 0),
                   ('odate', 'str', ''), ('due_date', 'str', ''), ('status', 'str', 'pending'),
                   ('notes', 'str', ''), ('user_id', 'int', 0), ('ctime', 'ts', 0),
                   ('invoice_id', 'int', 0)],
    'doc_order_items': [('order_id', 'int', 0), ('item_id', 'int', 0), ('unit_id', 'int', 0),
                        ('qty', 'real', 0), ('price', 'real', 0)],
    'transfers': [('number', 'str', ''), ('from_store', 'int', 0), ('to_store', 'int', 0),
                  ('tdate', 'str', ''), ('note', 'str', ''), ('user_id', 'int', 0), ('ctime', 'ts', 0)],
    'transfer_items': [('transfer_id', 'int', 0), ('item_id', 'int', 0), ('unit_id', 'int', 0),
                       ('qty', 'real', 0)],
    'damages': [('item_id', 'int', 0), ('store_id', 'int', 0), ('qty', 'real', 0), ('unit_id', 'int', 0),
                ('ddate', 'str', ''), ('note', 'str', ''), ('user_id', 'int', 0), ('reason', 'str', ''),
                ('journal_id', 'int', 0)],
    'withdrawals': [('treasury_id', 'int', 0), ('amount', 'real', 0), ('wtype', 'str', 'personal'),
                    ('wdate', 'str', ''), ('note', 'str', ''), ('user_id', 'int', 0),
                    ('journal_id', 'int', 0)],
    'vouchers': [('number', 'str', ''), ('vtype', 'str', 'receipt'), ('treasury_id', 'int', 0),
                 ('party_type', 'str', ''), ('party_id', 'int', 0), ('amount', 'real', 0),
                 ('vdate', 'str', ''), ('note', 'str', ''), ('user_id', 'int', 0),
                 ('ctime', 'ts', 0), ('cheque_id', 'int', 0), ('journal_id', 'int', 0)],
    'credit_notes': [('number', 'str', ''), ('party_type', 'str', 'customer'), ('party_id', 'int', 0),
                     ('ctype', 'str', 'discount'), ('amount', 'real', 0), ('cdate', 'str', ''),
                     ('note', 'str', ''), ('user_id', 'int', 0), ('ctime', 'ts', 0),
                     ('journal_id', 'int', 0)],
    'reminders': [('title', 'str', ''), ('rdate', 'str', ''), ('note', 'str', ''),
                  ('done', 'int', 0), ('user_id', 'int', 0), ('priority', 'str', 'normal'),
                  ('ref_type', 'str', ''), ('ref_id', 'int', 0)],
    'offers': [('name', 'str', ''), ('item_id', 'int', 0), ('discount_percent', 'real', 0),
               ('start_date', 'str', ''), ('end_date', 'str', ''), ('active', 'int', 1),
               ('scope', 'str', 'item')],
    'accounts_chart': [('code', 'str', ''), ('name', 'str', ''), ('name_en', 'str', ''),
                       ('parent_id', 'int', 0), ('atype', 'str', 'asset'), ('is_group', 'int', 0),
                       ('active', 'int', 1)],
    'journals': [('number', 'str', ''), ('jdate', 'str', ''), ('note', 'str', ''),
                 ('user_id', 'int', 0), ('ctime', 'ts', 0), ('ref', 'str', ''),
                 ('source_type', 'str', ''), ('source_id', 'int', 0),
                 ('reversal_of', 'int', 0), ('reversed_by', 'int', 0)],
    'journal_lines': [('journal_id', 'int', 0), ('account_id', 'int', 0), ('debit', 'real', 0),
                      ('credit', 'real', 0), ('note', 'str', '')],
    'installment_plans': [('customer_id', 'int', 0), ('invoice_id', 'int', 0), ('total', 'real', 0),
                          ('count', 'int', 0), ('period', 'str', 'month'), ('start_date', 'str', ''),
                          ('notes', 'str', ''), ('user_id', 'int', 0), ('ctime', 'ts', 0),
                          ('down_payment', 'real', 0)],
    'installments': [('plan_id', 'int', 0), ('due_date', 'str', ''), ('amount', 'real', 0),
                     ('paid', 'int', 0), ('paid_date', 'str', ''), ('paid_amount', 'real', 0),
                     ('treasury_id', 'int', 0)],
    'job_roles': [('name', 'str', ''), ('notes', 'str', '')],
    'salary_packages': [('name', 'str', ''), ('basic', 'real', 0), ('housing', 'real', 0),
                        ('transport', 'real', 0), ('allowance', 'real', 0), ('notes', 'str', '')],
    'employees': [('name', 'str', ''), ('phone', 'str', ''), ('email', 'str', ''),
                  ('national_id', 'str', ''), ('job_role_id', 'int', 0), ('package_id', 'int', 0),
                  ('salary_type', 'str', 'monthly'), ('salary', 'real', 0), ('daily_rate', 'real', 0),
                  ('hire_date', 'str', ''), ('active', 'int', 1), ('notes', 'str', '')],
    'attendance': [('employee_id', 'int', 0), ('adate', 'str', ''), ('status', 'str', 'present'),
                   ('hours', 'real', 0), ('note', 'str', '')],
    'holidays': [('name', 'str', ''), ('hdate', 'str', ''), ('htype', 'str', 'public'),
                 ('notes', 'str', '')],
    'emp_payments': [('employee_id', 'int', 0), ('ptype', 'str', 'bonus'), ('amount', 'real', 0),
                     ('pdate', 'str', ''), ('note', 'str', '')],
    'advances': [('employee_id', 'int', 0), ('amount', 'real', 0), ('adate', 'str', ''),
                 ('note', 'str', ''), ('deducted', 'int', 0)],
    'payroll_runs': [('month', 'str', ''), ('run_date', 'str', ''), ('note', 'str', ''),
                     ('user_id', 'int', 0), ('total_net', 'real', 0), ('ctime', 'ts', 0),
                     ('journal_id', 'int', 0)],
    'payslips': [('run_id', 'int', 0), ('employee_id', 'int', 0), ('base', 'real', 0),
                 ('bonus', 'real', 0), ('deduction', 'real', 0), ('advance', 'real', 0),
                 ('net', 'real', 0), ('att_days', 'real', 0)],
    'service_orders': [('number', 'str', ''), ('customer_name', 'str', ''), ('phone', 'str', ''),
                       ('device', 'str', ''), ('problem', 'str', ''), ('cost', 'real', 0),
                       ('paid', 'real', 0), ('status', 'str', 'received'), ('sdate', 'str', ''),
                       ('delivery_date', 'str', ''), ('technician', 'str', ''), ('notes', 'str', ''),
                       ('user_id', 'int', 0), ('ctime', 'ts', 0)],
    'cheques': [('number', 'str', ''), ('ctype', 'str', 'in'), ('party_type', 'str', 'customer'),
                ('party_id', 'int', 0), ('bank', 'str', ''), ('amount', 'real', 0),
                ('due_date', 'str', ''), ('status', 'str', 'pending'), ('treasury_id', 'int', 0),
                ('note', 'str', ''), ('user_id', 'int', 0), ('ctime', 'ts', 0)],
    'audit_log': [('ts', 'ts', 0), ('user_id', 'int', 0), ('username', 'str', ''),
                  ('action', 'str', ''), ('entity', 'str', ''), ('entity_id', 'int', 0),
                  ('detail', 'str', ''), ('ip', 'str', '')],
    'app_meta': [('k', 'str', ''), ('v', 'text', '')],
    'licenses': [('key', 'text', ''), ('customer', 'str', ''), ('edition', 'str', 'standard'),
                 ('seats', 'int', 1), ('issued', 'str', ''), ('expires', 'str', ''),
                 ('machine', 'str', ''), ('status', 'str', 'active'), ('created_at', 'ts', 0),
                 ('created_by', 'str', ''), ('note', 'str', '')],
    # Per-account subscriptions: requested at sign-up, activated/renewed by the admin.
    'subscriptions': [('user_id', 'int', 0), ('plan', 'str', ''), ('price', 'real', 0),
                      ('days', 'int', 0), ('starts', 'ts', 0), ('expires', 'ts', 0),
                      ('status', 'str', 'pending'), ('created_at', 'ts', 0),
                      ('created_by', 'str', ''), ('note', 'str', '')],
    # ---- platform/security tables ------------------------------------- #
    'user_sessions': [('user_id', 'int', 0), ('token_hash', 'str', ''),
                      ('created_at', 'ts', 0), ('last_seen', 'ts', 0),
                      ('expires_at', 'ts', 0), ('revoked_at', 'ts', 0),
                      ('ip', 'str', ''), ('user_agent', 'str', '')],
    'email_verifications': [('user_id', 'int', 0), ('token_hash', 'str', ''),
                            ('created_at', 'ts', 0), ('expires_at', 'ts', 0),
                            ('used_at', 'ts', 0)],
    'password_resets': [('user_id', 'int', 0), ('token_hash', 'str', ''),
                        ('created_at', 'ts', 0), ('expires_at', 'ts', 0),
                        ('used_at', 'ts', 0), ('ip', 'str', '')],
    'phone_verifications': [('user_id', 'int', 0), ('phone_norm', 'str', ''),
                            ('code_hash', 'str', ''), ('created_at', 'ts', 0),
                            ('expires_at', 'ts', 0), ('used_at', 'ts', 0),
                            ('attempts', 'int', 0)],
    'signup_guards': [('user_id', 'int', 0), ('fingerprint', 'str', ''),
                      ('device_id', 'str', ''), ('ip', 'str', ''),
                      ('ip_prefix', 'str', ''), ('user_agent', 'str', ''),
                      ('accept_language', 'str', ''), ('created_at', 'ts', 0),
                      ('reason', 'str', '')],
    'trial_claims': [('user_id', 'int', 0), ('kind', 'str', ''),
                     ('value_hash', 'str', ''), ('verified_at', 'ts', 0),
                     ('created_at', 'ts', 0)],
    'rate_events': [('bucket', 'str', ''), ('key', 'str', ''),
                    ('ts', 'ts', 0)],
    'user_recovery_codes': [('user_id', 'int', 0), ('code_hash', 'str', ''),
                            ('used_at', 'ts', 0), ('created_at', 'ts', 0)],
    'demo_batches': [('cash_treasury_id', 'int', 0), ('cash_amount', 'real', 0),
                     ('created_at', 'ts', 0), ('user_id', 'int', 0)],
}

# Every operational table is tenant-owned.  The platform tables (company,
# app_meta, licenses) and the three core tables created above predate tenancy;
# company_id is added here rather than repeated in each declaration.
PLATFORM_TABLES = {'company', 'app_meta', 'licenses'}
TENANT_TABLES = set(TABLES) - PLATFORM_TABLES
for _table in TENANT_TABLES:
    if _table in TABLES and all(col[0] != 'company_id' for col in TABLES[_table]):
        TABLES[_table].append(('company_id', 'int', 0))

INDEXES = [
    ('ix_users_name', 'users', ['username'], True),
    ('ix_meta_key', 'app_meta', ['k'], True),
    ('ix_mov_item', 'stock_movements', ['item_id', 'store_id'], False),
    ('ix_mov_ref', 'stock_movements', ['ref_type', 'ref_id'], False),
    ('ix_ii_inv', 'invoice_items', ['invoice_id'], False),
    ('ix_inv_date', 'invoices', ['itype', 'idate'], False),
    ('ix_inv_party', 'invoices', ['party_type', 'party_id'], False),
    ('ix_item_units_item', 'item_units', ['item_id'], False),
    ('ix_batch_item', 'item_batches', ['item_id', 'store_id'], False),
    ('ix_ord_type', 'doc_orders', ['otype', 'status'], False),
    ('ix_audit_ts', 'audit_log', ['ts'], False),
    ('ix_att_emp', 'attendance', ['employee_id', 'adate'], True),
    ('ix_jlines', 'journal_lines', ['journal_id'], False),
    ('ix_inst_plan', 'installments', ['plan_id'], False),
    ('ix_sub_user', 'subscriptions', ['user_id', 'status'], False),
    ('ix_session_token', 'user_sessions', ['token_hash'], True),
    ('ix_session_user', 'user_sessions', ['user_id', 'revoked_at'], False),
    ('ix_claim_kind', 'trial_claims', ['kind', 'value_hash'], True),
    ('ix_claim_user', 'trial_claims', ['user_id'], False),
    ('ix_guard_fp', 'signup_guards', ['fingerprint'], False),
    ('ix_guard_company', 'signup_guards', ['company_id'], False),
    ('ix_verify_user', 'email_verifications', ['user_id'], False),
    ('ix_reset_user', 'password_resets', ['user_id'], False),
    ('ix_phone_user', 'phone_verifications', ['user_id'], False),
    ('ix_rate_key', 'rate_events', ['bucket', 'key', 'ts'], False),
    ('ix_journal_source', 'journals', ['source_type', 'source_id'], False),
]

KIND_SQLITE = {'int': 'INTEGER', 'real': 'REAL', 'str': 'TEXT', 'text': 'TEXT', 'ts': 'REAL'}
KIND_MSSQL = {'int': 'BIGINT', 'real': 'FLOAT', 'str': 'NVARCHAR(200)', 'text': 'NVARCHAR(MAX)',
              'ts': 'FLOAT'}


# --------------------------------------------------------------------------- #
# connection
# --------------------------------------------------------------------------- #
class Cursor:
    """Cursor proxy: identical dict rows on SQLite and SQL Server."""

    def __init__(self, cur, dialect='sqlite', lastrowid=None):
        self._cur = cur
        self.dialect = dialect
        self._lastrowid = lastrowid

    @property
    def lastrowid(self):
        rid = self._lastrowid
        if rid is None:
            rid = getattr(self._cur, 'lastrowid', None)
        return rid

    def _row(self, raw):
        if raw is None:
            return None
        if self.dialect == 'mssql':
            cols = [d[0] for d in (self._cur.description or [])]
            return dict(zip(cols, tuple(raw)))
        return raw

    def fetchone(self):
        return self._row(self._cur.fetchone())

    def fetchall(self):
        rows = self._cur.fetchall()
        if self.dialect == 'mssql':
            return [self._row(r) for r in rows]
        return rows

    @property
    def rowcount(self):
        return self._cur.rowcount


class Conn:
    def __init__(self, raw, dialect):
        self.raw = raw
        self.dialect = dialect
        self.tenant_id = None
        self.platform_admin = False
        self._tenant_views_ready = False
        # Request connections defer commits so a document and its ledger
        # posting (or a failed workflow's partial changes) commit/roll back
        # together.  Background helpers keep the default immediate behaviour.
        self.defer_commit = False

    def execute(self, sql, args=()):
        args = tuple(args or ())
        sql, args = self._rewrite_tenant_sql(sql, args)
        if self.dialect == 'mssql':
            cur = self.raw.cursor()
            low = sql.lstrip().lower()
            if low.startswith('insert into'):
                cur.execute('SET NOCOUNT ON; ' + sql + '; SELECT SCOPE_IDENTITY()')
                row = cur.fetchone()
                rid = int(row[0]) if row and row[0] is not None else None
                return Cursor(cur, self.dialect, rid)
            cur.execute(sql, args)
            return Cursor(cur, self.dialect)
        cur = self.raw.execute(sql, args)
        return Cursor(cur, self.dialect)

    def executemany(self, sql, seq):
        sql, seq = self._rewrite_tenant_many(sql, seq)
        cur = self.raw.executemany(sql, seq)
        return Cursor(cur, self.dialect)

    def executescript(self, sql):
        if self.dialect == 'mssql':
            for stmt in [s.strip() for s in sql.split(';') if s.strip()]:
                self.raw.cursor().execute(stmt)
        else:
            self.raw.executescript(sql)

    def commit(self):
        if self.defer_commit:
            return
        self.raw.commit()

    def force_commit(self):
        self.raw.commit()

    def rollback(self):
        try:
            self.raw.rollback()
        except Exception:
            pass

    def close(self):
        try:
            self.raw.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # Tenant isolation.
    #
    # SQLite has no row-level security.  For every request that belongs to a
    # tenant we install temporary views that make unqualified SELECTs
    # company-scoped, and we rewrite INSERT/UPDATE/DELETE to target the real
    # (`main`) table with company_id set/filtered.  Because every query in the
    # product uses unqualified table names, this protects list screens, joins,
    # subqueries, aggregates and by-id lookups without relying on each view
    # author remembering to add a filter.
    # ------------------------------------------------------------------ #
    TENANT_COLUMNS = ('company_id',)

    def set_tenant(self, company_id, platform_admin=False):
        """Scope this connection to a company (or let the platform admin see all)."""
        self.tenant_id = int(company_id or 0)
        self.platform_admin = bool(platform_admin)
        if self.dialect != 'sqlite':
            # SQL Server is intentionally fail-closed: row-level security is a
            # separate deployment task and must never silently fall back to a
            # shared, unfiltered connection.
            if not self.platform_admin:
                raise RuntimeError(
                    'Tenant isolation is not configured for SQL Server. '
                    'Run Sanadex on SQLite or enable the equivalent SQL Server RLS policy.')
            return
        if self.platform_admin:
            # Platform operators intentionally see every tenant (licence,
            # support and account deletion screens).  Inserts still receive a
            # concrete company id in _rewrite_tenant_sql.
            self._tenant_views_ready = True
            return
        self._tenant_views_ready = False
        self._install_tenant_views()

    def _install_tenant_views(self):
        if self._tenant_views_ready or self.tenant_id is None:
            return
        tenant = int(self.tenant_id)
        # Rebuild from scratch in case set_tenant is called again on one connection.
        for table in TENANT_TABLES:
            try:
                self.raw.execute(f'DROP VIEW IF EXISTS temp."{table}"')
            except Exception:
                pass
        for table in TENANT_TABLES:
            if table == 'company':
                continue
            try:
                self.raw.execute(
                    f'CREATE TEMP VIEW "{table}" AS '
                    f'SELECT * FROM main."{table}" WHERE company_id = {tenant}')
            except Exception:
                # A table may not exist yet on an old database.  Closing the
                # hole by failing closed is safer than silently exposing data.
                raise
        # The app historically asks for `company WHERE id=1`.  Present the
        # current tenant's row under that conventional id, while writes are
        # rewritten to the real company id below.
        columns = [row['name'] for row in self.raw.execute(
            'PRAGMA main.table_info(company)').fetchall()]
        cols = ', '.join(
            ('1 AS id' if name == 'id' else f'"{name}"')
            for name in columns if name != 'company_id')
        self.raw.execute(
            f'CREATE TEMP VIEW "company" AS SELECT {cols} FROM main."company" '
            f'WHERE id = {tenant}')
        self._tenant_views_ready = True

    @staticmethod
    def _depth_find(sql, keyword, start=0):
        """Find *keyword* at top level (not in quotes or nested parens)."""
        keyword = keyword.lower()
        depth = 0
        quote = ''
        i = start
        n = len(sql)
        while i < n:
            ch = sql[i]
            if quote in ('-', '/'):
                if quote == '-' and ch == '\n':
                    quote = ''
                elif quote == '/' and sql[i:i + 2] == '*/':
                    quote = ''
                    i += 2
                    continue
                i += 1
                continue
            if quote:
                if ch == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                        continue
                    quote = ''
                i += 1
                continue
            if ch in ("'", '"', '`', '['):
                quote = ch if ch != '[' else ']'
                i += 1
                continue
            if ch == '-' and sql[i:i + 2] == '--':
                quote = '-'
                i += 2
                continue
            if ch == '/' and sql[i:i + 2] == '/*':
                quote = '/'
                i += 2
                continue
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth = max(0, depth - 1)
            elif depth == 0 and sql[i:i + len(keyword)].lower() == keyword:
                before = sql[i - 1] if i else ' '
                after = sql[i + len(keyword)] if i + len(keyword) < n else ' '
                if not (before.isalnum() or before == '_') and not (after.isalnum() or after == '_'):
                    return i
            i += 1
        return -1

    def _rewrite_tenant_sql(self, sql, args):
        """Return a tenant-safe (sql, args) pair for a single statement."""
        if self.tenant_id is None or self.dialect != 'sqlite':
            return sql, args
        text = str(sql or '')
        stripped = text.lstrip()
        match = re.match(r'^(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+([A-Za-z_]\w*)\b',
                         stripped, re.IGNORECASE | re.DOTALL)
        if not match:
            return sql, args
        verb, table = match.group(1).upper(), match.group(2)
        # Platform admin also writes through tenant tables (for example when
        # creating an owner from /users).  Inserts need a company id; admin
        # updates/deletes stay unscoped so support can act on any account.
        default_company = self.tenant_id
        if self.platform_admin:
            if 'INSERT' not in verb:
                return sql, args
            default_company = 1

        if table == 'company':
            if 'INSERT' in verb:
                # Company creation is a platform/signup operation; there is no
                # company_id column to add here.
                return sql, args
            # Replace the conventional id=1 with the real tenant id.
            new = re.sub(r'^\s*UPDATE\s+company\b', 'UPDATE main.company', text,
                         count=1, flags=re.IGNORECASE)
            where_pos = self._depth_find(new, 'where')
            if where_pos < 0:
                new = new.rstrip().rstrip(';') + ' WHERE id=?'
                new_args = args + (int(default_company),)
            elif re.search(r'\bid\s*=\s*1\b', new[where_pos:], re.IGNORECASE):
                new = (new[:where_pos] + re.sub(
                    r'\bid\s*=\s*1\b', 'id=?', new[where_pos:], count=1, flags=re.IGNORECASE))
                new_args = args + (int(default_company),)
            else:
                new_args = args
            return new, new_args

        if table not in TENANT_TABLES:
            return sql, args

        if verb.startswith('INSERT'):
            insert = re.match(
                r'^\s*INSERT\s+INTO\s+([A-Za-z_]\w*)\s*\(([^)]*)\)\s*VALUES',
                text, re.IGNORECASE | re.DOTALL)
            if not insert:
                raise RuntimeError('Unsupported tenant INSERT shape: refusing to write '
                                   'without a company_id')
            cols = [part.strip() for part in insert.group(2).split(',')]
            if any(col.strip('"`[]').lower() == 'company_id' for col in cols):
                new = re.sub(r'^\s*INSERT\s+INTO\s+' + re.escape(table) + r'\b',
                             'INSERT INTO main.' + table, text, count=1, flags=re.IGNORECASE)
                return new, args
            new = (text[:insert.start(1)] + 'main.' + table + text[insert.end(1):])
            # Insert company_id as the first column and first value.
            shift = len('main.')
            col_start, col_end = insert.start(2) + shift, insert.end(2) + shift
            new = (new[:col_start] + 'company_id, ' + insert.group(2) + new[col_end:])
            # The tenant value is the first positional argument, so the first
            # VALUES slot must hold its placeholder.
            new = re.sub(r'(?is)(\bVALUES\s*\()', r'\1?, ', new, count=1)
            return new, (int(default_company),) + args

        # UPDATE / DELETE: prefix the target table with main and add a
        # company_id predicate.  Wrap an existing WHERE in parentheses so an
        # OR expression cannot escape the tenant filter.
        new = (text[:match.start(2)] + 'main.' + table + text[match.end(2):])
        where_pos = self._depth_find(new, 'where')
        if where_pos < 0:
            new = new.rstrip().rstrip(';') + ' WHERE company_id=?'
            return new, args + (int(default_company),)
        new = new.rstrip().rstrip(';')
        # Keep any trailing clause (none in this codebase) intact.
        tail_positions = [p for p in (
            self._depth_find(new, 'order by', where_pos),
            self._depth_find(new, 'limit', where_pos),
            self._depth_find(new, 'returning', where_pos)) if p >= 0]
        tail_pos = min(tail_positions) if tail_positions else len(new)
        body = new[where_pos + len('where'):tail_pos]
        tail = new[tail_pos:]
        rebuilt = (new[:where_pos] + 'WHERE (' + body.strip() + ') AND company_id=?'
                   + (' ' + tail if tail else ''))
        return rebuilt, args + (int(default_company),)

    def _rewrite_tenant_many(self, sql, seq):
        if self.tenant_id is None or self.dialect != 'sqlite':
            return sql, seq
        rows = []
        new_sql = None
        for args in seq:
            sql2, args2 = self._rewrite_tenant_sql(sql, tuple(args or ()))
            new_sql = sql2
            rows.append(args2)
        return (new_sql if new_sql is not None else sql), rows


def connect():
    if DIALECT == 'mssql':
        import pyodbc  # noqa: F401  (optional dependency)
        raw = pyodbc.connect(MSSQL_DSN, autocommit=False)
        return Conn(raw, 'mssql')
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    return Conn(conn, 'sqlite')


# --------------------------------------------------------------------------- #
# query helpers
# --------------------------------------------------------------------------- #
def q(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, tuple(args or ())).fetchall()]


def one(conn, sql, args=()):
    r = conn.execute(sql, tuple(args or ())).fetchone()
    if not r:
        return None
    return dict(r)


def scalar(conn, sql, args=(), default=0):
    r = conn.execute(sql, tuple(args or ())).fetchone()
    if not r:
        return default
    val = list(dict(r).values())[0] if not isinstance(r, (list, tuple)) else r[0]
    return default if val is None else val


def x(conn, sql, args=()):
    cur = conn.execute(sql, tuple(args or ()))
    conn.commit()
    return cur.lastrowid


def ex(conn, sql, args=()):
    conn.execute(sql, tuple(args or ()))
    conn.commit()


def today():
    return time.strftime('%Y-%m-%d')


def now_ts():
    return time.time()


def add_period(date_str, period, k):
    """Shift an ISO date by k periods (day / week / month / year)."""
    try:
        y, m, d = [int(v) for v in (date_str or today()).split('-')[:3]]
    except Exception:
        y, m, d = [int(v) for v in today().split('-')]
    if period == 'day':
        t = time.mktime((y, m, d + k, 12, 0, 0, 0, 0, -1))
        return time.strftime('%Y-%m-%d', time.localtime(t))
    if period == 'week':
        return add_period(f'{y:04d}-{m:02d}-{d:02d}', 'day', 7 * k)
    if period == 'year':
        k *= 12
    total = (y * 12 + (m - 1)) + k
    y2, m2 = divmod(total, 12)
    m2 += 1
    # clamp day to month length
    lengths = [31, 29 if (y2 % 4 == 0 and (y2 % 100 != 0 or y2 % 400 == 0)) else 28,
               31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    d2 = min(d, lengths[m2 - 1])
    return f'{y2:04d}-{m2:02d}-{d2:02d}'


# --------------------------------------------------------------------------- #
# DDL generation / migration
# --------------------------------------------------------------------------- #
def _default_sql(kind, default):
    if kind in ('int',):
        return str(int(default or 0))
    if kind in ('real', 'ts'):
        return repr(float(default or 0))
    return "'" + str(default or '').replace("'", "''") + "'"


def _column_ddl(dialect, name, kind, default):
    typ = (KIND_MSSQL if dialect == 'mssql' else KIND_SQLITE)[kind]
    if dialect == 'mssql':
        return f'{name} {typ} NULL DEFAULT {_default_sql(kind, default)}'
    return f'{name} {typ} DEFAULT {_default_sql(kind, default)}'


def create_ddl(dialect):
    out = []
    for table, cols in TABLES.items():
        pk = 'BIGINT IDENTITY(1,1) PRIMARY KEY' if dialect == 'mssql' else 'INTEGER PRIMARY KEY'
        body = [f'id {pk}'] + [_column_ddl(dialect, c[0], c[1], c[2]) for c in cols]
        if dialect == 'mssql':
            out.append(f"IF OBJECT_ID('{table}', 'U') IS NULL CREATE TABLE {table}({', '.join(body)})")
        else:
            out.append(f"CREATE TABLE IF NOT EXISTS {table}({', '.join(body)})")
    return ';\n'.join(out) + ';'


def index_ddl(dialect, name, table, cols, uniq):
    col_sql = ', '.join(cols)
    if dialect == 'mssql':
        return (f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = '{name}') "
                f"CREATE {'UNIQUE ' if uniq else ''}INDEX {name} ON {table}({col_sql})")
    return f"CREATE {'UNIQUE ' if uniq else ''}INDEX IF NOT EXISTS {name} ON {table}({col_sql})"


def existing_columns(conn, table):
    if conn.dialect == 'mssql':
        rows = q(conn, 'SELECT COLUMN_NAME c FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME=?',
                 (table,))
        return {r['c'] for r in rows}
    return {r['name'] for r in q(conn, f'PRAGMA table_info({table})')}


def migrate(conn):
    """Add any column declared in TABLES but missing from an existing database."""
    added = []
    for table, cols in TABLES.items():
        have = existing_columns(conn, table)
        if not have:
            continue
        for name, kind, default in cols:
            if name in have:
                continue
            typ = (KIND_MSSQL if conn.dialect == 'mssql' else KIND_SQLITE)[kind]
            try:
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {typ} '
                             f'DEFAULT {_default_sql(kind, default)}')
                added.append(f'{table}.{name}')
            except Exception:
                pass  # column already there under a race, or backend limitation
    if added:
        conn.commit()
    return added


def backfill_tenancy(conn):
    """Put every pre-tenancy row into company 1 before tenant views are used."""
    changed = 0
    for table in sorted(TENANT_TABLES):
        if not existing_columns(conn, table):
            continue
        cur = conn.execute(f'UPDATE {table} SET company_id=1 WHERE company_id IS NULL OR company_id=0')
        changed += max(0, cur.rowcount or 0)
    # Child tables inherit the company of their parent when an old partial
    # migration left a zero behind.
    for child, parent_col, parent in (
        ('invoice_items', 'invoice_id', 'invoices'),
        ('doc_order_items', 'order_id', 'doc_orders'),
        ('transfer_items', 'transfer_id', 'transfers'),
        ('payslips', 'run_id', 'payroll_runs'),
        ('installments', 'plan_id', 'installment_plans'),
        ('journal_lines', 'journal_id', 'journals'),
        ('item_units', 'item_id', 'items'),
        ('item_batches', 'item_id', 'items'),
        ('stock_movements', 'item_id', 'items'),
    ):
        conn.execute(
            f'UPDATE {child} SET company_id=COALESCE((SELECT p.company_id FROM {parent} p '
            f'WHERE p.id={child}.{parent_col}), 1) '
            f'WHERE company_id IS NULL OR company_id=0')
    for row in q(conn, 'SELECT id FROM users'):
        if row['id']:
            conn.execute('UPDATE subscriptions SET company_id=COALESCE('
                         '(SELECT company_id FROM users WHERE id=subscriptions.user_id),1) '
                         'WHERE user_id=? AND (company_id IS NULL OR company_id=0)', (row['id'],))
    conn.execute('UPDATE company SET created_at=? WHERE (created_at IS NULL OR created_at=0)',
                 (time.time(),))
    conn.execute('UPDATE users SET email_verified=1, phone_verified=1 '
                 'WHERE is_admin=1')
    try:
        from security import normalise_phone
        for user in q(conn, 'SELECT id,email,phone,email_norm,phone_norm FROM users'):
            if not user.get('email_norm') and user.get('email'):
                conn.execute('UPDATE users SET email_norm=? WHERE id=?',
                             ((user['email'] or '').strip().lower(), user['id']))
            if not user.get('phone_norm') and user.get('phone'):
                conn.execute('UPDATE users SET phone_norm=? WHERE id=?',
                             (normalise_phone(user['phone']), user['id']))
    except Exception:
        pass
    for table in ('accounts_chart', 'price_tiers', 'stores', 'treasuries', 'job_roles',
                  'salary_packages', 'roles'):
        try:
            conn.execute(
                f'UPDATE {table} SET company_id=1 WHERE company_id IS NULL OR company_id=0')
        except Exception:
            pass
    conn.execute("UPDATE company SET currency='EGP' WHERE currency IS NULL OR currency=''")
    conn.commit()
    return changed


def lock_legacy_shared_accounts(conn):
    """One-time fail-closed migration for accounts created under the old
    one-shared-company model.

    Their books were mixed together; silently giving any one of them company 1
    would leak other people's data.  The platform administrator must review
    and re-onboard legitimate customers explicitly.  Keeping this one-time flag
    means a later restart never re-locks an account that has been reviewed.
    """
    if one(conn, "SELECT id FROM app_meta WHERE k='tenancy_lock_v5'"):
        return 0
    rows = q(conn, 'SELECT id,username FROM users WHERE is_admin=0 AND company_id=1 '
                   'AND active=1')
    for row in rows:
        conn.execute('UPDATE users SET active=0, legacy_shared=1 WHERE id=?', (row['id'],))
    conn.execute("INSERT INTO app_meta(k,v) VALUES('tenancy_lock_v5',?)",
                 (str(int(time.time())),))
    conn.commit()
    return len(rows)


def rekey_signup_guards(conn):
    """One-time v2 fingerprint re-key from stored request attributes.

    Old guards included the signed device cookie in their HMAC, so clearing the
    cookie produced a new fingerprint.  Recompute every existing row from the
    server-stored UA, language and /24 prefix so past trials still count.
    """
    if one(conn, "SELECT id FROM app_meta WHERE k='signup_fingerprint_v2'"):
        return
    try:
        from security import signup_fingerprint
    except Exception:
        return
    rows = q(conn, 'SELECT id, user_agent, accept_language, ip_prefix FROM signup_guards')
    for row in rows:
        fp = signup_fingerprint(row.get('user_agent') or '',
                               row.get('accept_language') or '',
                               row.get('ip_prefix') or '')
        conn.execute('UPDATE signup_guards SET fingerprint=? WHERE id=?',
                     (fp, row['id']))
    conn.execute("INSERT INTO app_meta(k,v) VALUES('signup_fingerprint_v2',?)",
                 (str(int(time.time())),))
    conn.commit()


# --------------------------------------------------------------------------- #
# seed
# --------------------------------------------------------------------------- #
CHART_SEED = [
    ('1000', 'الأصول', 'Assets', 0, 'asset', 1),
    ('1100', 'النقدية والبنوك', 'Cash & banks', 1, 'asset', 1),
    ('1110', 'الصندوق', 'Cash on hand', 2, 'asset', 0),
    ('1120', 'البنك', 'Bank', 2, 'asset', 0),
    ('1200', 'العملاء (مدينون)', 'Accounts receivable', 1, 'asset', 0),
    ('1300', 'المخزون', 'Inventory', 1, 'asset', 0),
    ('2000', 'الخصوم', 'Liabilities', 0, 'liability', 1),
    ('2100', 'الموردون (دائنون)', 'Accounts payable', 7, 'liability', 0),
    ('2200', 'ضريبة القيمة المضافة', 'VAT payable', 7, 'liability', 0),
    ('3000', 'حقوق الملكية', 'Equity', 0, 'equity', 1),
    ('3100', 'رأس المال', 'Capital', 10, 'equity', 0),
    ('3200', 'أرباح محتجزة', 'Retained earnings', 10, 'equity', 0),
    ('4000', 'الإيرادات', 'Revenue', 0, 'revenue', 1),
    ('4100', 'المبيعات', 'Sales', 13, 'revenue', 0),
    ('5000', 'المصروفات', 'Expenses', 0, 'expense', 1),
    ('5100', 'تكلفة البضاعة المباعة', 'Cost of goods sold', 15, 'expense', 0),
    ('5200', 'مصروفات عمومية', 'Operating expenses', 15, 'expense', 0),
    ('5300', 'التوالف', 'Damaged stock', 15, 'expense', 0),
]


INITIAL_ADMIN_FILE = os.path.join(BASE, 'ADMIN_PASSWORD.txt')
_announced = {'done': False}


def initial_admin_password():
    """Password for the very first administrator of a brand new database.

    Never a well-known default: use SANADEX_ADMIN_PASSWORD when you want to pin
    it (deployments, automation), otherwise a random password is generated and
    written to ADMIN_PASSWORD.txt next to the app.
    """
    env = os.environ.get('SANADEX_ADMIN_PASSWORD')
    if env:
        try:
            from security import password_problem
        except Exception:
            password_problem = lambda _value: ''
        if password_problem(env):
            raise RuntimeError('SANADEX_ADMIN_PASSWORD is too weak. Use at least 10 '
                               'characters with a letter and a digit, and not a common password.')
        return env, False
    import secrets
    while True:
        candidate = secrets.token_urlsafe(12)
        if any(ch.isdigit() for ch in candidate) and any(ch.isalpha() for ch in candidate):
            return candidate, True


def _announce_initial_password(password, generated):
    if _announced['done']:
        return
    _announced['done'] = True
    try:
        with open(INITIAL_ADMIN_FILE, 'w', encoding='utf-8') as handle:
            handle.write('Sanadex.wanis.online — first administrator password\n')
            handle.write(f'username: admin\npassword: {password}\n')
            handle.write('Sign in, then change it from Users and delete this file.\n')
        try:
            os.chmod(INITIAL_ADMIN_FILE, 0o600)
        except OSError:
            pass
    except OSError:
        pass
    print('')
    print('  ============================================================')
    print('   First administrator created for this database')
    print(f'   username: admin')
    print(f'   password: {password}')
    if generated:
        print(f'   (also written to {INITIAL_ADMIN_FILE})')
    print('   Change it right after signing in; delete the file afterwards.')
    print('  ============================================================')
    print('')


def _existing_backups():
    if not os.path.isdir(BACKUP_DIR):
        return []
    found = []
    for name in os.listdir(BACKUP_DIR):
        if not name.lower().endswith('.db'):
            continue
        path = os.path.join(BACKUP_DIR, name)
        try:
            if os.path.getsize(path) > 0:
                found.append((os.path.getmtime(path), path))
        except OSError:
            continue
    found.sort(reverse=True)
    return [path for _mtime, path in found]


def _sync_pinned_admin_password(conn):
    """Keep the admin password equal to SANADEX_ADMIN_PASSWORD when it is set.

    Hosting panels cannot always run a terminal, so this is the supported way to
    choose (and keep) the administrator password across deploys. While the
    variable is set it wins; remove it to change the password from the UI.
    """
    pinned = os.environ.get('SANADEX_ADMIN_PASSWORD')
    if not pinned or DIALECT != 'sqlite':
        return
    try:
        from security import password_problem
        if password_problem(pinned):
            raise RuntimeError('SANADEX_ADMIN_PASSWORD is too weak. Use at least 10 '
                               'characters with a letter and a digit, and not a common password.')
    except RuntimeError:
        raise
    from framework import check_password, hash_password
    admin = one(conn, "SELECT * FROM users WHERE username='admin'")
    if not admin:
        return
    if not check_password(pinned, admin['password']):
        conn.execute('UPDATE users SET password=?, active=1, is_admin=1 WHERE id=?',
                     (hash_password(pinned), admin['id']))
        conn.commit()
        print('  Admin password set from SANADEX_ADMIN_PASSWORD')
    else:
        print('  Admin password is pinned by SANADEX_ADMIN_PASSWORD '
              '(remove the variable to change it from the UI)')


ROLE_SEEDS = (
    # name, notes, is_owner, p_sell, p_buy, p_inv, p_treasury, p_reports,
    # p_settings, p_hr, p_acc, p_services, p_inst
    ('Owner', 'Full access to this company, including users and backups', 1,
     1, 1, 1, 1, 1, 1, 1, 1, 1, 1),
    ('Manager', 'Runs day-to-day operations', 0, 1, 1, 1, 1, 1, 0, 1, 1, 1, 1),
    ('Accountant', 'Ledger, tax and reports', 0, 0, 0, 0, 0, 1, 0, 0, 1, 0, 0),
    ('Cashier', 'Sales, receipts and customer payments', 0, 1, 0, 0, 1, 0, 0, 0, 0, 1, 1),
    ('Storekeeper', 'Purchases, items and stock', 0, 0, 1, 1, 0, 0, 0, 0, 0, 0, 0),
    ('Viewer', 'Read-only reports', 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0),
    ('Staff', 'Default operational role for legacy accounts', 0,
     1, 1, 1, 1, 1, 0, 1, 1, 1, 1),
)


def owner_role_id(conn, company_id=None):
    """Return the Owner role for a tenant, creating it when necessary."""
    where, args = "is_owner=1", []
    if company_id is not None:
        where += ' AND company_id=?'
        args.append(int(company_id))
    row = one(conn, f'SELECT id FROM roles WHERE {where} ORDER BY id LIMIT 1', tuple(args))
    if row:
        return row['id']
    seed = ROLE_SEEDS[0]
    cols = ('name', 'notes', 'is_system', 'is_owner', 'p_sell', 'p_buy', 'p_inv',
            'p_treasury', 'p_reports', 'p_settings', 'p_hr', 'p_acc', 'p_services', 'p_inst')
    values = (seed[0], seed[1], 1) + tuple(seed[2:])
    extra_cols = ', company_id' if company_id is not None else ''
    extra_marks = ', ?' if company_id is not None else ''
    extra_vals = (int(company_id),) if company_id is not None else ()
    cur = conn.execute(
        f'INSERT INTO roles({", ".join(cols)}{extra_cols}) '
        f'VALUES({",".join("?" * len(cols))}{extra_marks})', values + extra_vals)
    conn.commit()
    return cur.lastrowid


def default_role_id(conn, company_id=None):
    """Return (creating when needed) the built-in role for new accounts.

    Self-registered accounts get every operational permission but never the
    administrator flag, so the licence generator and user management stay
    owner-only. The role can still be edited from Roles afterwards.
    """
    where, args = "is_system=1 AND name='Staff'", []
    if company_id is not None:
        where += ' AND company_id=?'
        args.append(int(company_id))
    row = one(conn, f'SELECT id FROM roles WHERE {where} ORDER BY id', tuple(args))
    if row:
        rid = row['id']
    else:
        extra_cols = ', company_id' if company_id is not None else ''
        marks = ',?' if company_id is not None else ''
        vals = ('Staff', 'Default role for new accounts', 1,
                1, 1, 1, 1, 1, 0, 1, 1, 1, 1)
        if company_id is not None:
            vals += (int(company_id),)
        cur = conn.execute(
            'INSERT INTO roles(name,notes,is_system,p_sell,p_buy,p_inv,p_treasury,p_reports,'
            'p_settings,p_hr,p_acc,p_services,p_inst' + extra_cols + ') '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?' + marks + ')', vals)
        conn.commit()
        rid = cur.lastrowid
    return rid


def seed_company_defaults(conn, company_id):
    """Create the minimum chart, stores, treasuries and system roles for a tenant."""
    cid = int(company_id)
    def has(table):
        return bool(one(conn, f'SELECT id FROM {table} WHERE company_id=? LIMIT 1', (cid,)))

    if not has('accounts_chart'):
        id_map = {}
        for index, (code, name, name_en, old_parent, atype, is_group) in enumerate(CHART_SEED, 1):
            parent = id_map.get(old_parent, 0)
            cur = conn.execute(
                'INSERT INTO accounts_chart(company_id,code,name,name_en,parent_id,atype,is_group) '
                'VALUES(?,?,?,?,?,?,?)',
                (cid, code, name, name_en, parent, atype, is_group))
            id_map[index] = cur.lastrowid
    if not has('price_tiers'):
        for name, pct in (('Retail', 0), ('Semi wholesale', 5), ('Wholesale', 10)):
            conn.execute('INSERT INTO price_tiers(company_id,name,percent) VALUES(?,?,?)',
                         (cid, name, pct))
    if not has('stores'):
        conn.execute("INSERT INTO stores(company_id,name,location,active) "
                     "VALUES(?, 'Main store','',1)", (cid,))
    if not has('treasuries'):
        conn.execute("INSERT INTO treasuries(company_id,name,ttype,balance,active) "
                     "VALUES(?, 'Main cash','cash',0,1)", (cid,))
    if not has('job_roles'):
        conn.execute('INSERT INTO job_roles(company_id,name) VALUES(?,?)', (cid, 'Staff'))
    if not has('salary_packages'):
        conn.execute('INSERT INTO salary_packages(company_id,name,basic,notes) '
                     "VALUES(?, 'Standard package',0,'')", (cid,))
    existing = {row['name'] for row in q(conn, 'SELECT name FROM roles WHERE company_id=?', (cid,))}
    for seed in ROLE_SEEDS:
        if seed[0] in existing:
            continue
        conn.execute(
            'INSERT INTO roles(company_id,name,notes,is_system,is_owner,p_sell,p_buy,p_inv,'
            'p_treasury,p_reports,p_settings,p_hr,p_acc,p_services,p_inst) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (cid, seed[0], seed[1], 1, seed[2]) + tuple(seed[3:]))
    if not one(conn, "SELECT id FROM roles WHERE company_id=? AND is_owner=1", (cid,)):
        owner_role_id(conn, cid)
    conn.commit()


def create_company(conn, name='', owner_user_id=0, currency='EGP', tax_percent=14,
                   lang='en'):
    """Create an empty tenant company and its standard bookkeeping skeleton."""
    now = time.time()
    cur = conn.execute(
        'INSERT INTO company(name,platform,status,currency,tax_percent,lang,owner_user_id,'
        'created_at) VALUES(?,?,?,?,?,?,?,?)',
        ((name or 'Company')[:180], 0, 'pending', (currency or 'EGP')[:12],
         float(tax_percent or 14), 'ar' if lang == 'ar' else 'en',
         int(owner_user_id or 0), now))
    cid = cur.lastrowid
    seed_company_defaults(conn, cid)
    if owner_user_id:
        conn.execute('UPDATE company SET owner_user_id=? WHERE id=?',
                     (int(owner_user_id), cid))
    conn.commit()
    return cid


def seed(conn):
    """Insert sensible defaults for a brand new database (idempotent)."""
    from framework import hash_password
    if not one(conn, 'SELECT id FROM company WHERE id=1'):
        conn.execute("INSERT INTO company(id,name,platform,status,currency,lang) "
                     "VALUES(1,'Sanadex Platform',1,'active','EGP','ar')")
    conn.execute("UPDATE company SET platform=1, status='active' WHERE id=1")
    conn.execute("UPDATE company SET name='Sanadex Platform' WHERE id=1 AND (name IS NULL OR name='')")
    conn.execute("UPDATE company SET currency='EGP' WHERE (currency IS NULL OR currency='')")
    if not one(conn, 'SELECT id FROM users LIMIT 1'):
        password, generated = initial_admin_password()
        conn.execute('INSERT INTO users(username,password,full_name,is_admin,active,created_at,'
                     'company_id,email_verified,phone_verified) VALUES(?,?,?,?,?,?,?,?,?)',
                     ('admin', hash_password(password), 'Administrator', 1, 1, time.time(),
                      1, 1, 1))
        _announce_initial_password(password, generated)
    admin = one(conn, "SELECT id FROM users WHERE username='admin'")
    if admin and not one(conn, 'SELECT id FROM users WHERE company_id=1 AND id=?', (admin['id'],)):
        conn.execute('UPDATE users SET company_id=1 WHERE id=?', (admin['id'],))
    seed_company_defaults(conn, 1)
    conn.execute("UPDATE company SET owner_user_id=COALESCE(NULLIF(owner_user_id,0),"
                 "(SELECT id FROM users WHERE is_admin=1 ORDER BY id LIMIT 1)) WHERE id=1")
    if not one(conn, 'SELECT id FROM app_meta WHERE k=?', ('schema_version',)):
        conn.execute('INSERT INTO app_meta(k,v) VALUES(?,?)',
                     ('schema_version', str(SCHEMA_VERSION)))
    else:
        conn.execute("UPDATE app_meta SET v=? WHERE k='schema_version'", (str(SCHEMA_VERSION),))
    if not one(conn, 'SELECT id FROM app_meta WHERE k=?', ('installed_at',)):
        conn.execute('INSERT INTO app_meta(k,v) VALUES(?,?)', ('installed_at', str(time.time())))
    if not one(conn, 'SELECT id FROM app_meta WHERE k=?', ('allow_signup',)):
        conn.execute("INSERT INTO app_meta(k,v) VALUES('allow_signup','0')")
    conn.commit()


def _adopt_legacy_database():
    """First run after the rebrand: keep the user's existing data.

    The old file is renamed afterwards, so replacing the application folder can
    never silently import the stale (often empty) database again — which used to
    recreate the default administrator after every deploy.
    """
    if DIALECT != 'sqlite':
        return False
    if os.path.exists(DB_PATH):
        # The live database is already established: retire the legacy file so a
        # later redeploy that replaces the folder can never re-import it (which
        # used to recreate the default administrator after every deploy).
        if os.path.exists(LEGACY_DB):
            try:
                os.replace(LEGACY_DB, LEGACY_DB + '.migrated')
                print(f'  Legacy database retired -> {os.path.basename(LEGACY_DB)}.migrated')
            except OSError:
                pass
        return False
    if not os.path.exists(LEGACY_DB):
        return False
    if _existing_backups():
        return False
    try:
        shutil.copy2(LEGACY_DB, DB_PATH)
        for suffix in ('', '-journal', '-wal', '-shm'):
            source = LEGACY_DB + suffix
            if os.path.exists(source):
                try:
                    os.replace(source, source + '.migrated')
                except OSError:
                    pass
        print(f'  Adopted legacy database {os.path.basename(LEGACY_DB)} -> {os.path.basename(DB_PATH)}')
        return True
    except OSError:
        return False


def init_db():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    if DIALECT == 'sqlite' and not os.path.exists(DB_PATH) \
            and os.environ.get('SANADEX_FRESH') != '1':
        backups = _existing_backups()
        if backups:
            raise RuntimeError(
                'The database file was not found: ' + DB_PATH + '\n'
                f'But {len(backups)} backup(s) exist in {BACKUP_DIR}.\n'
                'Refusing to start with an empty database, because that would reset your '
                'administrator password and hide all data.\n'
                'Restore one of them first:\n'
                f'    python manage.py restore "{backups[0]}"\n'
                'or, only if you really want an empty installation:\n'
                '    set SANADEX_FRESH=1   (then start the app once)')
    _adopt_legacy_database()
    conn = connect()
    try:
        conn.executescript(create_ddl(conn.dialect))
        conn.commit()
        for name, table, cols, uniq in INDEXES:
            try:
                conn.execute(index_ddl(conn.dialect, name, table, cols, uniq))
                conn.commit()
            except Exception:
                conn.rollback()
        migrate(conn)
        backfill_tenancy(conn)
        seed(conn)
        rekey_signup_guards(conn)
        lock_legacy_shared_accounts(conn)
        _sync_pinned_admin_password(conn)
    finally:
        conn.close()
    try:
        import accounting
        accounting.backfill_all()
    except Exception as exc:
        print(f'  Ledger backfill skipped: {exc}')
    return True


# --------------------------------------------------------------------------- #
# backups
# --------------------------------------------------------------------------- #
def backup_files():
    if not os.path.isdir(BACKUP_DIR):
        return []
    rows = []
    for name in os.listdir(BACKUP_DIR):
        if not name.lower().endswith('.db'):
            continue
        path = os.path.join(BACKUP_DIR, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        rows.append({'name': name, 'size': st.st_size, 'mtime': st.st_mtime})
    rows.sort(key=lambda r: r['mtime'], reverse=True)
    return rows


TENANT_EXPORT_EXCLUDE = {
    'user_sessions', 'trial_claims', 'signup_guards', 'email_verifications',
    'password_resets', 'phone_verifications', 'user_recovery_codes', 'rate_events',
}
TENANT_SECRET_COLUMNS = {
    'company': {'gdrive_client_secret', 'gdrive_refresh_token', 'telegram_token'},
    'users': {'password', 'totp_secret', 'signup_fingerprint', 'signup_ip'},
}


def export_tenant(company_id):
    """Return (filename, zip bytes) containing only one tenant's business data.

    This is deliberately not a copy of the raw SQLite file: that file contains
    every company, plus password hashes and provider secrets.  Owners get a
    portable, redacted export instead.  A platform administrator can still
    take a full encrypted/offline SQLite backup.
    """
    cid = int(company_id or 0)
    conn = connect()
    company = one(conn, 'SELECT * FROM company WHERE id=?', (cid,)) or {}
    if not company or company.get('platform'):
        conn.close()
        raise ValueError('not a tenant company')
    tables = {}
    for table in sorted(TENANT_TABLES):
        if table in TENANT_EXPORT_EXCLUDE or table == 'company':
            continue
        try:
            rows = q(conn, f'SELECT * FROM {table} WHERE company_id=?', (cid,))
        except Exception:
            rows = []
        for column in TENANT_SECRET_COLUMNS.get(table, set()):
            for row in rows:
                row[column] = ''
        tables[table] = rows
    conn.close()
    company_row = dict(company)
    for column in TENANT_SECRET_COLUMNS['company']:
        company_row[column] = ''
    payload = {
        'format': 'sanadex-tenant-backup',
        'schema': SCHEMA_VERSION,
        'exported_at': time.time(),
        'company': company_row,
        'tables': tables,
    }
    stamp = time.strftime('%Y%m%d-%H%M%S')
    name = f'sanadex-company-{cid}-{stamp}.zip'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('manifest.json', json.dumps(
            {'format': payload['format'], 'schema': SCHEMA_VERSION,
             'exported_at': payload['exported_at'], 'company_id': cid,
             'tables': {table: len(rows) for table, rows in tables.items()}},
            ensure_ascii=False, indent=2))
        archive.writestr('data.json', json.dumps(payload, ensure_ascii=False, indent=1))
    return name, buffer.getvalue()


def backup_now(upload_to_drive=False):
    """Create a consistent backup. Returns dict with path/name/bytes/drive info."""
    init_db()
    ts = time.strftime('%Y%m%d-%H%M%S')
    name = f'sanadex-backup-{ts}.db'
    dest = os.path.join(BACKUP_DIR, name)
    if DIALECT == 'sqlite':
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(dest)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
    else:
        raise RuntimeError('Automatic file backup is only supported for the SQLite engine. '
                           'Use SQL Server maintenance plans for the mssql engine.')
    conn = connect()
    try:
        ex(conn, 'UPDATE company SET last_backup=? WHERE id=1', (time.time(),))
    finally:
        conn.close()
    # prune
    files = backup_files()
    for old in files[KEEP_BACKUPS:]:
        try:
            os.remove(os.path.join(BACKUP_DIR, old['name']))
        except OSError:
            pass
    result = {'name': name, 'path': dest, 'bytes': os.path.getsize(dest), 'drive': None}
    if upload_to_drive:
        try:
            import gdrive
            result['drive'] = gdrive.upload(dest, name)
        except Exception as exc:  # pragma: no cover - network dependent
            result['drive'] = {'ok': False, 'error': str(exc)}
    return result


def maybe_auto_backup(conn):
    """Run the 24h (configurable) automatic backup when it is due."""
    try:
        comp = one(conn, 'SELECT auto_backup, backup_hours, last_backup, gdrive_enabled FROM company WHERE id=1') or {}
    except Exception:
        return None
    if not comp.get('auto_backup'):
        return None
    hours = comp.get('backup_hours') or 24
    if time.time() - (comp.get('last_backup') or 0) < hours * 3600:
        return None
    try:
        return backup_now(upload_to_drive=bool(comp.get('gdrive_enabled')))
    except Exception:
        return None


def restore_backup(path):
    """Restore a validated backup into the live database.

    Uses SQLite's own backup API instead of copying files: it rewrites every
    page through the engine, so a pending WAL cannot shadow the restored data
    (file-level copies + left-over -wal files are the classic way to "restore"
    and still see the old rows on Windows).
    """
    if DIALECT != 'sqlite':
        raise RuntimeError('Restore is only supported for the SQLite engine.')
    if os.path.abspath(path) == os.path.abspath(DB_PATH):
        return True
    source = sqlite3.connect(path)
    try:
        source.execute('SELECT id FROM company LIMIT 1').fetchone()
        destination = sqlite3.connect(DB_PATH, timeout=20)
        try:
            source.backup(destination)
            try:
                destination.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            except Exception:
                pass
            destination.commit()
        finally:
            destination.close()
    finally:
        source.close()
    verify = sqlite3.connect(DB_PATH, timeout=20)
    try:
        verify.execute('SELECT id FROM company LIMIT 1').fetchone()
    finally:
        verify.close()
    return True
