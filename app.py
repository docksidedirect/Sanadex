# -*- coding: utf-8 -*-
"""Sanadex.wanis.online - application entry point (WSGI).

Run with:  python app.py        (or run.bat / run.sh)
Then open: http://localhost:8000 and sign in with the generated administrator
password printed on first start (or pinned with SANADEX_ADMIN_PASSWORD).
"""
import hmac
import os
import re
import secrets
import sys
import threading
import time
import traceback
from urllib.parse import urlsplit

try:
    import envfile
    envfile.load(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))
except Exception:
    pass

import core
import db
import license as license_lib
import security
import telegram_bot
from framework import (APP_NAME, Request, Response, not_found, redirect, router,
                       static_response, url_for)

# Importing the view modules registers every route.
import crud  # noqa: F401  (declarative CRUD screens)
import views_hr  # noqa: F401
import views_auth  # noqa: F401
import views_main  # noqa: F401
import views_money  # noqa: F401
import views_reports  # noqa: F401
import views_sales  # noqa: F401
import views_stock  # noqa: F401

BASE = core.BASE
STATIC_DIR = os.path.join(BASE, 'static')
VERSION = '3.0'
_ready = {'path': None}
_db_lock = threading.Lock()
_last_backup_check = {'ts': 0.0}


def ensure_database():
    if _ready['path'] == db.DB_PATH:
        return
    with _db_lock:
        if _ready['path'] != db.DB_PATH:
            db.init_db()
            _ready['path'] = db.DB_PATH
            telegram_bot.start()


TRIAL_EXEMPT_PREFIXES = ('/static/', '/uploads/', '/lang/', '/theme/', '/signup',
                         '/verify-email/', '/reset-password/', '/forgot-password')
TRIAL_EXEMPT_PATHS = {'/login', '/logout', '/healthz', '/license', '/profile', '/favicon.ico',
                      '/signup', '/security', '/phone/verify', '/resend-verification',
                      '/forgot-password'}
PUBLIC_PATHS = {'/login', '/signup', '/logout', '/healthz', '/favicon.ico',
                '/forgot-password', '/reset-password', '/resend-verification'}
PUBLIC_PREFIXES = ('/static/', '/uploads/', '/lang/', '/theme/', '/signup',
                   '/verify-email/', '/reset-password/', '/forgot-password')
MUTATING_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}


def _trial_exempt(path):
    if path in TRIAL_EXEMPT_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in TRIAL_EXEMPT_PREFIXES)


SECURITY_HEADERS = (
    ('X-Content-Type-Options', 'nosniff'),
    ('X-Frame-Options', 'DENY'),
    ('Referrer-Policy', 'strict-origin-when-cross-origin'),
    ('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), payment=(), usb=(), '
                           'interest-cohort=()'),
    ('Cross-Origin-Opener-Policy', 'same-origin'),
    ('Cross-Origin-Resource-Policy', 'same-origin'),
    ('X-Permitted-Cross-Domain-Policies', 'none'),
)


def _csp(req):
    nonce = getattr(req, 'csp_nonce', '')
    return (
        f"default-src 'self'; script-src 'self' 'nonce-{nonce}' "
        "https://challenges.cloudflare.com; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "font-src 'self'; connect-src 'self' https://challenges.cloudflare.com; "
        "frame-src https://challenges.cloudflare.com; media-src 'self'; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'")


def _apply_security_headers(req, response):
    present = {name.lower() for name, _value in response.headers}
    for name, value in SECURITY_HEADERS:
        if name.lower() not in present:
            response.headers.append((name, value))
    if 'content-security-policy' not in present:
        response.headers.append(('Content-Security-Policy', _csp(req)))
    if req.is_https() and 'strict-transport-security' not in present:
        response.headers.append(('Strict-Transport-Security',
                                 'max-age=31536000; includeSubDomains'))


FORM_TAG = re.compile(r'<form\b[^>]*>', re.IGNORECASE)
SCRIPT_TAG = re.compile(r'<script\b[^>]*>', re.IGNORECASE)
META_TAG = re.compile(r'<meta\b[^>]*>', re.IGNORECASE)


