# -*- coding: utf-8 -*-
"""Tenant sign-up, e-mail/phone verification and account lifecycle helpers."""
import os
import time

import db
import mailer
import security


def platform_signup_allowed(conn):
    row = db.one(conn, "SELECT v FROM app_meta WHERE k='allow_signup'")
    return bool(row and str(row['v']) == '1')


def signup_config(conn):
    """Return (enabled, reason).  Every prerequisite fails closed."""
    if not platform_signup_allowed(conn):
        return False, 'signup_disabled'
    if not (mailer.configured() or mailer.debug_mode()):
        return False, 'signup_mail_unconfigured'
    if not all(security.turnstile_keys()):
        return False, 'signup_captcha_unconfigured'
    if not os.environ.get('SANADEX_PUBLIC_URL') and not mailer.debug_mode():
        return False, 'signup_public_url_unconfigured'
    return True, ''


def email_claim_hash(email):
    return security.digest('email:' + (email or '').lower())


def phone_claim_hash(phone):
    return security.digest('phone:' + (phone or ''))


def claim_identity(conn, company_id, user_id, kind, value_hash):
    """Reserve an e-mail/phone.  Returns False when it was already claimed."""
    try:
        conn.execute(
            'INSERT INTO trial_claims(company_id,user_id,kind,value_hash,verified_at,created_at) '
            'VALUES(?,?,?,?,?,?)',
            (int(company_id), int(user_id), kind, value_hash, 0, time.time()))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        return False


def release_claim(conn, kind, value_hash, company_id=None):
    if company_id:
        conn.execute('DELETE FROM trial_claims WHERE kind=? AND value_hash=? AND company_id=?',
                     (kind, value_hash, int(company_id)))
    else:
        conn.execute('DELETE FROM trial_claims WHERE kind=? AND value_hash=?', (kind, value_hash))
    conn.commit()


def mark_claim_verified(conn, kind, value_hash, user_id):
    conn.execute('UPDATE trial_claims SET verified_at=? WHERE kind=? AND value_hash=? AND user_id=?',
                 (time.time(), kind, value_hash, int(user_id)))
    conn.commit()


def claim_exists(conn, kind, value_hash, exclude_user_id=0):
    row = db.one(conn, 'SELECT id FROM trial_claims WHERE kind=? AND value_hash=? '
                       'AND user_id<>?', (kind, value_hash, int(exclude_user_id or 0)))
    return bool(row)


def release_orphan_claims(conn):
    """Drop e-mail/phone claims whose user no longer exists.

    Deleting a test account must free its identity again.  Claims are tied to
    users, so a claim without a user is always an orphan and must never block a
    legitimate future sign-up.
    """
    conn.execute('DELETE FROM trial_claims WHERE user_id NOT IN (SELECT id FROM users)')
    conn.commit()


