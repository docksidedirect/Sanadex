# -*- coding: utf-8 -*-
import io
import os
import re
import sys
import urllib.parse
import time
from email import policy
from email.parser import BytesParser

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
TEST_DB = os.path.join(BASE, 'test-security.db')
for suffix in ('', '-wal', '-shm'):
    try:
        os.remove(TEST_DB + suffix)
    except OSError:
        pass
MAIL_DIR = os.path.join(BASE, 'test-security-mail')
import shutil
shutil.rmtree(MAIL_DIR, ignore_errors=True)
os.environ.update({
    'SANADEX_DB_PATH': TEST_DB,
    'SANADEX_BACKUP_DIR': os.path.join(BASE, 'test-security-backups'),
    'SANADEX_UPLOAD_DIR': os.path.join(BASE, 'test-security-uploads'),
    'SANADEX_MAIL_DIR': MAIL_DIR,
    'SANADEX_SECRET': 'test-secret-not-production-1234567890',
    'SANADEX_LICENSE_SECRET': 'test-license-not-production-1234567890',
    'SANADEX_ADMIN_PASSWORD': 'AdminTest12345',
    'SANADEX_FRESH': '1',
    'SANADEX_MAIL_DEBUG': '1',
    'SANADEX_TURNSTILE_SITE_KEY': 'test-site',
    'SANADEX_TURNSTILE_SECRET_KEY': 'test-secret',
    'SANADEX_PUBLIC_URL': '',
})
import app
import db
import security
security.verify_turnstile = lambda token, remote_ip='': token == 'ok'
db.init_db()
_conn = db.connect()
_conn.execute("UPDATE app_meta SET v='1' WHERE k='allow_signup'")
_conn.commit()
_conn.close()

PASSED = []
FAILED = []
def check(name, cond, extra=''):
    (PASSED if cond else FAILED).append(name)
    print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else ' :: ' + str(extra)[:800]))

class Client:
    def __init__(self, ua='SecurityTest/1.0', ip='127.0.0.1'):
        self.cookie = ''
        self.csrf = ''
        self.ua = ua
        self.ip = ip
    def request(self, path, method='GET', data=None):
        body = urllib.parse.urlencode(data or {}, doseq=True).encode() if data is not None else b''
        environ = {
            'REQUEST_METHOD': method, 'PATH_INFO': path.split('?')[0],
            'QUERY_STRING': path.split('?')[1] if '?' in path else '',
            'wsgi.input': io.BytesIO(body), 'CONTENT_LENGTH': str(len(body)),
            'CONTENT_TYPE': 'application/x-www-form-urlencoded', 'HTTP_COOKIE': self.cookie,
            'REMOTE_ADDR': self.ip, 'HTTP_HOST': 'localhost:8000',
            'HTTP_USER_AGENT': self.ua, 'HTTP_ACCEPT_LANGUAGE': 'en-US,en;q=0.9',
        }
        box = {}
        def start_response(status, headers):
            box['status'] = status; box['headers'] = headers
        payload = b''.join(app.application(environ, start_response))
        for h, v in box['headers']:
            if h.lower() == 'set-cookie':
                part = v.split(';')[0]
                if '=' in part:
                    k, val = part.split('=', 1)
                    jar = dict(p.split('=', 1) for p in self.cookie.split('; ') if '=' in p)
                    jar[k] = val
                    self.cookie = '; '.join(f'{a}={b}' for a, b in jar.items())
        text = payload.decode('utf-8', 'replace')
        for m in re.findall(r'name="csrf_token" value="([^"]+)"', text):
            self.csrf = m
        for m in re.findall(r'name="csrf-token" content="([^"]+)"', text):
            self.csrf = m
        box['text'] = text
        return box['status'], dict(box['headers']), text
    def get(self, path):
        return self.request(path)
    def post(self, path, data=None):
        data = dict(data or {})
        data['csrf_token'] = self.csrf
        return self.request(path, 'POST', data)
    def cookie_value(self, name):
        for part in self.cookie.split('; '):
            if part.startswith(name + '='):
                return part
        return ''