def _harden_html(req, response):
    """Inject CSRF fields and CSP nonces into rendered HTML.

    Templates never have to remember either token, so a newly added form is
    protected by default instead of relying on a developer checklist.
    """
    headers = {name.lower(): value for name, value in response.headers}
    if 'text/html' not in (headers.get('content-type') or '').lower():
        return
    token = (req.session or {}).get('csrf') or ''
    nonce = getattr(req, 'csp_nonce', '')
    try:
        body = response.body.decode('utf-8')
    except Exception:
        return

    if token and 'name="csrf-token"' not in body:
        meta = f'<meta name="csrf-token" content="{token}">'
        if '<head>' in body.lower():
            body = re.sub(r'(?i)(<head\b[^>]*>)', r'\1' + meta, body, count=1)
    if token:
        def add_csrf(match):
            tag = match.group(0)
            if not re.search(r'\bmethod\s*=\s*["\']?post\b', tag, re.IGNORECASE):
                return tag
            if 'name="csrf_token"' in body:
                # The token is inserted once per form below; checking the whole
                # body here would be wrong when only one form exists.
                pass
            return (tag + '<input type="hidden" name="csrf_token" value="'
                    + token + '">')
        body = FORM_TAG.sub(add_csrf, body)

    if nonce:
        def add_nonce(match):
            tag = match.group(0)
            if re.search(r'\bnonce\s*=', tag, re.IGNORECASE):
                return tag
            return re.sub(r'^<script\b', f'<script nonce="{nonce}"', tag,
                          count=1, flags=re.IGNORECASE)
        body = SCRIPT_TAG.sub(add_nonce, body)
    response.body = body.encode('utf-8')


def _csrf_valid(req):
    if req.method not in MUTATING_METHODS:
        return True
    expected = (req.session or {}).get('csrf') or ''
    supplied = (req.f('csrf_token') if req.method and req.form else '') or \
        (req.environ.get('HTTP_X_CSRF_TOKEN') or '')
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


def _csrf_failure():
    return Response(
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        '<title>419 · Session expired</title><div style="font:15px system-ui;padding:40px">'
        '419 — Request rejected: missing or invalid security token.<br>'
        'انتهت صلاحية الجلسة أو أن رمز الحماية غير صالح. حدّث الصفحة وحاول مرة أخرى.'
        '</div>', '419 Authentication Timeout')


def _same_origin(req):
    """Reject browser POSTs coming from another origin (CSRF defence in depth)."""
    if req.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return True
    source = req.environ.get('HTTP_ORIGIN') or req.environ.get('HTTP_REFERER') or ''
    if not source:
        return True  # non-browser clients and forms without Origin
    hosts = []
    trust = str(os.environ.get('SANADEX_TRUST_PROXY') or '').lower() in ('1', 'true', 'yes', 'on')
    headers = ('HTTP_X_FORWARDED_HOST', 'HTTP_HOST') if trust else ('HTTP_HOST',)
    for header in headers:
        for part in (req.environ.get(header) or '').split(','):
            part = part.strip().lower()
            if part:
                hosts.append(part)
    if not hosts:
        return False
    try:
        return urlsplit(source).netloc.lower() in hosts
    except ValueError:
        return False

def _serve_static(path):
    name = os.path.basename(path)
    if not name or name.startswith('.'):
        return not_found()
    return static_response(os.path.join(STATIC_DIR, name))


def _serve_upload(path):
    name = os.path.basename(path)
    full = os.path.join(db.UPLOAD_DIR, name)
    if not os.path.isfile(full):
        return not_found()
    content_type = 'application/octet-stream'
    lowered = name.lower()
    for ext, ctype in (('.png', 'image/png'), ('.jpg', 'image/jpeg'), ('.jpeg', 'image/jpeg'),
                       ('.gif', 'image/gif'), ('.webp', 'image/webp'), ('.svg', 'image/svg+xml'),
                       ('.ico', 'image/x-icon')):
        if lowered.endswith(ext):
            content_type = ctype
            break
    headers = [('Content-Type', content_type),
               ('Cache-Control', 'public, max-age=600'),
               ('X-Content-Type-Options', 'nosniff')]
    if lowered.endswith('.svg'):
        # Uploaded SVG must never execute scripts in the app origin.
        headers.append(('Content-Security-Policy',
                        "sandbox; default-src 'none'; style-src 'unsafe-inline'"))
    with open(full, 'rb') as fh:
        return Response(fh.read(), '200 OK', headers)