def create_tenant_owner(conn, company_name, full_name, username, email, phone, password):
    """Create a company plus its first Owner from the platform admin console/CLI.

    This is the manual-onboarding path that keeps self sign-up disabled.  It
    still consumes the e-mail/phone trial identity so the same identity cannot
    silently start another trial later.
    """
    import db as _db
    from framework import hash_password
    from security import password_problem

    company_name = (company_name or '').strip()
    full_name = (full_name or '').strip()
    username = (username or '').strip().lower()
    email_norm = security.normalise_email(email)
    phone_norm = security.normalise_phone(phone)
    if not company_name:
        raise ValueError('company_required')
    if len(full_name) < 2:
        raise ValueError('required_field')
    if not security.USERNAME_RE.match(username):
        raise ValueError('signup_username_invalid')
    if not email_norm:
        raise ValueError('email_invalid')
    if not phone_norm:
        raise ValueError('phone_invalid')
    release_orphan_claims(conn)
    problem = password_problem(password or '', username, email_norm)
    if problem:
        raise ValueError(problem)
    if _db.one(conn, 'SELECT id FROM users WHERE username=?', (username,)):
        raise ValueError('signup_username_taken')
    email_hash = email_claim_hash(email_norm)
    phone_hash = phone_claim_hash(phone_norm)
    if claim_exists(conn, 'email', email_hash) or _db.one(
            conn, 'SELECT id FROM users WHERE email_norm=? OR lower(email)=?',
            (email_norm, email_norm)):
        raise ValueError('signup_email_taken')
    if claim_exists(conn, 'phone', phone_hash) or _db.one(
            conn, 'SELECT id FROM users WHERE phone_norm=? OR phone=?',
            (phone_norm, phone_norm)):
        raise ValueError('signup_phone_taken')

    now = time.time()
    company_id = 0
    try:
        company_id = _db.create_company(conn, company_name, currency='EGP',
                                        tax_percent=14, lang='ar')
        role_id = _db.owner_role_id(conn, company_id)
        user_id = _db.x(
            conn, 'INSERT INTO users(username,password,full_name,phone,email,email_norm,'
                  'phone_norm,role_id,company_id,is_admin,active,email_verified,phone_verified,'
                  'lang,created_at,trial_started,must_change_password,require_2fa,notes) '
                  'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (username, hash_password(password), full_name, phone, email_norm, email_norm,
             phone_norm, role_id, company_id, 0, 1, 1, 0, 'ar', now, now, 1, 1,
             'manual onboarding'))
        _db.ex(conn, 'UPDATE company SET owner_user_id=?, status=?, trial_started=?, '
                     'trial_end=? WHERE id=?',
               (user_id, 'active', now, now + 14 * 86400, company_id))
        email_ok = claim_identity(conn, company_id, user_id, 'email', email_hash)
        phone_ok = email_ok and claim_identity(conn, company_id, user_id, 'phone', phone_hash)
        if not phone_ok:
            raise ValueError('signup_email_taken')
        mark_claim_verified(conn, 'email', email_hash, user_id)
        return _db.one(conn, 'SELECT * FROM users WHERE id=?', (user_id,)), \
            _db.one(conn, 'SELECT * FROM company WHERE id=?', (company_id,))
    except Exception:
        # If anything failed after the company row existed, remove that empty
        # tenant so the admin can retry cleanly.
        try:
            _db.delete_company_and_data(conn, company_id)
        except Exception:
            pass
        raise


def issue_email_verification(conn, user, company_id):
    token = security.new_token()
    now = time.time()
    conn.execute('DELETE FROM email_verifications WHERE user_id=? AND (used_at=0 OR used_at IS NULL)',
                 (int(user['id']),))
    conn.execute('INSERT INTO email_verifications(user_id,company_id,token_hash,created_at,'
                 'expires_at,used_at) VALUES(?,?,?,?,?,?)',
                 (int(user['id']), int(company_id), security.token_digest(token), now,
                  now + 24 * 3600, 0))
    conn.commit()
    return token


def issue_password_reset(conn, user, company_id, ip=''):
    token = security.new_token()
    now = time.time()
    conn.execute('DELETE FROM password_resets WHERE user_id=? AND (used_at=0 OR used_at IS NULL)',
                 (int(user['id']),))
    conn.execute('INSERT INTO password_resets(user_id,company_id,token_hash,created_at,'
                 'expires_at,used_at,ip) VALUES(?,?,?,?,?,?,?)',
                 (int(user['id']), int(company_id), security.token_digest(token), now,
                  now + 30 * 60, 0, (ip or '')[:80]))
    conn.commit()
    return token


