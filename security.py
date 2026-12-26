# -*- coding: utf-8 -*-
"""Sanadex.wanis.online - authentication and abuse-prevention primitives.

Everything here is standard-library only, matching the rest of the product.
The goal is to fail closed: when a verification provider is not configured,
the protected action is refused rather than silently downgraded.
"""
import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

import framework
from framework import SECRET

BASE = os.path.dirname(os.path.abspath(__file__))
COMMON_PASSWORD_FILE = os.path.join(BASE, 'common_passwords.txt')

try:
    with open(COMMON_PASSWORD_FILE, 'r', encoding='utf-8', errors='ignore') as _fh:
        COMMON_PASSWORDS = {line.strip().lower() for line in _fh if line.strip()}
except OSError:
    COMMON_PASSWORDS = set()


# --------------------------------------------------------------------------- #
# identity normalisation and passwords
# --------------------------------------------------------------------------- #
EMAIL_RE = re.compile(r'^[^@\s<>]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}$')
USERNAME_RE = re.compile(r'^[a-z0-9_.-]{3,32}$')


def normalise_email(value):
    email = (value or '').strip().lower()
    return email if EMAIL_RE.match(email) and len(email) <= 254 else ''


def normalise_phone(value, country_code=None):
    """Return an E.164-ish number, or '' when it is clearly not a phone."""
    raw = (value or '').strip()
    if not raw:
        return ''
    digits = re.sub(r'\D', '', raw)
    if not digits:
        return ''
    cc = (country_code or os.environ.get('SANADEX_COUNTRY_CODE') or '20').strip().lstrip('+')
    if raw.startswith('+'):
        out = '+' + digits
    elif raw.startswith('00'):
        out = '+' + digits[2:]
    elif digits.startswith('0') and cc:
        out = '+' + cc + digits[1:]
    elif len(digits) >= 10:
        out = '+' + digits
    else:
        return ''
    national = out[1:]
    return out if 10 <= len(national) <= 15 else ''


def mask_email(value):
    email = (value or '').strip()
    if '@' not in email:
        return email
    local, domain = email.split('@', 1)
    return (local[:1] + '***@' + domain) if local else '***@' + domain


def mask_phone(value):
    value = value or ''
    return (value[:4] + '***' + value[-3:]) if len(value) >= 8 else value


def password_problem(password, username='', email=''):
    """Return an error key, or '' when the password is acceptable."""
    password = password or ''
    if len(password) < 10:
        return 'password_min_length'
    if len(password) > 200:
        return 'password_too_long'
    if not re.search(r'[^\W\d_]', password, re.UNICODE) or not re.search(r'\d', password):
        return 'password_letters_digits'
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS:
        return 'password_common'
    return ''


# --------------------------------------------------------------------------- #
# signed tokens / one-time secrets
# --------------------------------------------------------------------------- #
def digest(value):
    return hmac.new(SECRET.encode('utf-8'), ('token:' + str(value or '')).encode('utf-8'),
                    hashlib.sha256).hexdigest()


def new_token():
    return secrets.token_urlsafe(32)


def token_digest(token):
    return digest(token)


def recovery_code():
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return '-'.join(''.join(secrets.choice(alphabet) for _ in range(5)) for _ in range(2))


def totp_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip('=')


