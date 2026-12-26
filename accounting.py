# -*- coding: utf-8 -*-
"""Sanadex.wanis.online - automatic double-entry posting service.

Every operational document is mapped to a balanced journal entry.  The
document rows, stock/cash effects and journal are written through the same
request connection; request-level transaction handling commits or rolls them
back together.
"""
import time

import db
from db import ex, one, q, scalar, x

AR = '1200'
AP = '2100'
VAT = '2200'
INVENTORY = '1300'
CASH = '1110'
BANK = '1120'
SALES = '4100'
CAPITAL = '3100'
COGS = '5100'
OPEX = '5200'
DAMAGE = '5300'
CASH_ACCOUNTS = (CASH, BANK)


def _scope(conn):
    """Make an admin connection company-scoped before touching ledgers."""
    if getattr(conn, 'platform_admin', False) and getattr(conn, 'tenant_id', None):
        conn.set_tenant(conn.tenant_id, platform_admin=False)


# --------------------------------------------------------------------------- #
# account / treasury lookup
# --------------------------------------------------------------------------- #
def account_id(conn, code):
    row = one(conn, 'SELECT id FROM accounts_chart WHERE code=? AND is_group=0', (code,))
    if not row:
        raise ValueError(f'Missing ledger account {code}. Re-run database initialisation.')
    return int(row['id'])


def treasury_code(conn, treasury_id):
    if not treasury_id:
        return CASH
    row = one(conn, 'SELECT ttype FROM treasuries WHERE id=?', (int(treasury_id),)) or {}
    return BANK if (row.get('ttype') or '').lower() == 'bank' else CASH


def active_journal(conn, source_type, source_id):
    _scope(conn)
    return one(conn, 'SELECT * FROM journals WHERE source_type=? AND source_id=? '
                     'AND (reversal_of IS NULL OR reversal_of=0) '
                     'AND (reversed_by IS NULL OR reversed_by=0) '
                     'ORDER BY id DESC LIMIT 1',
               (str(source_type), int(source_id or 0)))


def _next_number(conn):
    count = scalar(conn, 'SELECT COUNT(*) FROM journals')
    return f'JV-{int(count or 0) + 1:05d}'


def _clean_lines(conn, lines):
    result = []
    for line in lines:
        account, debit, credit, note = line
        debit, credit = round(float(debit or 0), 2), round(float(credit or 0), 2)
        if abs(debit) < 0.005 and abs(credit) < 0.005:
            continue
        if abs(debit) > 0.005 and abs(credit) > 0.005:
            raise ValueError('A journal line cannot have both debit and credit')
        result.append((account_id(conn, account) if isinstance(account, str) else int(account),
                       debit, credit, (note or '')[:240]))
    return result


def _insert_journal(conn, jdate, note, ref, source_type, source_id, lines,
                    user_id=0, reversal_of=0):
    clean = _clean_lines(conn, lines)
    if not clean:
        return 0
    debit = round(sum(line[1] for line in clean), 2)
    credit = round(sum(line[2] for line in clean), 2)
    if abs(debit - credit) > 0.01:
        raise ValueError(f'Unbalanced journal {source_type}/{source_id}: '
                         f'debit={debit} credit={credit}')
    journal_id = x(conn,
                   'INSERT INTO journals(number,jdate,note,user_id,ctime,ref,source_type,'
                   'source_id,reversal_of,reversed_by) VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (_next_number(conn), jdate or time.strftime('%Y-%m-%d'),
                    (note or '')[:240], int(user_id or 0), time.time(),
                    (ref or '')[:120], str(source_type), int(source_id or 0),
                    int(reversal_of or 0), 0))
    for account, line_debit, line_credit, line_note in clean:
        x(conn, 'INSERT INTO journal_lines(journal_id,account_id,debit,credit,note) '
                'VALUES(?,?,?,?,?)', (journal_id, account, line_debit, line_credit, line_note))
    return journal_id