def link_for(email, kind='verify-email'):
    if not os.path.isdir(MAIL_DIR):
        return ''
    for f in sorted((os.path.join(MAIL_DIR, n) for n in os.listdir(MAIL_DIR)), key=os.path.getmtime):
        message = BytesParser(policy=policy.default).parsebytes(open(f, 'rb').read())
        text = message.get_body(preferencelist=('plain',)).get_content()
        if email not in (message.get('To') or '') and email not in text:
            continue
        m = re.search(r'https?://[^\s]+/' + kind + r'/([A-Za-z0-9_\-]+)', text)
        if m:
            return m.group(1)
    return ''

# Admin
admin = Client('Admin/1.0', '127.0.0.1')
admin.get('/login')
s, h, b = admin.post('/login', {'username': 'admin', 'password': 'AdminTest12345'})
check('admin login', s.startswith('302'), s)
admin.get('/')

def signup(client, username, email, phone, password='StrongPass123', plan='trial'):
    client.get('/signup')
    return client.post('/signup', {
        'full_name': username.title(), 'username': username, 'phone': phone, 'email': email,
        'password': password, 'password2': password, 'plan': plan,
        'cf-turnstile-response': 'ok', 'website': ''})

TOTP_SECRETS = {}

def enroll_2fa(client, username, password):
    """Complete the forced first-login 2FA enrollment through the real UI."""
    client.get('/security')
    s, h, b = client.post('/security', {'action': 'start', 'current_password': password})
    client.get('/security')
    s, h, b = client.get('/security')
    m = re.search(r'<div class="totp-secret"[^>]*>([^<]+)</div>', b)
    setup = m.group(1).strip() if m else ''
    if not setup:
        return False
    s, h, b = client.post('/security', {'action': 'confirm',
                                       'totp_code': security.totp_at(setup)})
    TOTP_SECRETS[username] = setup
    return s.startswith('302')

# Owner 1
c1 = Client('OwnerOne/1.0', '127.0.0.1')
s, h, b = signup(c1, 'ownerone', 'owner1@example.com', '01011111111')
check('owner1 signup', s.startswith('302'), (s, b[:300]))
token1 = link_for('owner1@example.com')
sv, hv, bv = c1.get('/verify-email/' + token1)
c1.get('/login')
s, h, b = c1.post('/login', {'username': 'ownerone', 'password': 'StrongPass123'})
check('owner1 login', s.startswith('302'), (s, b[:200]))
c1.get('/')
s, h, b = c1.get('/items')
check('new owner is forced to enroll 2FA',
      s.startswith('302') and '/security' in h.get('Location', ''), (s, h.get('Location')))
check('owner1 2FA enrollment succeeds', enroll_2fa(c1, 'ownerone', 'StrongPass123'))
conn = db.connect()
enabled1 = db.scalar(conn, "SELECT totp_enabled FROM users WHERE username='ownerone'")
require1 = db.scalar(conn, "SELECT require_2fa FROM users WHERE username='ownerone'")
conn.close()
check('owner1 is enrolled and flagged as 2FA-required',
      int(enabled1 or 0) == 1 and int(require1 or 0) == 1, (enabled1, require1))

# Owner 2
c2 = Client('OwnerTwo/1.0', '127.0.0.2')
s, h, b = signup(c2, 'ownertwo', 'owner2@example.com', '01022222222')
check('owner2 signup', s.startswith('302'), (s, b[:300]))
token2 = link_for('owner2@example.com')
c2.get('/verify-email/' + token2)
c2.get('/login')
s, h, b = c2.post('/login', {'username': 'ownertwo', 'password': 'StrongPass123'})
check('owner2 login', s.startswith('302'), (s, b[:200]))
c2.get('/')
s, h, b = c2.get('/items')
check('second new owner is also forced to enroll 2FA',
      s.startswith('302') and '/security' in h.get('Location', ''), (s, h.get('Location')))
check('owner2 2FA enrollment succeeds', enroll_2fa(c2, 'ownertwo', 'StrongPass123'))

