# -*- coding: utf-8 -*-
"""Small SMTP mailer (standard library only)."""
import os
import smtplib
import time
from email.message import EmailMessage

import security

BASE = os.path.dirname(os.path.abspath(__file__))
APP_NAME = 'Sanadex.wanis.online'


def smtp_config():
    host = (os.environ.get('SANADEX_SMTP_HOST') or '').strip()
    port = int(os.environ.get('SANADEX_SMTP_PORT') or 587)
    username = (os.environ.get('SANADEX_SMTP_USER') or '').strip()
    password = os.environ.get('SANADEX_SMTP_PASSWORD') or ''
    sender = (os.environ.get('SANADEX_SMTP_FROM') or username or '').strip()
    mode = (os.environ.get('SANADEX_SMTP_TLS') or '').strip().lower()
    if not mode:
        mode = 'ssl' if port == 465 else 'starttls'
    return {'host': host, 'port': port, 'username': username, 'password': password,
            'from': sender, 'mode': mode}


def configured():
    config = smtp_config()
    return bool(config['host'] and config['from'])


def debug_mode():
    return str(os.environ.get('SANADEX_MAIL_DEBUG') or '').lower() in ('1', 'true', 'yes', 'on')


def _write_debug(message):
    folder = os.environ.get('SANADEX_MAIL_DIR') or os.path.join(BASE, 'mail-outbox')
    os.makedirs(folder, exist_ok=True)
    name = f'mail-{int(time.time() * 1000)}-{os.getpid()}.eml'
    with open(os.path.join(folder, name), 'wb') as handle:
        handle.write(message.as_bytes())
    return True


def send(to_address, subject, body):
    """Send a plain-text mail. Return False rather than raising."""
    recipient = security.normalise_email(to_address)
    if not recipient:
        return False
    config = smtp_config()
    if debug_mode():
        message = EmailMessage()
        message['From'] = config['from'] or 'no-reply@sanadex.local'
        message['To'] = recipient
        message['Subject'] = subject
        message.set_content(body)
        return _write_debug(message)
    if not configured():
        return False
    message = EmailMessage()
    message['From'] = config['from']
    message['To'] = recipient
    message['Subject'] = subject
    message.set_content(body)
    try:
        if config['mode'] == 'ssl':
            server = smtplib.SMTP_SSL(config['host'], config['port'], timeout=15)
        else:
            server = smtplib.SMTP(config['host'], config['port'], timeout=15)
        with server:
            if config['mode'] == 'starttls':
                server.starttls()
            if config['username']:
                server.login(config['username'], config['password'])
            server.send_message(message)
        return True
    except Exception:
        return False


def public_url(req):
    value = (os.environ.get('SANADEX_PUBLIC_URL') or '').strip().rstrip('/')
    if value:
        return value
    scheme = 'https' if req.is_https() else 'http'
    trust = str(os.environ.get('SANADEX_TRUST_PROXY') or '').lower() in ('1', 'true', 'yes', 'on')
    host = ((req.environ.get('HTTP_X_FORWARDED_HOST') if trust else '')
            or req.environ.get('HTTP_HOST') or 'localhost:8000').split(',')[0].strip()
    return f'{scheme}://{host}'


def send_email_verification(req, user, token):
    link = f"{public_url(req)}/verify-email/{token}"
    body = (
        f"Welcome to {APP_NAME}\n\n"
        f"Hello {user.get('full_name') or user.get('username') or ''},\n\n"
        "Confirm this address to activate your 14-day trial:\n\n"
        f"{link}\n\n"
        "The link expires in 24 hours and can be used once. If you did not sign up, "
        "you can ignore this message.\n"
    )
    return send(user.get('email'), f'Verify your {APP_NAME} account', body)


def send_password_reset(req, user, token):
    link = f"{public_url(req)}/reset-password/{token}"
    body = (
        f"Hello {user.get('full_name') or user.get('username') or ''},\n\n"
        f"Use this one-time link to reset your {APP_NAME} password:\n\n"
        f"{link}\n\n"
        "The link expires in 30 minutes. If you did not request it, no action is needed.\n"
    )
    return send(user.get('email'), f'Reset your {APP_NAME} password', body)