def _error_page(req, exc):
    detail = ''
    if os.environ.get('SANADEX_DEBUG') and req.user and (req.user or {}).get('is_admin'):
        detail = traceback.format_exc()
    try:
        response = core.render(req, 'error.html', http_status='500 Internal Server Error',
                               title=core.T(req, 'server_error'),
                               message=core.T(req, 'server_error'), code='500', detail=detail)
        response.headers.append(('Cache-Control', 'no-store'))
    except Exception:
        response = Response('<!doctype html><meta charset="utf-8"><h1>500</h1>',
                            '500 Internal Server Error')
    return response


def application(environ, start_response):
    ensure_database()
    req = Request(environ)
    req.csp_nonce = secrets.token_urlsafe(18)
    req.audit_count = 0
    if not req.session.get('csrf'):
        req.session['csrf'] = secrets.token_urlsafe(32)
    response = None
    conn = None
    request_failed = False
    try:
        if req.method in MUTATING_METHODS and not _csrf_valid(req):
            response = _csrf_failure()
        elif req.path.startswith('/static/'):
            response = _serve_static(req.path)
        elif req.path.startswith('/uploads/'):
            response = _serve_upload(req.path)
        elif req.path == '/favicon.ico':
            response = _serve_static('/static/favicon.svg')
        else:
            conn = db.connect()
            conn.defer_commit = True
            req.db = conn
            req.company = {}
            user_id = req.session.get('uid')
            if user_id:
                # Authentication is backed by a revocable server-side session
                # record, not just by the signed cookie.
                if not security.validate_session(conn, req):
                    req.session.pop('uid', None)
                    req.session.pop('sid', None)
                    user = None
                else:
                    user = db.one(conn, 'SELECT * FROM users WHERE id=? AND active=1',
                                  (user_id,))
                if user:
                    company_id = int(user.get('company_id') or 0)
                    is_platform_admin = bool(user.get('is_admin'))
                    if is_platform_admin:
                        # Platform operators need cross-company licence/support
                        # access; every normal user is hard-scoped below.
                        conn.set_tenant(1, platform_admin=True)
                    elif not company_id or user.get('legacy_shared'):
                        user = None
                    else:
                        conn.set_tenant(company_id, platform_admin=False)
                if user:
                    if not req.user:
                        req.user = user
                    req.user['perms'] = {}
                    if user.get('role_id') and not user.get('is_admin'):
                        role = db.one(conn, 'SELECT * FROM roles WHERE id=? AND company_id=?',
                                      (user['role_id'], user.get('company_id') or 0))
                        if role:
                            req.user['perms'] = role
                    req.user = user
                else:
                    req.session.pop('uid', None)
                    req.session.pop('sid', None)
                    if req.user is None:
                        req.company = db.one(conn, 'SELECT * FROM company WHERE id=1') or {}
            if req.user and not req.user.get('is_admin') and not req.company:
                # Views are installed, so this reads the tenant's own row.
                company = db.one(conn, 'SELECT * FROM company WHERE id=1') or {}
                req.company = company
                if not company or (company.get('status') or 'active') not in ('active', 'trialing'):
                    response = core.render(req, 'error.html', http_status='403 Forbidden',
                                           title=core.T(req, 'forbidden'),
                                           message=core.T(req, 'account_not_active'),
                                           code='403')
            if not req.company:
                req.company = db.one(conn, 'SELECT * FROM company WHERE id=1') or {}
            # A legacy session in a suspended company is not allowed to continue.
            if req.user and not response and not req.user.get('is_admin'):
                if (req.company.get('status') or 'active') not in ('active', 'trialing'):
                    response = core.render(req, 'error.html', http_status='403 Forbidden',
                                           title=core.T(req, 'forbidden'),
                                           message=core.T(req, 'account_not_active'),
                                           code='403')
                elif not req.user.get('email_verified'):
                    req.session.pop('uid', None)
                    req.session.pop('sid', None)
                    req.user = None
            if req.user and not req.user.get('is_admin') and not response:
                # Company-level trial/account clock.  Existing paid accounts
                # are still licensed through their owner's subscription.
                if not req.company.get('trial_started') and not req.user.get('licensed'):
                    # New companies start their clock at email verification;
                    # verification is already required before login.
                    pass
                trial = license_lib.user_state(conn, req.user, req.company)
                if trial['state'] == 'trial_expired' and not _trial_exempt(req.path):
                    response = core.render(req, 'trial_expired.html',
                                           http_status='403 Forbidden',
                                           title=core.T(req, 'license_trial_expired'),
                                           lic=trial)
                if response is None and req.user.get('must_change_password') \
                        and not (req.path in ('/profile', '/logout', '/security', '/login')
                                 or req.path.startswith(('/lang/', '/theme/', '/static/',
                                                         '/uploads/'))):
                    core.flash(req, core.T(req, 'must_change_password'), 'warning')
                    response = redirect(url_for('profile'), req)
                if response is None and req.user.get('require_2fa') \
                        and not req.user.get('totp_enabled') \
                        and not req.user.get('must_change_password') \
                        and not req.user.get('is_admin') \
                        and not (req.path in ('/profile', '/logout', '/security', '/login')
                                 or req.path.startswith(('/lang/', '/theme/', '/static/',
                                                         '/uploads/'))):
                    core.flash(req, core.T(req, 'must_enable_2fa'), 'warning')
                    response = redirect(url_for('security'), req)
            if not _same_origin(req):
                response = Response('<!doctype html><meta charset="utf-8"><title>403</title>'
                                    '<div style="font:15px system-ui;padding:40px">'
                                    'Cross-site request blocked / تم حظر الطلب</div>',
                                    '403 Forbidden')
            if response is not None:
                pass
            else:
                handler, kwargs, route_name, pattern = router.match(req.method, req.path)
                if not req.path.startswith(PUBLIC_PREFIXES) and req.path not in PUBLIC_PATHS \
                        and not req.user:
                    response = redirect(url_for('login'), req)
                elif handler is None:
                    response = not_found()
                else:
                    if req.user and time.time() - _last_backup_check['ts'] > 900:
                        _last_backup_check['ts'] = time.time()
                        # The backup uses separate connections; release any
                        # pending request transaction before it runs.
                        conn.force_commit()
                        db.maybe_auto_backup(conn)
                    response = handler(req, **kwargs) if kwargs else handler(req)
                    if response is None:
                        response = not_found()
            if conn is not None and req.method in MUTATING_METHODS and isinstance(response, Response) \
                    and response.status[:1] in ('2', '3') and not getattr(req, 'audit_count', 0):
                # Every state-changing request must leave a trace, even when a
                # feature forgot its own explicit audit() call.
                core.audit(req, 'request', (route_name if 'route_name' in locals() else 'route'),
                           0, f'{req.method} {req.path[:180]}')
    except RuntimeError as exc:  # startup guard (missing database) must be visible
        request_failed = True
        try:
            response = core.render(req, 'error.html', http_status='500 Internal Server Error',
                                   title=core.T(req, 'server_error'), code='500',
                                   message=str(exc).splitlines()[0],
                                   detail=str(exc))
        except Exception:
            response = Response(str(exc), '500 Internal Server Error')
    except Exception as exc:  # pragma: no cover - safety net
        request_failed = True
        response = _error_page(req, exc)
    finally:
        if conn is not None:
            try:
                if not request_failed and response is not None \
                        and str(getattr(response, 'status', ''))[:1] in ('2', '3'):
                    conn.force_commit()
                else:
                    conn.rollback()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass
    if not isinstance(response, Response):
        response = Response(str(response))
    _harden_html(req, response)
    response.set_cookie_header(req)
    _apply_security_headers(req, response)
    start_response(response.status, response.headers)
    return [response.body]


def main():
    from wsgiref.simple_server import WSGIRequestHandler, make_server
    db.init_db()
    telegram_bot.start()
    port = int(os.environ.get('PORT', '8000'))
    host = os.environ.get('HOST', '127.0.0.1')
    if not os.environ.get('SANADEX_SECRET') and host not in ('127.0.0.1', 'localhost'):
        raise SystemExit('SANADEX_SECRET must be set before exposing Sanadex on a network.')

    class Handler(WSGIRequestHandler):
        server_version = 'HTTPServer'
        sys_version = ''

        def log_message(self, *args):
            pass

    engine = 'Microsoft SQL Server' if db.DIALECT == 'mssql' else 'SQLite'
    print(f'  {APP_NAME} v{VERSION}')
    print(f'  Engine: {engine}')
    print(f'  Database: {db.DB_PATH}')
    print(f'  Running on http://localhost:{port}')
    print('  Login: admin (use the generated password printed on first start)')
    print('  Cannot sign in? close this window and run: python manage.py reset-admin')
    sys.stdout.flush()
    try:
        make_server(host, port, application, handler_class=Handler).serve_forever()
    except KeyboardInterrupt:
        print('\n  Stopped.')


if __name__ == '__main__':
    main()