# weak password
c3 = Client('Weak/1.0', '127.0.0.3')
s, h, b = signup(c3, 'weakprobe', 'weak@example.com', '01033333333', password='123456')
conn = db.connect()
weak = db.scalar(conn, "SELECT COUNT(*) FROM users WHERE username='weakprobe'")
conn.close()
check('weak signup rejected', weak == 0 and not s.startswith('302'), (s, weak))
# duplicate email
c4 = Client('DupEmail/1.0', '127.0.0.4')
s, h, b = signup(c4, 'dupprobe', 'owner1@example.com', '01044444444')
conn = db.connect(); dup = db.scalar(conn, "SELECT COUNT(*) FROM users WHERE username='dupprobe'"); conn.close()
check('duplicate email rejected', dup == 0 and not s.startswith('302'), (s, dup))
# duplicate phone
c5 = Client('DupPhone/1.0', '127.0.0.5')
s, h, b = signup(c5, 'dupphone', 'dupphone@example.com', '01011111111')
conn = db.connect(); dup = db.scalar(conn, "SELECT COUNT(*) FROM users WHERE username='dupphone'"); conn.close()
check('duplicate phone rejected', dup == 0 and not s.startswith('302'), (s, dup))
# same device after verified trial, with the device cookie cleared
cdev = Client('OwnerOne/1.0', '127.0.0.1')
s, h, b = signup(cdev, 'deviceprobe', 'device@example.com', '01055555555')
conn = db.connect(); dup = db.scalar(conn, "SELECT COUNT(*) FROM users WHERE username='deviceprobe'"); conn.close()
check('cookie-cleared device trial blocked', dup == 0 and not s.startswith('302'), (s, dup))
check('refused trial shows the required message',
      'A free trial has already been used from this device' in b or
      'تم استخدام التجربة المجانية من هذا الجهاز بالفعل' in b, b[:400])
conn = db.connect()
refused = db.one(conn, "SELECT * FROM signup_guards WHERE reason='trial_already_used' "
                       "ORDER BY id DESC LIMIT 1")
conn.close()
check('refused trial attempt is recorded with fingerprint and reason',
      refused and refused['fingerprint'] and refused['reason'] == 'trial_already_used' and
      refused['user_id'] == 0, refused)

# Owner1 creates cashier
conn = db.connect()
owner1 = db.one(conn, "SELECT * FROM users WHERE username='ownerone'")
cashier_role = db.one(conn, "SELECT id FROM roles WHERE company_id=? AND name='Cashier'", (owner1['company_id'],))
owner2 = db.one(conn, "SELECT * FROM users WHERE username='ownertwo'")
conn.close()
c1.get('/users/new')
s, h, b = c1.post('/users/new', {
    'username': 'cashier1', 'password': 'CashierPass123', 'full_name': 'Cashier One',
    'phone': '01066666666', 'email': 'cashier1@example.com',
    'role_id': str(cashier_role['id']) if cashier_role else '',
    'treasury_id': '', 'store_id': '', 'lang': 'en', 'active': 'on', 'notes': ''})
check('owner creates cashier', s.startswith('302'), (s, b[:400]))
conn = db.connect()
cashier = db.one(conn, "SELECT * FROM users WHERE username='cashier1'")
check('cashier belongs to owner company', cashier and cashier['company_id'] == owner1['company_id'], cashier)
conn.close()

# Cashier login → forced password change
cash = Client('Cashier/1.0', '127.0.0.6')
cash.get('/login')
s, h, b = cash.post('/login', {'username': 'cashier1', 'password': 'CashierPass123'})
check('cashier first login redirects profile', s.startswith('302') and 'profile' in h.get('Location', ''), (s, h.get('Location')))
cash.get('/profile')
s, h, b = cash.post('/profile', {'full_name': 'Cashier One', 'lang': 'en',
                                 'current_password': 'CashierPass123',
                                 'new_password': 'CashierNew123'})
