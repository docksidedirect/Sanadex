# -*- coding: utf-8 -*-
"""Public verification/reset flows, two-factor and phone verification screens."""
import time

import accounts
import core
import db
import mailer
import security
import telegram_bot
from core import T, audit, flash, guard, render, one
from db import ex
from framework import (Response, check_password, hash_password, redirect, router, url_for)


# --------------------------------------------------------------------------- #
# email verification and resend
# --------------------------------------------------------------------------- #
@router.route('resend_verification', '/resend-verification', ('GET', 'POST'))
def resend_verification(req):
    if req.user:
        return redirect(url_for('dashboard'), req)
    error = ''
    if req.method == 'POST':
        ip = security.client_ip(req)
        email = security.normalise_email(req.f('email'))
        limited = security.rate_exceeded(
            req.db, 'resend_ip', ip, ((3600, 10), (86400, 20)))
        if limited:
            flash(req, T(req, 'rate_limited_generic'), 'warning')
            return redirect(url_for('login'), req)
        if email:
            user = one(req.db, 'SELECT * FROM users WHERE (email_norm=? OR lower(email)=?) '
                               'AND active=0 AND legacy_shared=0',
                       (email, email))
            if user:
                token = accounts.issue_email_verification(req.db, user, user['company_id'])
                mailer.send_email_verification(req, user, token)
        # Same response whether or not the address exists.
        flash(req, T(req, 'resend_verification_sent'), 'success')
        return redirect(url_for('login'), req)
    return render(req, 'resend_verification.html', title=T(req, 'verify_email'),
                  error=error)


@router.route('verify_email', '/verify-email/<token>', ('GET',))
def verify_email(req, token):
    user = accounts.verify_email(req.db, token)
    if not user:
        return render(req, 'error.html', http_status='400 Bad Request',
                      title=T(req, 'verify_email_invalid'),
                      message=T(req, 'verify_email_invalid'), code='400')
    company_id = int(user.get('company_id') or 0)
    if company_id:
        req.db.set_tenant(company_id, platform_admin=False)
    req.user = user
    req.company = one(req.db, 'SELECT * FROM company WHERE id=1') or {}
    audit(req, 'verify_email', 'users', user['id'])
    req.db.force_commit()
    plan = user.get('requested_plan') or 'trial'
    telegram_bot.notify_new_account(user['id'], '' if plan == 'trial' else plan)
    flash(req, T(req, 'email_verified_msg'), 'success')
    return redirect(url_for('login'), req)


# --------------------------------------------------------------------------- #
# forgotten password / one-time reset
# --------------------------------------------------------------------------- #
@router.route('forgot_password', '/forgot-password', ('GET', 'POST'))
def forgot_password(req):
    if req.user:
        return redirect(url_for('dashboard'), req)
    if req.method == 'POST':
        ip = security.client_ip(req)
        if security.rate_exceeded(req.db, 'forgot_ip', ip, ((3600, 10), (86400, 30))):
            flash(req, T(req, 'rate_limited_generic'), 'warning')
            return render(req, 'forgot_password.html', title=T(req, 'forgot_password'),
                          http_status='429 Too Many Requests')
        email = security.normalise_email(req.f('email'))
        if email:
            user = one(req.db, 'SELECT * FROM users WHERE (email_norm=? OR lower(email)=?) '
                               'AND active=1 AND email_verified=1', (email, email))
            if user:
                token = accounts.issue_password_reset(req.db, user, user['company_id'], ip)
                mailer.send_password_reset(req, user, token)
        # Never disclose whether an e-mail address is registered.
        flash(req, T(req, 'forgot_password_sent'), 'info')
        return redirect(url_for('login'), req)
    return render(req, 'forgot_password.html', title=T(req, 'forgot_password'))