def totp_at(secret, when=None, step=30, digits=6):
    key = base64.b32decode(secret + '=' * ((8 - len(secret) % 8) % 8))
    counter = int((when if when is not None else time.time()) // step)
    msg = struct.pack('>Q', counter)
    raw = hmac.new(key, msg, hashlib.sha1).digest()
    offset = raw[-1] & 0x0F
    value = (struct.unpack('>I', raw[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return f'{value:0{digits}d}'


def totp_verify(secret, code, window=1):
    code = re.sub(r'\s+', '', str(code or ''))
    if not re.match(r'^\d{6}$', code) or not secret:
        return False
    now = time.time()
    for offset in range(-window, window + 1):
        if hmac.compare_digest(totp_at(secret, now + offset * 30), code):
            return True
    return False


def totp_uri(secret, username, issuer='Sanadex.wanis.online'):
    label = urllib.parse.quote(f'{issuer}:{username}')
    params = urllib.parse.urlencode({'secret': secret, 'issuer': issuer, 'algorithm': 'SHA1',
                                     'digits': 6, 'period': 30})
    return f'otpauth://totp/{label}?{params}'


# --------------------------------------------------------------------------- #
# rate limiting (persisted so multiple workers share the counters)
# --------------------------------------------------------------------------- #
def rate_event(conn, bucket, key, company_id=0):
    conn.execute('INSERT INTO rate_events(bucket,key,ts,company_id) VALUES(?,?,?,?)',
                 (bucket[:80], str(key)[:180], time.time(), int(company_id or 0)))
    conn.commit()


def rate_exceeded(conn, bucket, key, limits, company_id=0):
    """Record one event then return '' or a wait reason.

    ``limits`` is an iterable of ``(window_seconds, maximum_events)``.
    The caller must treat a non-empty result as a rejection.
    """
    rate_event(conn, bucket, key, company_id)
    now = time.time()
    for window, maximum in limits:
        count = conn.execute(
            'SELECT COUNT(*) FROM rate_events WHERE bucket=? AND key=? AND ts>=?',
            (bucket[:80], str(key)[:180], now - int(window))).fetchone()[0]
        if count > int(maximum):
            return f'{bucket}:{int(window)}:{int(maximum)}'
    # Opportunistic cleanup keeps the table small.
    try:
        conn.execute('DELETE FROM rate_events WHERE ts<?', (now - 8 * 86400,))
    except Exception:
        pass
    conn.commit()
    return ''


# --------------------------------------------------------------------------- #
# client address + device fingerprint
# --------------------------------------------------------------------------- #
def client_ip(req):
    trust = str(os.environ.get('SANADEX_TRUST_PROXY') or '').lower() in ('1', 'true', 'yes', 'on')
    peer = req.environ.get('REMOTE_ADDR') or ''
    if not trust and peer:
        # A reverse proxy on the same host/private network is trusted by
        # default; a directly exposed public peer is not.
        try:
            parsed_peer = ipaddress.ip_address(peer)
            trust = bool(parsed_peer.is_private or parsed_peer.is_loopback)
        except ValueError:
            pass
    if trust:
        cf = (req.environ.get('HTTP_CF_CONNECTING_IP') or '').split(',')[0].strip()
        xff = (req.environ.get('HTTP_X_FORWARDED_FOR') or '').split(',')[0].strip()
        real = (req.environ.get('HTTP_X_REAL_IP') or '').strip()
        ip = cf or xff or real
        if ip:
            try:
                return str(ipaddress.ip_address(ip))
            except ValueError:
                pass
    addr = peer
    try:
        return str(ipaddress.ip_address(addr))
    except ValueError:
        return addr[:64]


def ip_prefix(ip):
    try:
        parsed = ipaddress.ip_address(ip)
        if parsed.version == 4:
            return str(ipaddress.ip_network(str(parsed) + '/24', strict=False))
        return str(ipaddress.ip_network(str(parsed) + '/64', strict=False))
    except ValueError:
        return (ip or '')[:24]


FINGERPRINT_VERSION = 'signup-v2:'


def signup_fingerprint(user_agent, accept_language, ip_prefix_value):
    """Stable trial fingerprint: User-Agent, Accept-Language and /24 only.

    The signed device cookie is deliberately excluded.  Clearing the cookie or
    changing device_id must not create a new trial identity.  The IP prefix is
    one hash input, never a block by itself.
    """
    material = '|'.join(((user_agent or '')[:300], (accept_language or '')[:120],
                         (ip_prefix_value or '')))
    return hmac.new(SECRET.encode('utf-8'), (FINGERPRINT_VERSION + material).encode('utf-8'),
                    hashlib.sha256).hexdigest()


def device_fingerprint(req):
    return signup_fingerprint(req.environ.get('HTTP_USER_AGENT') or '',
                              req.environ.get('HTTP_ACCEPT_LANGUAGE') or '',
                              ip_prefix(client_ip(req)))


# --------------------------------------------------------------------------- #
# Cloudflare Turnstile
# --------------------------------------------------------------------------- #
def turnstile_keys():
    site = (os.environ.get('SANADEX_TURNSTILE_SITE_KEY') or '').strip()
    secret = (os.environ.get('SANADEX_TURNSTILE_SECRET_KEY') or '').strip()
    return (site, secret) if (site and secret) else ('', '')


def verify_turnstile(token, remote_ip=''):
    _site, secret = turnstile_keys()
    if not secret:
        return False
    if not token:
        return False
    payload = urllib.parse.urlencode({
        'secret': secret, 'response': token, 'remoteip': remote_ip or ''}).encode()
    request = urllib.request.Request(
        'https://challenges.cloudflare.com/turnstile/v0/siteverify',
        data=payload, method='POST',
        headers={'Content-Type': 'application/x-www-form-urlencoded'})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            data = __import__('json').loads(response.read().decode('utf-8', 'replace') or '{}')
        return bool(data.get('success'))
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# SMS (Twilio) - optional, but enforced phone verification needs a provider.
# --------------------------------------------------------------------------- #
def sms_configured():
    return all(os.environ.get(key) for key in (
        'SANADEX_TWILIO_ACCOUNT_SID', 'SANADEX_TWILIO_AUTH_TOKEN', 'SANADEX_TWILIO_FROM'))


def send_sms(phone, text):
    if not sms_configured():
        return False
    sid = os.environ['SANADEX_TWILIO_ACCOUNT_SID']
    token = os.environ['SANADEX_TWILIO_AUTH_TOKEN']
    sender = os.environ['SANADEX_TWILIO_FROM']
    url = f'https://api.twilio.com/2010-04-01/Accounts/{urllib.parse.quote(sid)}/Messages.json'
    payload = urllib.parse.urlencode({'To': phone, 'From': sender, 'Body': (text or '')[:300]}).encode()
    token_b64 = base64.b64encode(f'{sid}:{token}'.encode()).decode()
    request = urllib.request.Request(
        url, data=payload, method='POST',
        headers={'Authorization': 'Basic ' + token_b64,
                 'Content-Type': 'application/x-www-form-urlencoded'})
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return bool(response.status in (200, 201))
    except Exception:
        return False


def new_otp():
    return f'{secrets.randbelow(1000000):06d}'


# --------------------------------------------------------------------------- #
# server-side session records
# --------------------------------------------------------------------------- #
SESSION_DAYS = int(os.environ.get('SANADEX_SESSION_DAYS', '7') or 7)
SESSION_IDLE_HOURS = int(os.environ.get('SANADEX_SESSION_IDLE_HOURS', '12') or 12)


def create_session(conn, req, user):
    sid = new_token()
    now = time.time()
    company_id = int(user.get('company_id') or 1)
    conn.execute(
        'INSERT INTO user_sessions(user_id,company_id,token_hash,created_at,last_seen,'
        'expires_at,revoked_at,ip,user_agent) VALUES(?,?,?,?,?,?,?,?,?)',
        (int(user['id']), company_id, token_digest(sid), now, now, now + SESSION_DAYS * 86400,
         0, client_ip(req)[:80], (req.environ.get('HTTP_USER_AGENT') or '')[:300]))
    conn.commit()
    return sid


def validate_session(conn, req):
    """Bind the signed cookie to a live, server-side session row."""
    sid = (req.session or {}).get('sid')
    uid = (req.session or {}).get('uid')
    if not sid or not uid:
        return False
    row = conn.execute(
        'SELECT * FROM user_sessions WHERE token_hash=? AND user_id=? AND revoked_at=0 '
        'ORDER BY id DESC LIMIT 1', (token_digest(sid), int(uid))).fetchone()
    if not row:
        return False
    now = time.time()
    try:
        if float(row['expires_at'] or 0) <= now:
            return False
        if SESSION_IDLE_HOURS > 0 and float(row['last_seen'] or 0) + SESSION_IDLE_HOURS * 3600 < now:
            return False
    except (TypeError, ValueError):
        return False
    # Refresh at most once a minute to keep write traffic low.
    if now - float(row['last_seen'] or 0) > 60:
        conn.execute('UPDATE user_sessions SET last_seen=? WHERE id=?', (now, row['id']))
        conn.commit()
    return True


def revoke_session(conn, req):
    sid = (req.session or {}).get('sid')
    if sid:
        conn.execute('UPDATE user_sessions SET revoked_at=? WHERE token_hash=?',
                     (time.time(), token_digest(sid)))
        conn.commit()


def revoke_all_sessions(conn, user_id, except_session=None):
    now = time.time()
    if except_session:
        conn.execute('UPDATE user_sessions SET revoked_at=? WHERE user_id=? AND token_hash<>? '
                     'AND revoked_at=0',
                     (now, int(user_id), token_digest(except_session)))
    else:
        conn.execute('UPDATE user_sessions SET revoked_at=? WHERE user_id=? AND revoked_at=0',
                     (now, int(user_id)))


def session_rows(conn, user_id):
    return conn.execute(
        'SELECT * FROM user_sessions WHERE user_id=? ORDER BY last_seen DESC LIMIT 30',
        (int(user_id),)).fetchall()