def verify_email(conn, raw_token):
    """Activate a pending owner and start the 14-day trial. Returns user or None."""
    if not raw_token:
        return None
    token_hash = security.token_digest(raw_token)
    row = db.one(conn, 'SELECT * FROM email_verifications WHERE token_hash=? AND used_at=0 '
                       'AND expires_at>=?', (token_hash, time.time()))
    if not row:
        return None
    user = db.one(conn, 'SELECT * FROM users WHERE id=? AND company_id=?',
                  (row['user_id'], row['company_id']))
    if not user:
        return None
    company = db.one(conn, 'SELECT * FROM company WHERE id=?', (row['company_id'],))
    if not company:
        return None
    now = time.time()
    conn.execute('UPDATE email_verifications SET used_at=? WHERE id=?', (now, row['id']))
    if not user.get('email_verified'):
        conn.execute('UPDATE users SET active=1, email_verified=1, email_verified_at=?, '
                     'trial_started=CASE WHEN trial_started IS NULL OR trial_started=0 '
                     'THEN ? ELSE trial_started END WHERE id=?',
                     (now, now, user['id']))
    if not company.get('trial_started'):
        conn.execute('UPDATE company SET status=?, trial_started=?, trial_end=? WHERE id=?',
                     ('active', now, now + 14 * 86400, company['id']))
    else:
        conn.execute("UPDATE company SET status='active' WHERE id=?", (company['id'],))
    mark_claim_verified(conn, 'email', email_claim_hash(
        user.get('email_norm') or user.get('email') or ''),
                        user['id'])
    conn.commit()
    # A choose-a-paid-plan request is recorded only after the address is proven.
    plan = (user.get('requested_plan') or 'trial').strip()
    if plan and plan != 'trial':
        try:
            import license as license_lib
            license_lib.request_subscription(conn, user['id'], plan, 'signup')
        except Exception:
            pass
    return db.one(conn, 'SELECT * FROM users WHERE id=?', (user['id'],))


def find_user_for_reset(conn, raw_token):
    if not raw_token:
        return None, None
    row = db.one(conn, 'SELECT * FROM password_resets WHERE token_hash=? AND used_at=0 '
                       'AND expires_at>=?', (security.token_digest(raw_token), time.time()))
    if not row:
        return None, None
    user = db.one(conn, 'SELECT * FROM users WHERE id=? AND company_id=?',
                  (row['user_id'], row['company_id']))
    return user, row


def complete_password_reset(conn, raw_token, new_password):
    user, row = find_user_for_reset(conn, raw_token)
    if not user:
        return None
    from framework import hash_password
    now = time.time()
    conn.execute('UPDATE users SET password=?, must_change_password=0, password_changed_at=?, '
                 'active=1 WHERE id=?',
                 (hash_password(new_password), now, user['id']))
    conn.execute('UPDATE password_resets SET used_at=? WHERE id=?', (now, row['id']))
    # A reset is a security event: kill every existing session and any pending
    # 2FA challenge.
    conn.execute('UPDATE user_sessions SET revoked_at=? WHERE user_id=? AND revoked_at=0',
                 (now, user['id']))
    conn.execute('DELETE FROM phone_verifications WHERE user_id=? AND used_at=0', (user['id'],))
    conn.commit()
    return user


def issue_phone_otp(conn, user):
    phone = user.get('phone_norm') or user.get('phone') or ''
    code = security.new_otp()
    now = time.time()
    conn.execute('DELETE FROM phone_verifications WHERE user_id=? AND used_at=0', (user['id'],))
    conn.execute('INSERT INTO phone_verifications(user_id,company_id,phone_norm,code_hash,'
                 'created_at,expires_at,used_at,attempts) VALUES(?,?,?,?,?,?,?,?)',
                 (int(user['id']), int(user.get('company_id') or 0), phone,
                  security.token_digest(code), now, now + 10 * 60, 0, 0))
    conn.commit()
    return code