@router.route('reset_password', '/reset-password/<token>', ('GET', 'POST'))
def reset_password(req, token):
    user, row = accounts.find_user_for_reset(req.db, token)
    if not user:
        return render(req, 'error.html', http_status='400 Bad Request',
                      title=T(req, 'reset_link_invalid'),
                      message=T(req, 'reset_link_invalid'), code='400')
    error = ''
    if req.method == 'POST':
        password = req.f('password') or ''
        confirm = req.f('password2') or ''
        if password != confirm:
            error = T(req, 'signup_mismatch')
        else:
            problem = security.password_problem(password, user.get('username'), user.get('email'))
            if problem:
                error = T(req, problem)
            else:
                accounts.complete_password_reset(req.db, token, password)
                if user.get('company_id'):
                    req.db.set_tenant(user['company_id'], platform_admin=False)
                    req.user = user
                    req.company = one(req.db, 'SELECT * FROM company WHERE id=1') or {}
                    audit(req, 'password_reset', 'users', user['id'])
                flash(req, T(req, 'password_reset_done'), 'success')
                return redirect(url_for('login'), req)
    return render(req, 'reset_password.html', title=T(req, 'reset_password'),
                  error=error, token=token)


# --------------------------------------------------------------------------- #
# account security: 2FA, recovery codes and session list
# --------------------------------------------------------------------------- #
def _second_factor_ok(conn, user, code):
    if security.totp_verify(user.get('totp_secret'), code):
        return True
    digest = security.token_digest((code or '').strip().upper())
    row = one(conn, 'SELECT id FROM user_recovery_codes WHERE user_id=? AND code_hash=? '
                    'AND (used_at IS NULL OR used_at=0)', (user['id'], digest))
    if row:
        ex(conn, 'UPDATE user_recovery_codes SET used_at=? WHERE id=?', (time.time(), row['id']))
        return True
    return False


def _new_recovery_codes(conn, user_id):
    codes = [security.recovery_code() for _ in range(10)]
    ex(conn, 'DELETE FROM user_recovery_codes WHERE user_id=?', (user_id,))
    row = conn.execute('SELECT company_id FROM users WHERE id=?', (user_id,)).fetchone()
    company_id = int(dict(row).get('company_id') or 0) if row else 0
    for code in codes:
        ex(conn, 'INSERT INTO user_recovery_codes(user_id,company_id,code_hash,used_at,created_at) '
                 'VALUES(?,?,?,?,?)',
           (user_id, company_id, security.token_digest(code), 0, time.time()))
    conn.commit()
    return codes


