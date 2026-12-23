"""Checking a vCenter's certificate, against a real TLS server."""
import datetime as dt
import http.server
import ipaddress
import ssl
import threading
import urllib.error

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.models.vcenter import VCenterServer
from app.services.transfer import DatastoreSource
from app.services.vcenter import check_certificate, ssl_context, vcenter_service
from tests.test_security import c  # noqa: F401

NOW = dt.datetime.now(dt.timezone.utc)


def pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def issue(name, issuer=None, days=30, ip='127.0.0.1'):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    ca_cert, ca_key = issuer or (None, key)
    b = (x509.CertificateBuilder().subject_name(subject)
         .issuer_name(ca_cert.subject if ca_cert else subject).public_key(key.public_key())
         .serial_number(x509.random_serial_number())
         .not_valid_before(NOW - dt.timedelta(days=60)).not_valid_after(NOW + dt.timedelta(days=days))
         .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True))
    if issuer:
        b = b.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]), False)
    return b.sign(ca_key, hashes.SHA256()), key


CA = issue('Test CA')


@pytest.fixture
def serve(tmp_path):
    servers = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-Length', '4')
            self.end_headers()
            self.wfile.write(b'disk')

        def log_message(self, *a): pass

    def start(**kw):
        cert, key = issue('vcenter', CA, **kw)
        (tmp_path / 's.pem').write_text(pem(cert) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode())
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(tmp_path / 's.pem')
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv.server_port
    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


@pytest.mark.parametrize('kw, ca, reason', [
    ({}, True, None),
    ({}, False, 'issuer'),
    ({'days': -1}, True, 'expired'),
    ({'ip': '10.0.0.1'}, True, 'mismatch'),
])
def test_check(serve, kw, ca, reason):
    port = serve(**kw)
    ca = pem(CA[0]) if ca else None
    if reason is None:
        check_certificate('127.0.0.1', port, ca)
    else:
        with pytest.raises(ValueError, match=reason):
            check_certificate('127.0.0.1', port, ca)


def test_unreadable_ca():
    with pytest.raises(ValueError, match="can't be read"):
        ssl_context(True, 'hello')


def test_unreachable_server_says_nothing_about_its_certificate():
    check_certificate('127.0.0.1', 1, None)


def test_disk_copies_check_the_certificate(serve):
    url = f'https://127.0.0.1:{serve()}'

    def read(ctx):
        with DatastoreSource(url, '', 'dc', ctx).open('[ds] a/b') as r:
            return r.read()
    assert read(ssl_context(True, pem(CA[0]))) == read(ssl_context(False)) == b'disk'
    with pytest.raises(urllib.error.URLError, match='CERTIFICATE_VERIFY_FAILED'):
        read(ssl_context(True))


async def test_settings_that_would_break_every_backup_are_refused(c, serve):  # noqa: F811
    port, url = serve(), '/api/admin/vcenter-servers'
    h = await c.headers('boss')
    body = dict(name='v', host='127.0.0.1', port=port, username='u', password='p')
    r = await c.http.post(url, json=body, headers=h)
    assert r.status_code == 400 and 'not accepted' in r.json()['detail']
    r = await c.http.post(url, json={**body, 'ssl_verify': False}, headers=h)
    assert r.status_code == 201
    one = f"{url}/{r.json()['id']}"
    vcenter_service._connections[r.json()['id']] = object()
    assert (await c.http.put(one, json={'ssl_verify': True}, headers=h)).status_code == 400
    assert r.json()['id'] in vcenter_service._connections
    async with c.sessions() as db:
        assert not (await db.get(VCenterServer, r.json()['id'])).ssl_verify
    r = await c.http.put(one, json={'ssl_verify': True, 'ca_certificate': pem(CA[0])}, headers=h)
    assert r.status_code == 200 and r.json()['id'] not in vcenter_service._connections
