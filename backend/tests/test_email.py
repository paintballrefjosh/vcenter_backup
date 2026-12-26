"""Sending email, against a small mail server."""
import socket
import ssl
import subprocess
import threading

import pytest

from app.models.settings import GeneralSetting
from tests.test_security import c  # noqa: F401

URL = '/api/admin/settings/test-email'
KEYS = ['host', 'port', 'from', 'sender', 'username', 'password', 'verify_certificate']


class MailServer:
    """Takes mail for anyone except nobody@; one connection at a time."""
    def __init__(self):
        self.mail, self.offer, self.tls, self.secure = [], [], None, None
        self.sock = socket.create_server(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                self.talk(conn)
            except OSError:  # hung up, or refused the certificate
                pass
            conn.close()

    def talk(self, conn, greet=True):
        self.secure = isinstance(conn, ssl.SSLSocket)
        with conn, conn.makefile('rb') as f:
            if greet:
                conn.sendall(b'220 hi\r\n')
            while line := f.readline():
                word = line[:4].upper()
                if word == b'EHLO':
                    offer = [] if self.secure else self.offer
                    lines = ['hi', *offer]
                    reply = ''.join(f"250{'-' if i < len(lines) - 1 else ' '}{x}\r\n"
                                    for i, x in enumerate(lines)).encode()
                elif word == b'STAR':
                    conn.sendall(b'220 go\r\n')
                    return self.talk(self.tls.wrap_socket(conn, server_side=True), greet=False)
                elif word == b'RCPT' and b'nobody@' in line:
                    reply = b'550 5.1.1 No such user\r\n'
                elif word == b'DATA':
                    conn.sendall(b'354 go\r\n')
                    self.mail.append(b''.join(iter(f.readline, b'.\r\n')).decode())
                    reply = b'250 ok\r\n'
                else:
                    reply = b'221 bye\r\n' if word == b'QUIT' else b'250 ok\r\n'
                conn.sendall(reply)
                if word == b'QUIT':
                    break


@pytest.fixture
async def mail(c):  # noqa: F811
    c.server = MailServer()

    async def use(**kw):
        async with c.sessions() as db:
            for k, v in kw.items():
                await db.merge(GeneralSetting(id=101 + KEYS.index(k), key=f'smtp_{k}', value=str(v)))
            await db.commit()

    async def send(to='josh@example.com', user='boss'):
        r = await c.http.post(URL, json={'to': to}, headers=await c.headers(user))
        return r.status_code, r.json().get('detail') if r.content else None
    c.use, c.send = use, send
    yield c
    c.server.sock.close()


async def test_sends(mail):
    await mail.use(host='127.0.0.1', port=mail.server.port, sender='', **{'from': 'Backups <app@example.com>'})
    assert await mail.send('a@example.com, b@example.com') == (204, None)
    message, = mail.server.mail
    assert 'Subject: Test email' in message and 'To: a@example.com, b@example.com' in message
    assert '\nDate: ' in message and '@example.com>' in message.split('Message-ID: ')[1].splitlines()[0]


async def test_only_admins_and_valid_addresses(mail):
    assert (await mail.send(user='viewer'))[0] == 403
    for bad in ('', 'josh', 'a@b.c\nBcc: x@y.z', 'a@b.c d@e.f', 'a@b.c,'):
        assert (await mail.send(bad))[0] == 422, bad
    assert await mail.send() == (400, 'no SMTP server is set in General settings')


async def test_says_what_is_wrong(mail):
    port = mail.server.port
    await mail.use(host='127.0.0.1', port=port, **{'from': 'app@example.com'})
    assert await mail.send('nobody@example.com') == (
        400, 'the server refused nobody@example.com (550 5.1.1 No such user)')
    # One of two refused: the other is still sent
    code, detail = await mail.send('a@example.com,nobody@example.com')
    assert code == 400 and 'refused nobody@' in detail and len(mail.server.mail) == 1
    await mail.use(username='josh')
    assert 'offers no encryption' in (await mail.send())[1]
    await mail.use(username='', port='abc')
    assert (await mail.send())[1] == 'smtp_port must be a number'
    await mail.use(port=1)
    assert 'refused the connection' in (await mail.send())[1]
    await mail.use(host='no-such-host.invalid.')  # the dot: don't add the network's own domain
    assert 'was not found' in (await mail.send())[1]


async def test_self_signed_certificate(mail, tmp_path):
    cert, key = tmp_path / 'c.pem', tmp_path / 'k.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2', '-subj', '/CN=other',
                    '-keyout', key, '-out', cert], check=True, capture_output=True)
    mail.server.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    mail.server.tls.load_cert_chain(cert, key)
    mail.server.offer = ['STARTTLS']
    await mail.use(host='127.0.0.1', port=mail.server.port, **{'from': 'app@example.com'})
    for value in (None, 'true', ''):                    # checked unless it is turned off
        if value is not None:
            await mail.use(verify_certificate=value)
        code, why = await mail.send()
        assert code == 400 and 'was not accepted' in why and 'smtp_verify_certificate' in why
    assert mail.server.mail == []
    await mail.use(verify_certificate='false')
    assert await mail.send() == (204, None)
    assert mail.server.secure and len(mail.server.mail) == 1


def test_reasons():
    import smtplib
    import ssl

    from app.services.alerts import _explain
    smtp = {'smtp_host': 'mail', 'smtp_port': '587'}
    login = _explain(smtplib.SMTPAuthenticationError(535, b'5.7.8 Bad\nlogin'), smtp)
    assert login == 'mail:587 refused the username or password (535 5.7.8 Bad login)'
    assert 'did not answer' in _explain(TimeoutError(), smtp)
    assert '465' in _explain(ssl.SSLError(1, 'wrong version number'), smtp)
    assert '465' in _explain(smtplib.SMTPServerDisconnected('x'), smtp)