@router.route('security', '/security', ('GET', 'POST'))
def security_page(req):
    blocked = guard(req)
    if blocked:
        return blocked
    user = req.user
    if req.method == 'POST':
        action = req.f('action') or ''
        current = req.f('current_password') or ''
        if action == 'start':
            if not check_password(current, user['password']):
                flash(req, T(req, 'bad_credentials'), 'danger')
            else:
                req.session['totp_setup_secret'] = security.totp_secret()
                flash(req, T(req, 'totp_scan_hint'), 'info')
            return redirect(url_for('security'), req)
        if action == 'confirm':
            secret = req.session.get('totp_setup_secret') or ''
            code = req.f('totp_code') or ''
            if not secret or not security.totp_verify(secret, code):
                flash(req, T(req, 'totp_invalid'), 'danger')
            else:
                ex(req.db, 'UPDATE users SET totp_secret=?, totp_enabled=1 WHERE id=?',
                   (secret, user['id']))
                codes = _new_recovery_codes(req.db, user['id'])
                req.session.pop('totp_setup_secret', None)
                req.session['new_recovery_codes'] = codes
                security.revoke_all_sessions(req.db, user['id'],
                                             except_session=req.session.get('sid'))
                req.db.commit()
                audit(req, 'enable', 'users', user['id'], 'two-factor enabled')
                flash(req, T(req, 'totp_enabled_msg'), 'success')
            return redirect(url_for('security'), req)
        if action in ('disable', 'regenerate'):
            if not check_password(current, user['password']) \
                    or not _second_factor_ok(req.db, user, req.f('totp_code')):
                flash(req, T(req, 'totp_invalid'), 'danger')
            elif action == 'disable':
                if user.get('require_2fa') and not user.get('is_admin'):
                    flash(req, T(req, 'must_enable_2fa'), 'warning')
                    return redirect(url_for('security'), req)
                ex(req.db, 'UPDATE users SET totp_secret=?, totp_enabled=0 WHERE id=?',
                   ('', user['id']))
                ex(req.db, 'DELETE FROM user_recovery_codes WHERE user_id=?', (user['id'],))
                req.session.pop('totp_setup_secret', None)
                audit(req, 'disable', 'users', user['id'], 'two-factor disabled')
                flash(req, T(req, 'totp_disabled_msg'), 'warning')
            else:
                req.session['new_recovery_codes'] = _new_recovery_codes(req.db, user['id'])
                audit(req, 'update', 'users', user['id'], 'recovery codes regenerated')
                flash(req, T(req, 'recovery_regenerated'), 'success')
            return redirect(url_for('security'), req)
        if action == 'revoke_others':
            security.revoke_all_sessions(req.db, user['id'],
                                         except_session=req.session.get('sid'))
            req.db.commit()
            audit(req, 'revoke_sessions', 'users', user['id'], 'other sessions')
            flash(req, T(req, 'sessions_revoked'), 'success')
            return redirect(url_for('security'), req)
        if action == 'revoke_all':
            security.revoke_all_sessions(req.db, user['id'])
            req.db.commit()
            req.session.clear()
            flash(req, T(req, 'sessions_revoked'), 'success')
            return redirect(url_for('login'), req)
        flash(req, T(req, 'error'), 'danger')
        return redirect(url_for('security'), req)
    setup_secret = req.session.get('totp_setup_secret') or ''
    generated = req.session.pop('new_recovery_codes', [])
    current_hash = security.token_digest(req.session.get('sid') or '')
    return render(req, 'security.html', title=T(req, 'security'), active='security',
                  setup_secret=setup_secret,
                  totp_uri=security.totp_uri(setup_secret, user['username']) if setup_secret else '',
                  generated_codes=generated,
                  sessions=security.session_rows(req.db, user['id']),
                  current_hash=current_hash,
                  totp_enabled=bool(user.get('totp_enabled')),
                  require_2fa=bool(user.get('require_2fa')))


# --------------------------------------------------------------------------- #
# phone verification (one verified phone per company; gates first invoice)
# --------------------------------------------------------------------------- #
@router.route('phone_verify', '/phone/verify', ('GET', 'POST'))
def phone_verify(req):
    blocked = guard(req)
    if blocked:
        return blocked
    error = ''
    phone = req.user.get('phone_norm') or req.user.get('phone') or ''
    verified = bool(req.company.get('phone_verified') or req.user.get('phone_verified'))
    if req.method == 'POST' and not verified:
        action = req.f('action') or ''
        ip = security.client_ip(req)
        if security.rate_exceeded(req.db, 'phone_otp', str(req.user['id']),
                                  ((3600, 5), (86400, 12))):
            error = T(req, 'rate_limited_generic')
        elif action == 'send':
            if not phone:
                error = T(req, 'phone_missing')
            elif not security.sms_configured():
                error = T(req, 'sms_not_configured')
            else:
                code = accounts.issue_phone_otp(req.db, req.user)
                if security.send_sms(phone, f'Your Sanadex verification code is {code}. '
                                           f'It expires in 10 minutes.'):
                    flash(req, T(req, 'otp_sent'), 'success')
                else:
                    error = T(req, 'otp_send_failed')
        elif action == 'verify':
            code = req.f('otp') or ''
            if accounts.verify_phone_otp(req.db, req.user, code):
                verified = True
                audit(req, 'verify_phone', 'users', req.user['id'])
                flash(req, T(req, 'phone_verified_msg'), 'success')
            else:
                error = T(req, 'otp_invalid')
        return render(req, 'phone_verify.html', title=T(req, 'phone_verification'),
                      phone=phone, verified=verified, error=error,
                      sms_ready=security.sms_configured())
    return render(req, 'phone_verify.html', title=T(req, 'phone_verification'),
                  phone=phone, verified=verified, error=error,
                  sms_ready=security.sms_configured())