check('cashier password changed', s.startswith('302'), (s, b[:200]))
s, h, b = cash.get('/invoices/sale')
check('new staff is forced to enroll 2FA',
      s.startswith('302') and '/security' in h.get('Location', ''), (s, h.get('Location')))
check('cashier 2FA enrollment succeeds', enroll_2fa(cash, 'cashier1', 'CashierNew123'))
s, h, b = cash.get('/invoices/sale')
check('cashier can view sales', s.startswith('200'), s)
s, h, b = cash.get('/users')
check('cashier cannot open users', s.startswith('403'), s)

# Owner sidebar rights
c1.get('/users')
s, h, b = c1.get('/backup')
check('owner opens backup', s.startswith('200') and 'Download company backup' not in b, s)
s, h, b = c1.get('/license')
check('owner blocked from platform license', s.startswith('403'), s)
s, h, b = c1.get('/audit')
check('owner opens audit log', s.startswith('200'), s)
s, h, b = c1.get('/backup/now')  # GET should 404/method; but POST below matters
s, h, b = c1.post('/backup/now')
check('owner cannot run full backup', s.startswith('403'), s)

# CSRF
c1.get('/customers/new')
s, h, b = c1.request('/customers/new', 'POST', data={
    'name': 'No CSRF', 'phone': '', 'email': '', 'address': '', 'tax_number': '',
    'tier_id': '', 'credit_limit': '0', 'opening_balance': '0', 'active': '1', 'notes': ''})
check('POST without CSRF -> 419', s.startswith('419'), s)

# Phone gate
conn = db.connect()
before = db.scalar(conn, "SELECT COUNT(*) FROM invoices WHERE company_id=?", (owner1['company_id'],))
conn.close()
c1.get('/invoice/sale/new')
s, h, b = c1.post('/invoice/sale/new', {
    'party_id': '', 'store_id': '', 'treasury_id': '', 'idate': db.today(),
    'discount': '0', 'paid': '0', 'notes': '', 'ref': '', 'item_id': [''],
    'unit_id': [''], 'qty': [''], 'price': ['']})
check('unverified phone blocks invoice save', s.startswith('302') and '/phone/verify' in h.get('Location', ''), (s, h.get('Location')))
# Admin verifies phone manually
admin.get('/license')
s, h, b = admin.post('/license/user', {'uid': str(owner1['id']), 'action': 'verify_phone'})
check('admin manual phone verify', s.startswith('302'), (s, b[:200]))
conn = db.connect()
company_verified = db.scalar(conn, "SELECT phone_verified FROM company WHERE id=?", (owner1['company_id'],))
conn.close()
check('company phone marked verified', int(company_verified or 0) == 1, company_verified)

# 2FA login challenge for an already-enrolled new owner
secret = TOTP_SECRETS['ownerone']
old_cookie = c1.cookie
c1.post('/logout')
c1.get('/login')
s, h, b = c1.post('/login', {'username': 'ownerone', 'password': 'StrongPass123'})
check('2FA challenge shown', s.startswith('200') and 'totp_code' in b and 'stage' in b, (s, b[:200]))
c1.get('/login')
s, h, b = c1.post('/login', {'stage': '2fa', 'username': 'ownerone',
                             'totp_code': security.totp_at(secret)})
check('2FA login succeeds', s.startswith('302'), (s, b[:200]))
c1.get('/')
# old logged-out session replay is refused
replay = Client('OwnerOne/1.0', '127.0.0.1')
replay.cookie = old_cookie
s, h, b = replay.get('/')
check('logged-out cookie replay refused', s.startswith('302') and 'login' in h.get('Location', ''), (s, h.get('Location')))

# Password reset for cashier
cash.post('/logout')
cash2 = Client('Cashier/1.0', '127.0.0.7')
cash2.get('/forgot-password')
s, h, b = cash2.post('/forgot-password', {'email': 'cashier1@example.com'})
check('forgot password accepted', s.startswith('302'), s)
reset_token = link_for('cashier1@example.com', 'reset-password')
check('reset mail found', bool(reset_token), reset_token)
cash2.get('/reset-password/' + reset_token)
s, h, b = cash2.post('/reset-password/' + reset_token, {
    'password': 'CashierReset123', 'password2': 'CashierReset123'})