def post_journal(conn, jdate, note, ref, source_type, source_id, lines,
                 user_id=0, replace=False):
    """Post once per source document.  With replace=True, reverse first."""
    _scope(conn)
    existing = active_journal(conn, source_type, source_id)
    if existing and not replace:
        return int(existing['id'])
    if existing and replace:
        reverse_journal(conn, int(existing['id']), jdate, note, source_type, source_id, user_id)
    return _insert_journal(conn, jdate, note, ref, source_type, source_id, lines, user_id)


def reverse_journal(conn, journal_id, jdate, note, source_type, source_id, user_id=0):
    original = one(conn, 'SELECT * FROM journals WHERE id=?', (int(journal_id),))
    if not original or int(original.get('reversed_by') or 0):
        return 0
    lines = q(conn, 'SELECT * FROM journal_lines WHERE journal_id=? ORDER BY id',
              (int(journal_id),))
    reversed_lines = [(int(line['account_id']), float(line['credit'] or 0),
                       float(line['debit'] or 0), line['note'] or '') for line in lines]
    new_id = _insert_journal(
        conn, jdate or original.get('jdate'),
        (note or '') + ' · reversal', original.get('number') or '', source_type, source_id,
        reversed_lines, user_id or original.get('user_id') or 0,
        reversal_of=int(journal_id))
    if new_id:
        ex(conn, 'UPDATE journals SET reversed_by=? WHERE id=?', (new_id, int(journal_id)))
    return new_id


def reverse_source(conn, source_type, source_id, jdate, note, user_id=0):
    _scope(conn)
    journal = active_journal(conn, source_type, source_id)
    if not journal:
        return 0
    return reverse_journal(conn, int(journal['id']), jdate or time.strftime('%Y-%m-%d'),
                           note, source_type, source_id, user_id)


# --------------------------------------------------------------------------- #
# invoices
# --------------------------------------------------------------------------- #
def _invoice_lines(conn, invoice):
    tax = round(float(invoice.get('tax') or 0), 2)
    taxable = round(float(invoice.get('subtotal') or 0) - float(invoice.get('discount') or 0), 2)
    net = round(float(invoice.get('net') or 0), 2)
    paid = round(float(invoice.get('paid') or 0), 2)
    treasury_id = int(invoice.get('treasury_id') or 0)
    cash = paid if treasury_id else 0.0
    cash_account = treasury_code(conn, treasury_id)
    note = f"Invoice {invoice.get('number') or ''}"
    if invoice.get('itype') == 'purchase':
        lines = [(INVENTORY, taxable, 0, note)]
        if tax:
            lines.append((VAT, tax, 0, note + ' input VAT'))
        unpaid = round(net - cash, 2)
        if unpaid > 0:
            lines.append((AP, 0, unpaid, note))
        if cash > 0:
            lines.append((cash_account, 0, cash, note))
    else:
        lines = []
        unpaid = round(net - cash, 2)
        if unpaid > 0:
            lines.append((AR, unpaid, 0, note))
        if cash > 0:
            lines.append((cash_account, cash, 0, note))
        lines.append((SALES, 0, taxable, note))
        if tax:
            lines.append((VAT, 0, tax, note + ' output VAT'))
        cogs = round(scalar(conn, 'SELECT COALESCE(SUM(qty*cost),0) v FROM invoice_items '
                                   'WHERE invoice_id=?', (invoice['id'],)) or 0, 2)
        if cogs:
            lines.append((COGS, cogs, 0, note + ' cost'))
            lines.append((INVENTORY, 0, cogs, note + ' cost'))
    return lines


def post_invoice(conn, invoice_id):
    invoice = one(conn, 'SELECT * FROM invoices WHERE id=?', (int(invoice_id),))
    if not invoice or invoice.get('status') == 'cancelled':
        return 0
    journal_id = post_journal(
        conn, invoice.get('idate'), f"Invoice {invoice.get('number')}",
        invoice.get('number'), 'invoice', invoice['id'], _invoice_lines(conn, invoice),
        invoice.get('user_id') or 0)
    if journal_id:
        ex(conn, 'UPDATE invoices SET journal_id=? WHERE id=?', (journal_id, invoice['id']))
    return journal_id


def reverse_invoice(conn, invoice_id, user_id=0):
    return reverse_source(conn, 'invoice', int(invoice_id),
                          time.strftime('%Y-%m-%d'), 'Invoice reversal', user_id)