def verify_phone_otp(conn, user, code):
    row = db.one(conn, 'SELECT * FROM phone_verifications WHERE user_id=? AND used_at=0 '
                       'AND expires_at>=? ORDER BY id DESC LIMIT 1',
                 (int(user['id']), time.time()))
    if not row or not code or not phone_code_matches(row, code):
        if row:
            conn.execute('UPDATE phone_verifications SET attempts=attempts+1 WHERE id=?',
                         (row['id'],))
            conn.commit()
        return False
    phone_hash = phone_claim_hash(row['phone_norm'])
    # Never allow a phone already verified for a different company.
    other = db.one(conn, 'SELECT id FROM trial_claims WHERE kind=? AND value_hash=? '
                         'AND user_id<>? AND verified_at>0',
                   ('phone', phone_hash, int(user['id'])))
    if other:
        return False
    now = time.time()
    conn.execute('UPDATE phone_verifications SET used_at=? WHERE id=?', (now, row['id']))
    conn.execute('UPDATE users SET phone_verified=1, phone_verified_at=? WHERE id=?',
                 (now, user['id']))
    company_id = int(user.get('company_id') or 0)
    if company_id:
        conn.execute('UPDATE company SET phone_verified=1, phone_verified_at=?, phone_norm=? '
                     'WHERE id=?', (now, row['phone_norm'], company_id))
    conn.execute('UPDATE trial_claims SET verified_at=? WHERE kind=? AND value_hash=? AND user_id=?',
                 (now, 'phone', phone_hash, int(user['id'])))
    conn.commit()
    return True


def phone_code_matches(row, code):
    import hmac
    return hmac.compare_digest(str(row['code_hash']), security.token_digest(str(code).strip()))


def delete_company_and_data(conn, company_id):
    """Remove one tenant and every row owned by it. Refuses the platform row."""
    company_id = int(company_id or 0)
    if company_id <= 0:
        return False
    company = db.one(conn, 'SELECT * FROM company WHERE id=?', (company_id,))
    if not company or company.get('platform'):
        return False
    for table in sorted(db.TENANT_TABLES):
        if table == 'company':
            continue
        try:
            conn.execute(f'DELETE FROM {table} WHERE company_id=?', (company_id,))
        except Exception:
            conn.rollback()
            raise
    conn.execute('DELETE FROM company WHERE id=?', (company_id,))
    conn.commit()
    return True


def delete_user(conn, user_id, purge_company=True):
    """Immediately delete one account. Owners take their whole tenant with them."""
    user_id = int(user_id or 0)
    user = db.one(conn, 'SELECT * FROM users WHERE id=?', (user_id,))
    if not user:
        return False, 'not_found'
    if user.get('is_admin') and not purge_company:
        return False, 'admin_protected'
    if user.get('is_admin'):
        # Never let the platform accidentally lose its last administrator.
        count = db.scalar(conn, 'SELECT COUNT(*) FROM users WHERE is_admin=1 AND active=1')
        if int(count) <= 1:
            return False, 'last_admin'
    company = db.one(conn, 'SELECT * FROM company WHERE id=?', (user.get('company_id') or 0,))
    company_id = int((company or {}).get('id') or 0)
    is_owner = bool(company and int(company.get('owner_user_id') or 0) == user_id
                    and not company.get('platform'))
    if purge_company and is_owner and company_id:
        # Other users only ever saw this tenant's data.  Deleting them together
        # closes the account immediately, with no orphan logins left behind.
        for table in ('user_sessions', 'trial_claims', 'signup_guards',
                      'email_verifications', 'password_resets', 'phone_verifications',
                      'user_recovery_codes'):
            try:
                conn.execute(f'DELETE FROM {table} WHERE company_id=?', (company_id,))
            except Exception:
                pass
        delete_company_and_data(conn, company_id)
        return True, 'company_deleted'
    for table in ('user_sessions', 'trial_claims', 'signup_guards', 'email_verifications',
                  'password_resets', 'phone_verifications', 'user_recovery_codes'):
        try:
            conn.execute(f'DELETE FROM {table} WHERE user_id=?', (user_id,))
        except Exception:
            pass
    conn.execute('DELETE FROM users WHERE id=?', (user_id,))
    conn.commit()
    return True, 'user_deleted'