check('password reset saves', s.startswith('302'), (s, b[:200]))
cash2.get('/login')
s, h, b = cash2.post('/login', {'username': 'cashier1', 'password': 'CashierReset123'})
check('cashier password reset still requires 2FA',
      s.startswith('200') and 'totp_code' in b and 'stage' in b, (s, b[:200]))
cash2.get('/login')
s, h, b = cash2.post('/login', {'stage': '2fa', 'username': 'cashier1',
                               'totp_code': security.totp_at(TOTP_SECRETS['cashier1'])})
check('cashier completes 2FA after password reset', s.startswith('302'), (s, b[:200]))

# Admin deletes owner2 and company/data
admin.get('/license')
s, h, b = admin.post('/license/user', {'uid': str(owner2['id']), 'action': 'delete', 'confirm': '1'})
check('admin deletes tenant account', s.startswith('302'), (s, b[:200]))
conn = db.connect()
gone_user = db.scalar(conn, 'SELECT COUNT(*) FROM users WHERE id=?', (owner2['id'],))
gone_company = db.scalar(conn, 'SELECT COUNT(*) FROM company WHERE id=?', (owner2['company_id'],))
gone_customer = db.scalar(conn, 'SELECT COUNT(*) FROM customers WHERE company_id=?', (owner2['company_id'],))
conn.close()
check('deleted user/company/data gone', gone_user == 0 and gone_company == 0 and gone_customer == 0,
      (gone_user, gone_company, gone_customer))

# Manual onboarding works while self sign-up is closed
admin.get('/license')
s, h, b = admin.post('/license/tenant', {
    'company_name': 'Manual Co', 'full_name': 'Manual Owner', 'username': 'manualowner',
    'email': 'manual@example.com', 'phone': '01077777777', 'password': 'ManualPass123'})
conn = db.connect()
manual = db.one(conn, "SELECT * FROM users WHERE username='manualowner'")
manual_company = db.one(conn, 'SELECT * FROM company WHERE id=?', (manual['company_id'],)) if manual else None
conn.close()
check('platform admin can onboard a tenant manually',
      s.startswith('302') and manual and manual['active'] == 1 and
      manual['email_verified'] == 1 and manual['require_2fa'] == 1 and manual_company and
      manual_company['owner_user_id'] == manual['id'],
      (s, manual, manual_company))

# Deleting a tenant from the Users page must purge its company and claims
manual_company_id = manual_company['id'] if manual_company else 0
admin.get('/users')
s, h, b = admin.post(f"/users/{manual['id']}/delete")
conn = db.connect()
manual_user_gone = db.scalar(conn, 'SELECT COUNT(*) FROM users WHERE id=?', (manual['id'],))
manual_company_gone = db.scalar(conn, 'SELECT COUNT(*) FROM company WHERE id=?',
                                (manual_company_id,))
manual_claims_gone = db.scalar(conn, 'SELECT COUNT(*) FROM trial_claims WHERE user_id=?',
                               (manual['id'],))
conn.close()
check('Users-page delete purges owner company and claims',
      s.startswith('302') and manual_user_gone == 0 and manual_company_gone == 0 and
      manual_claims_gone == 0,
      (s, manual_user_gone, manual_company_gone, manual_claims_gone))

# A claim whose user no longer exists is an orphan and is released before sign-up
conn = db.connect()
orphan_id = db.x(conn, 'INSERT INTO trial_claims(company_id,user_id,kind,value_hash,'
                       'verified_at,created_at) VALUES(?,?,?,?,?,?)',
                 (1, 999999, 'email', 'orphan-test-hash', 0, time.time()))
conn.close()
import accounts  # noqa: E402
conn = db.connect()
accounts.release_orphan_claims(conn)
conn.close()
conn = db.connect()
orphan_gone = db.scalar(conn, 'SELECT COUNT(*) FROM trial_claims WHERE id=?', (orphan_id,))
conn.close()
check('deleted-user claims are released as orphans', orphan_gone == 0, orphan_gone)