# --------------------------------------------------------------------------- #
# vouchers
# --------------------------------------------------------------------------- #
def _voucher_lines(conn, voucher):
    amount = round(float(voucher.get('amount') or 0), 2)
    cash_account = treasury_code(conn, voucher.get('treasury_id'))
    receipt = (voucher.get('vtype') or 'receipt') != 'payment'
    party_type = voucher.get('party_type') or ''
    note = f"Voucher {voucher.get('number') or ''}"
    other = CAPITAL
    if party_type == 'customer':
        other = AR
    elif party_type == 'supplier':
        other = AP
    if receipt:
        if party_type in ('customer', 'supplier'):
            lines = [(cash_account, amount, 0, note), (other, 0, amount, note)]
        else:
            lines = [(cash_account, amount, 0, note), (CAPITAL, 0, amount, note)]
    else:
        if party_type in ('customer', 'supplier'):
            lines = [(other, amount, 0, note), (cash_account, 0, amount, note)]
        else:
            lines = [(OPEX, amount, 0, note), (cash_account, 0, amount, note)]
    return lines


def post_voucher(conn, voucher_id):
    voucher = one(conn, 'SELECT * FROM vouchers WHERE id=?', (int(voucher_id),))
    if not voucher:
        return 0
    journal_id = post_journal(
        conn, voucher.get('vdate'), f"{voucher.get('vtype', 'voucher').title()} "
        f"{voucher.get('number')}", voucher.get('number'), 'voucher', voucher['id'],
        _voucher_lines(conn, voucher), voucher.get('user_id') or 0)
    if journal_id:
        ex(conn, 'UPDATE vouchers SET journal_id=? WHERE id=?', (journal_id, voucher['id']))
    return journal_id


def reverse_voucher(conn, voucher_id, user_id=0):
    return reverse_source(conn, 'voucher', int(voucher_id),
                          time.strftime('%Y-%m-%d'), 'Voucher reversal', user_id)


def post_service_receipt(conn, voucher_id):
    """Service-order collections are revenue, not owner capital."""
    voucher = one(conn, 'SELECT * FROM vouchers WHERE id=?', (int(voucher_id),))
    if not voucher:
        return 0
    amount = round(float(voucher.get('amount') or 0), 2)
    if amount <= 0:
        return 0
    journal_id = post_journal(
        conn, voucher.get('vdate'), f"Service collection {voucher.get('number')}",
        voucher.get('number'), 'service_receipt', voucher['id'],
        [(treasury_code(conn, voucher.get('treasury_id')), amount, 0, 'Service revenue'),
         (SALES, 0, amount, 'Service revenue')], voucher.get('user_id') or 0)
    if journal_id:
        ex(conn, 'UPDATE vouchers SET journal_id=? WHERE id=?', (journal_id, voucher['id']))
    return journal_id


# --------------------------------------------------------------------------- #
# payroll, damages, withdrawals, credit notes, stock adjustments
# --------------------------------------------------------------------------- #
def post_payroll(conn, run_id):
    run = one(conn, 'SELECT * FROM payroll_runs WHERE id=?', (int(run_id),))
    if not run:
        return 0
    total = round(float(run.get('total_net') or 0), 2)
    if total <= 0:
        return 0
    journal_id = post_journal(
        conn, run.get('run_date'), f"Payroll {run.get('month')}", run.get('month'),
        'payroll', run['id'],
        [(OPEX, total, 0, 'Payroll'), (AP, 0, total, 'Payroll payable')],
        run.get('user_id') or 0)
    if journal_id:
        ex(conn, 'UPDATE payroll_runs SET journal_id=? WHERE id=?', (journal_id, run['id']))
    return journal_id


