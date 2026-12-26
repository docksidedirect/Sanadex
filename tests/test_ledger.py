# -*- coding: utf-8 -*-
import io
import os
import re
import sys
import urllib.parse

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
TEST_DB = os.path.join(BASE, 'test-ledger.db')
for suffix in ('', '-wal', '-shm'):
    try:
        os.remove(TEST_DB + suffix)
    except OSError:
        pass
os.environ.update({
    'SANADEX_DB_PATH': TEST_DB,
    'SANADEX_BACKUP_DIR': os.path.join(BASE, 'test-ledger-backups'),
    'SANADEX_UPLOAD_DIR': os.path.join(BASE, 'test-ledger-uploads'),
    'SANADEX_SECRET': 'test-secret-not-production-1234567890',
    'SANADEX_LICENSE_SECRET': 'test-license-not-production-1234567890',
    'SANADEX_ADMIN_PASSWORD': 'AdminTest12345',
    'SANADEX_FRESH': '1',
})
import app
import db

class Client:
    def __init__(self):
        self.cookie = ''
        self.csrf = ''
    def request(self, path, method='GET', data=None):
        body = urllib.parse.urlencode(data or {}, doseq=True).encode() if data is not None else b''
        environ = {
            'REQUEST_METHOD': method, 'PATH_INFO': path.split('?')[0],
            'QUERY_STRING': path.split('?')[1] if '?' in path else '',
            'wsgi.input': io.BytesIO(body), 'CONTENT_LENGTH': str(len(body)),
            'CONTENT_TYPE': 'application/x-www-form-urlencoded', 'HTTP_COOKIE': self.cookie,
            'REMOTE_ADDR': '127.0.0.1', 'HTTP_HOST': 'localhost:8000',
            'HTTP_USER_AGENT': 'Test/1.0',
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
        return box['status'], dict(box['headers']), text
    def get(self, path):
        return self.request(path)
    def post(self, path, data=None):
        data = dict(data or {})
        data['csrf_token'] = self.csrf
        return self.request(path, 'POST', data)

FAILED = []
def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else ' :: ' + str(extra)[:4000]))
    if not cond:
        FAILED.append(name)

admin = Client()
admin.get('/login')
s, h, b = admin.post('/login', {'username': 'admin', 'password': 'AdminTest12345'})
check('admin login', s.startswith('302'), (s, b[:200]))
admin.get('/dashboard')

# Create customer
s, h, b = admin.get('/customers/new')
s, h, b = admin.post('/customers/new', {
    'name': 'Ledger Customer', 'phone': '0100', 'email': '', 'address': '', 'tax_number': '',
    'tier_id': '', 'credit_limit': '0', 'opening_balance': '0', 'active': 'on', 'notes': ''})
check('customer created', s.startswith('302'), (s, b[:200]))
# Create item
s, h, b = admin.get('/items/new')
s, h, b = admin.post('/items/new', {
    'code': 'L1', 'name': 'Ledger Item', 'name_en': 'Ledger Item', 'category': 'Test',
    'brand': '', 'purchase_price': '50', 'sale_price': '80', 'min_price': '0',
    'reorder_level': '0', 'has_expiry': '', 'active': 'on', 'notes': '',
    'u_name': ['Piece'], 'u_factor': ['1'], 'u_barcode': [''], 'u_sprice': ['80'],
    'u_pprice': ['50']})
check('item created', s.startswith('302'), (s, b[:300]))
conn = db.connect()
customer = db.scalar(conn, "SELECT id FROM customers WHERE name='Ledger Customer'")
item = db.scalar(conn, "SELECT id FROM items WHERE code='L1'")
unit = db.scalar(conn, "SELECT id FROM item_units WHERE item_id=?", (item,))
store = db.scalar(conn, 'SELECT id FROM stores ORDER BY id LIMIT 1')
cash = db.scalar(conn, 'SELECT id FROM treasuries ORDER BY id LIMIT 1')
conn.close()

# purchase invoice: 2 x 50, paid 40, tax 14%
admin.get('/invoice/purchase/new')
s, h, b = admin.post('/invoice/purchase/new', {
    'party_id': '', 'store_id': str(store), 'treasury_id': str(cash), 'idate': db.today(),
    'due_date': '', 'discount': '0', 'paid': '40', 'is_tax': 'on', 'tax_percent': '14',
    'notes': 'buy', 'ref': 'B1', 'item_id': [str(item)], 'unit_id': [str(unit)],
    'qty': ['2'], 'price': ['50'], 'expiry': ['']})
check('purchase invoice save', s.startswith('302'), (s, b[:300]))

# sale invoice: 1 x 80, tax, paid 30
admin.get('/invoice/sale/new')
s, h, b = admin.post('/invoice/sale/new', {
    'party_id': str(customer), 'store_id': str(store), 'treasury_id': str(cash),
    'idate': db.today(), 'due_date': '', 'discount': '0', 'paid': '30', 'is_tax': 'on',
    'tax_percent': '14', 'notes': 'sell', 'ref': '', 'item_id': [str(item)],
    'unit_id': [str(unit)], 'qty': ['1'], 'price': ['80']})
if '500 Internal Server Error' in s:
    open(os.path.join(BASE, 'sale-error.html'), 'w', encoding='utf-8').write(b)
check('sale invoice save', s.startswith('302'), (s, b[:500]))
conn = db.connect()
inv = db.one(conn, "SELECT * FROM invoices WHERE itype='sale' ORDER BY id DESC LIMIT 1")
check('sale has journal', bool(inv and inv['journal_id']), inv)
if inv:
    j = db.one(conn, 'SELECT * FROM journals WHERE id=?', (inv['journal_id'],))
    lines = db.q(conn, 'SELECT l.*, a.code FROM journal_lines l JOIN accounts_chart a ON a.id=l.account_id '
                       'WHERE l.journal_id=?', (j['id'],)) if j else []
    check('sale journal exists', bool(j), inv)
    check('journal balanced', round(sum(l['debit'] for l in lines), 2) == round(sum(l['credit'] for l in lines), 2),
          lines)
    check('AR/VAT/Sales/COGS posted', {'1200','2200','4100','5100','1300'}.issubset({l['code'] for l in lines}),
          [l['code'] for l in lines])
conn.close()
admin.get('/trial-balance')
s, h, b = admin.get('/trial-balance')
check('trial balance 200', s.startswith('200'), s)
s, h, b = admin.get('/reports/pl')
check('P&L page 200 after posting', s.startswith('200'), s)
s, h, b = admin.get('/balance-sheet')
check('balance sheet page 200', s.startswith('200'), s)
s, h, b = admin.get('/reconciliation')
check('reconciliation page 200', s.startswith('200'), s)
# Cancel sale
if inv:
    admin.get(f"/invoice/{inv['id']}")
    s, h, b = admin.post(f"/invoice/{inv['id']}/cancel")
    check('sale cancel', s.startswith('302'), (s, b[:400]))
    conn = db.connect()
    orig = db.one(conn, 'SELECT * FROM journals WHERE id=?', (inv['journal_id'],))
    rev = db.one(conn, 'SELECT * FROM journals WHERE reversal_of=?', (inv['journal_id'],))
    check('cancellation reversal journal exists', bool(rev))
    check('original journal marked reversed', bool(orig and orig['reversed_by']), orig)
    conn.close()

print(f'\nFAILED {len(FAILED)}')
sys.exit(1 if FAILED else 0)