# Existing guard rows are re-keyed from stored UA, language and /24 prefix
conn = db.connect()
conn.execute("DELETE FROM app_meta WHERE k='signup_fingerprint_v2'")
legacy_guard_id = db.x(
    conn, 'INSERT INTO signup_guards(company_id,user_id,fingerprint,device_id,ip,'
          'ip_prefix,user_agent,accept_language,created_at,reason) '
          'VALUES(?,?,?,?,?,?,?,?,?,?)',
    (0, 0, 'legacy-cookie-dependent-hash', 'old-cookie-device',
     '203.0.113.10', '203.0.113.0/24', 'OldBrowser/1.0', 'en-GB', time.time(), 'legacy'))
conn.close()
conn = db.connect()
db.rekey_signup_guards(conn)
rekeyed = db.one(conn, 'SELECT * FROM signup_guards WHERE id=?', (legacy_guard_id,))
conn.close()
check('legacy signup guard fingerprint is re-keyed without the cookie',
      rekeyed and rekeyed['fingerprint'] ==
      security.signup_fingerprint('OldBrowser/1.0', 'en-GB', '203.0.113.0/24'),
      rekeyed)

# A second platform admin can be removed by the first one immediately
from framework import hash_password
conn = db.connect()
extra_admin_id = db.x(
    conn, 'INSERT INTO users(username,password,full_name,is_admin,active,company_id,'
          'email_verified,phone_verified,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
    ('extraadmin', hash_password('ExtraAdmin123'), 'Extra Admin', 1, 1, 1, 1, 1, time.time()))
conn.close()
admin.get('/license')
s, h, b = admin.post('/license/user', {'uid': str(extra_admin_id), 'action': 'delete',
                                       'confirm': '1'})
conn = db.connect()
extra_gone = db.scalar(conn, 'SELECT COUNT(*) FROM users WHERE id=?', (extra_admin_id,))
conn.close()
check('superadmin can delete another admin', s.startswith('302') and extra_gone == 0,
      (s, extra_gone, b[:300]))

# admin cannot delete self
admin.get('/license')
s, h, b = admin.post('/license/user', {'uid': '1', 'action': 'delete', 'confirm': '1'})
conn = db.connect()
still_admin = db.scalar(conn, "SELECT COUNT(*) FROM users WHERE username='admin'")
conn.close()
check('admin self-delete refused', still_admin == 1, still_admin)

# CSP nonce + HSTS + COOP headers
c1.get('/')
s, h, b = c1.get('/')
check('CSP nonce matches script', bool(re.search(r'Content-Security-Policy', str(h))) and "nonce-" in h.get('Content-Security-Policy', '') and 'nonce=' in b, h.get('Content-Security-Policy'))
check('COOP present', h.get('Cross-Origin-Opener-Policy') == 'same-origin', h)
# https variant
https_client = Client('Admin/1.0', '127.0.0.1')
https_client.cookie = admin.cookie
# no direct header injection support in this tiny client; use a separate raw request
box = {}
environ = {
    'REQUEST_METHOD': 'GET', 'PATH_INFO': '/login', 'QUERY_STRING': '',
    'wsgi.input': io.BytesIO(b''), 'CONTENT_LENGTH': '0', 'CONTENT_TYPE': '',
    'HTTP_COOKIE': '', 'REMOTE_ADDR': '127.0.0.1', 'HTTP_HOST': 'localhost:8000',
    'HTTP_X_FORWARDED_PROTO': 'https',
}
def sr(status, headers):
    box['status'] = status; box['headers'] = headers
app.application(environ, sr)
hs = dict(box['headers'])
check('HSTS includes subdomains over HTTPS', 'includeSubDomains' in hs.get('Strict-Transport-Security', ''), hs.get('Strict-Transport-Security'))

print(f'\nPASSED {len(PASSED)}  FAILED {len(FAILED)}')
if FAILED:
    print('FAILED:', ', '.join(FAILED))
sys.exit(1 if FAILED else 0)