def post_damage(conn, damage_id):
    row = one(conn, "SELECT d.*, u.factor, i.purchase_price FROM damages d "
                    "JOIN item_units u ON u.id=d.unit_id JOIN items i ON i.id=d.item_id "
                    "WHERE d.id=?", (int(damage_id),))
    if not row:
        return 0
    value = round(float(row.get('qty') or 0) * float(row.get('factor') or 1) *
                  float(row.get('purchase_price') or 0), 2)
    if value <= 0:
        return 0
    journal_id = post_journal(
        conn, row.get('ddate'), f"Stock damage #{damage_id}", '', 'damage', row['id'],
        [(DAMAGE, value, 0, 'Stock damage'), (INVENTORY, 0, value, 'Stock damage')],
        row.get('user_id') or 0)
    if journal_id:
        ex(conn, 'UPDATE damages SET journal_id=? WHERE id=?', (journal_id, row['id']))
    return journal_id


def post_withdrawal(conn, withdrawal_id):
    row = one(conn, 'SELECT * FROM withdrawals WHERE id=?', (int(withdrawal_id),))
    if not row:
        return 0
    amount = round(float(row.get('amount') or 0), 2)
    if amount <= 0:
        return 0
    journal_id = post_journal(
        conn, row.get('wdate'), f"Withdrawal #{withdrawal_id}", '', 'withdrawal', row['id'],
        [(OPEX, amount, 0, row.get('note') or 'Withdrawal'),
         (treasury_code(conn, row.get('treasury_id')), 0, amount, 'Withdrawal')],
        row.get('user_id') or 0)
    if journal_id:
        ex(conn, 'UPDATE withdrawals SET journal_id=? WHERE id=?', (journal_id, row['id']))
    return journal_id


def post_credit_note(conn, note_id):
    row = one(conn, 'SELECT * FROM credit_notes WHERE id=?', (int(note_id),))
    if not row:
        return 0
    amount = round(float(row.get('amount') or 0), 2)
    if amount <= 0:
        return 0
    pt, cyt = row.get('party_type'), row.get('ctype')
    label = 'Credit note'
    if pt == 'customer':
        if cyt == 'discount':
            lines = [(SALES, amount, 0, label), (AR, 0, amount, label)]
        else:
            lines = [(AR, amount, 0, label), (SALES, 0, amount, label)]
    else:
        if cyt == 'discount':
            lines = [(AP, amount, 0, label), (INVENTORY, 0, amount, label)]
        else:
            lines = [(INVENTORY, amount, 0, label), (AP, 0, amount, label)]
    journal_id = post_journal(
        conn, row.get('cdate'), f"{row.get('party_type')} note {row.get('number')}",
        row.get('number'), 'credit_note', row['id'], lines, row.get('user_id') or 0)
    if journal_id:
        ex(conn, 'UPDATE credit_notes SET journal_id=? WHERE id=?', (journal_id, row['id']))
    return journal_id


def post_stock_movement(conn, movement_id):
    row = one(conn, 'SELECT * FROM stock_movements WHERE id=?', (int(movement_id),))
    if not row or row.get('ref_type') not in ('opening', 'adjust'):
        return 0
    item = one(conn, 'SELECT purchase_price FROM items WHERE id=?', (row.get('item_id'),)) or {}
    value = round(float(row.get('qty') or 0) * float(item.get('purchase_price') or 0), 2)
    if abs(value) < 0.005:
        return 0
    source = 'stock_' + row['ref_type']
    if row['ref_type'] == 'opening':
        if value > 0:
            lines = [(INVENTORY, value, 0, 'Opening stock'), (CAPITAL, 0, value, 'Opening stock')]
        else:
            lines = [(CAPITAL, -value, 0, 'Opening stock'), (INVENTORY, 0, -value, 'Opening stock')]
    else:
        if value > 0:
            lines = [(INVENTORY, value, 0, 'Stock adjustment'),
                     (OPEX, 0, value, 'Stock adjustment')]
        else:
            lines = [(OPEX, -value, 0, 'Stock adjustment'),
                     (INVENTORY, 0, -value, 'Stock adjustment')]
    journal_id = post_journal(
        conn, row.get('mdate'), f"Stock {row['ref_type']} #{row['id']}", '', source, row['id'],
        lines, row.get('user_id') or 0)
    return journal_id


# --------------------------------------------------------------------------- #
# reconciliation + one-time backfill
# --------------------------------------------------------------------------- #
def reconciliation(conn):
    def balance(code):
        return round(float(scalar(conn,
            'SELECT COALESCE(SUM(l.debit-l.credit),0) v FROM journal_lines l '
            'JOIN journals j ON j.id=l.journal_id '
            'JOIN accounts_chart a ON a.id=l.account_id WHERE a.code=?', (code,)) or 0), 2)

    cash = round(float(scalar(conn, 'SELECT COALESCE(SUM(balance),0) v FROM treasuries') or 0), 2)
    inventory = round(float(scalar(conn, 'SELECT COALESCE(SUM(m.qty*i.purchase_price),0) v '
                                         'FROM stock_movements m JOIN items i ON i.id=m.item_id') or 0), 2)
    receivables = round(float(scalar(conn, "SELECT COALESCE(SUM(balance),0) v FROM customers "
                                          "WHERE balance>0") or 0), 2)
    payables = round(float(scalar(conn, "SELECT COALESCE(SUM(balance),0) v FROM suppliers "
                                        "WHERE balance>0") or 0), 2)
    rows = [
        {'name': 'cash_balance', 'code': CASH + '+' + BANK, 'ledger': balance(CASH) + balance(BANK),
         'operational': cash},
        {'name': 'receivables', 'code': AR, 'ledger': balance(AR), 'operational': receivables},
        {'name': 'inventory_value', 'code': INVENTORY, 'ledger': balance(INVENTORY),
         'operational': inventory},
        {'name': 'payables', 'code': AP, 'ledger': -balance(AP), 'operational': payables},
    ]
    for row in rows:
        row['difference'] = round(row['ledger'] - row['operational'], 2)
    return rows


def _has_meta(conn, key):
    return bool(one(conn, 'SELECT id FROM app_meta WHERE k=?', (key,)))


def _mark(conn, key):
    conn.execute('INSERT INTO app_meta(k,v) VALUES(?,?)', (key, str(time.time())))
    conn.commit()


def backfill_company(conn, company_id):
    """Post existing documents that predate the posting service (idempotent)."""
    for row in q(conn, "SELECT id FROM invoices WHERE status!='cancelled' "
                       "AND (journal_id IS NULL OR journal_id=0)"):
        post_invoice(conn, row['id'])
    for row in q(conn, 'SELECT id FROM vouchers WHERE journal_id IS NULL OR journal_id=0'):
        post_voucher(conn, row['id'])
    for row in q(conn, 'SELECT id FROM payroll_runs WHERE journal_id IS NULL OR journal_id=0'):
        post_payroll(conn, row['id'])
    for row in q(conn, 'SELECT id FROM damages WHERE journal_id IS NULL OR journal_id=0'):
        post_damage(conn, row['id'])
    for row in q(conn, 'SELECT id FROM withdrawals WHERE journal_id IS NULL OR journal_id=0'):
        post_withdrawal(conn, row['id'])
    for row in q(conn, 'SELECT id FROM credit_notes WHERE journal_id IS NULL OR journal_id=0'):
        post_credit_note(conn, row['id'])
    for row in q(conn, "SELECT id FROM stock_movements WHERE ref_type IN ('opening','adjust') "
                       "ORDER BY id"):
        if not active_journal(conn, 'stock_' + row['ref_type'], row['id']):
            post_stock_movement(conn, row['id'])


def backfill_all():
    global_conn = db.connect()
    try:
        companies = q(global_conn, 'SELECT id FROM company ORDER BY id')
    finally:
        global_conn.close()
    for company in companies:
        key = f'ledger_backfill_v1_{company["id"]}'
        check = db.connect()
        try:
            if _has_meta(check, key):
                continue
        finally:
            check.close()
        conn = db.connect()
        try:
            conn.defer_commit = True
            conn.set_tenant(company['id'], platform_admin=False)
            backfill_company(conn, company['id'])
            conn.execute('INSERT INTO app_meta(k,v) VALUES(?,?)', (key, str(time.time())))
            conn.force_commit()
        except Exception as exc:
            conn.rollback()
            print(f'  Ledger backfill skipped for company {company["id"]}: {exc}')
        finally:
            conn.close()
