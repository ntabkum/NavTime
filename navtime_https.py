"""HTTPS for NavTime (part of the engine).

Browsers only allow the audio-thread timecode generator (AudioWorklet) on a secure page. NavTime
therefore serves HTTPS on a second port, next to the plain HTTP port.

The certificates are made on this computer, in NavTime's settings folder:
Your own certificate can be used instead: put custom.crt (the certificate, followed by any
intermediate certificates) and custom.key (its private key, without a password) in the same folder,
or point NAVA_TLS_CERT and NAVA_TLS_KEY at them.

    ca.crt / ca.key          NavTime's own certificate authority. Install ca.crt on a device to
                             remove its browser warning. It is name-constrained: it is only valid
                             for private network addresses and local names, not for web sites.
    server.crt / server.key  the certificate the server presents, reissued when an address is new
                             or it is about to expire
"""
import datetime
import ipaddress
import os
import re
import socket
import ssl
import threading
import time

try:
    from cheroot import wsgi
    from cheroot.server import HTTPConnection
    from cheroot.ssl.builtin import BuiltinSSLAdapter
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
except ImportError as exc:
    wsgi = None
    MISSING = str(exc)
else:
    MISSING = ""

CA_DAYS = 3650
SERVER_DAYS = 397
RENEW_DAYS = 30
WATCH_SECONDS = 60      # how often your own certificate files are checked for a renewal
PRIVATE_NETWORKS = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10",                                    # Tailscale
    "127.0.0.0/8", "169.254.0.0/16")]
LOCAL_SUFFIXES = ("localhost", "local", "ts.net")


def _host_name():
    name = socket.gethostname().split(".")[0].lower()
    return name if re.match(r"^[a-z0-9-]{1,63}$", name) else ""


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _write(path, data, private=False):
    tmp = path + ".tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(tmp, flags, 0o600 if private else 0o644), "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _pem_key(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _load(folder, stem):
    """(certificate, key), or None if missing, unreadable, mismatched or about to expire."""
    try:
        with open(os.path.join(folder, stem + ".crt"), "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())
        with open(os.path.join(folder, stem + ".key"), "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        if cert.public_key().public_numbers() != key.public_key().public_numbers():
            return None
        if cert.not_valid_after_utc - _now() < datetime.timedelta(days=RENEW_DAYS):
            return None
        return cert, key
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _builder(subject, issuer, public_key, days):
    return (x509.CertificateBuilder()
            .subject_name(subject).issuer_name(issuer).public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(_now() - datetime.timedelta(days=1))
            .not_valid_after(_now() + datetime.timedelta(days=days)))


def _usage(**on):
    names = ("digital_signature", "content_commitment", "key_encipherment", "data_encipherment",
             "key_agreement", "key_cert_sign", "crl_sign", "encipher_only", "decipher_only")
    return x509.KeyUsage(**{n: on.get(n, False) for n in names})


def _new_ca(folder):
    key = ec.generate_private_key(ec.SECP256R1())
    host = _host_name()
    subject = x509.Name([x509.NameAttribute(
        NameOID.COMMON_NAME, f"NavTime local CA ({host or 'this computer'})"[:64])])
    permitted = [x509.DNSName(n) for n in LOCAL_SUFFIXES + ((host,) if host else ())]
    permitted += [x509.IPAddress(n) for n in PRIVATE_NETWORKS]
    cert = (_builder(subject, subject, key.public_key(), CA_DAYS)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(_usage(key_cert_sign=True, crl_sign=True), critical=True)
            .add_extension(x509.NameConstraints(permitted, None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    _write(os.path.join(folder, "ca.key"), _pem_key(key), private=True)
    _write(os.path.join(folder, "ca.crt"), cert.public_bytes(serialization.Encoding.PEM))
    return cert, key


def _allowed(ca_cert, ips, names):
    """Keep only the addresses and names the CA is permitted to certify."""
    constraints = ca_cert.extensions.get_extension_for_class(x509.NameConstraints).value
    suffixes = [g.value for g in constraints.permitted_subtrees if isinstance(g, x509.DNSName)]
    sans = set()
    for ip in ips:
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if any(address in net for net in PRIVATE_NETWORKS):
            sans.add(x509.IPAddress(address))
    for name in names:
        name = name.strip(".").lower()
        if name and any(name == s or name.endswith("." + s) for s in suffixes):
            sans.add(x509.DNSName(name))
    return sans


def ensure_certificates(folder, ips, names):
    """Make or renew the certificates. Returns True if the server certificate changed."""
    os.makedirs(folder, exist_ok=True)
    ca = _load(folder, "ca") or _new_ca(folder)
    ca_cert, ca_key = ca
    host = _host_name()
    wanted = _allowed(ca_cert, list(ips) + ["127.0.0.1"],
                      list(names) + ["localhost"] + ([host, host + ".local"] if host else []))

    old = _load(folder, "server")
    kept = set()
    if old is not None:
        cert = old[0]
        try:
            cert.verify_directly_issued_by(ca_cert)
            have = set(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value)
        except Exception:
            have = set()
        if wanted <= have:
            return False
        kept = set(list(have)[:30])   # a laptop moving between networks keeps its earlier addresses

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "NavTime server")])
    cert = (_builder(subject, ca_cert.subject, key.public_key(), SERVER_DAYS)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(_usage(digital_signature=True), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName(sorted(wanted | kept, key=str)), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                           critical=False)
            .sign(ca_key, hashes.SHA256()))
    _write(os.path.join(folder, "server.key"), _pem_key(key), private=True)
    _write(os.path.join(folder, "server.crt"), cert.public_bytes(serialization.Encoding.PEM))
    return True


def _custom_host(cert, folder):
    """The name to put in the address and QR code for your own certificate."""
    host = os.environ.get("NAVA_TLS_HOST", "")
    if not host:
        try:
            with open(os.path.join(folder, "custom_host.txt"), encoding="utf-8-sig") as f:
                host = f.readline()
        except (OSError, UnicodeError):
            host = ""
    host = host.strip().lower()
    if re.match(r"^[a-z0-9.-]{1,253}$", host):
        return host
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return ""
    names = san.get_values_for_type(x509.DNSName)
    plain = [n for n in names if not n.startswith("*.")]
    if plain:
        return plain[0].lower()
    if names and _host_name():      # a wildcard: <computer name>.<domain>
        return _host_name() + names[0][1:].lower()
    # a certificate for an address, such as your WAN IP: a public address wins over a private one
    addresses = san.get_values_for_type(x509.IPAddress)
    for address in sorted(addresses, key=lambda a: not a.is_global):
        return f"[{address}]" if address.version == 6 else str(address)
    return ""


def load_custom(folder):
    """Your own certificate as (details, problem). (None, "") when there is none."""
    cert_path = os.environ.get("NAVA_TLS_CERT") or os.path.join(folder, "custom.crt")
    key_path = os.environ.get("NAVA_TLS_KEY") or os.path.join(folder, "custom.key")
    asked = os.environ.get("NAVA_TLS_CERT") or os.environ.get("NAVA_TLS_KEY")
    if not (asked or os.path.exists(cert_path) or os.path.exists(key_path)):
        return None, ""
    try:
        with open(cert_path, "rb") as f:
            cert = x509.load_pem_x509_certificates(f.read())[0]
        with open(key_path, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        spki = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        if cert.public_key().public_bytes(*spki) != key.public_key().public_bytes(*spki):
            return None, "the key does not belong to the first certificate in the file"
        if cert.not_valid_after_utc < _now():
            return None, f"it expired on {cert.not_valid_after_utc:%Y-%m-%d}"
        # the password callback stops OpenSSL from waiting at a prompt nobody can see
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_path, key_path, password=lambda: "")
    except TypeError:
        return None, "the private key is password protected"
    except (OSError, ValueError, IndexError) as exc:
        return None, f"the files could not be read ({exc.__class__.__name__}); both must be PEM"
    ips = set()
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        ips = {str(a) for a in san.get_values_for_type(x509.IPAddress)}
    except x509.ExtensionNotFound:
        pass
    return {"files": (cert_path, key_path), "ips": ips, "host": _custom_host(cert, folder)}, ""


if wsgi is not None:
    class _Adapter(BuiltinSSLAdapter):
        """The TLS handshake runs in the request's own thread, so a slow or silent
        device cannot hold up the others."""

        def wrap(self, sock):
            tls = self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
            return tls, {"wsgi.url_scheme": "https", "HTTPS": "on"}

    class _Connection(HTTPConnection):
        _shaken = False

        def communicate(self):
            if not self._shaken:
                try:
                    self.socket.do_handshake()
                except (OSError, ValueError):   # plain HTTP, refused certificate, or silence
                    return False                # close the connection
                self._shaken = True
            return super().communicate()

    class _Server(wsgi.Server):
        ConnectionClass = _Connection

        def error_log(self, msg="", level=20, traceback=False):
            # Refused certificates and dropped phones are normal. A windowed app also has no stderr.
            pass


class HttpsServer:
    def __init__(self, app, host, port, folder, addresses):
        """addresses() returns (ip list, dns name list) for the certificate."""
        self.app, self.host, self.port, self.folder = app, host, port, folder
        self.addresses = addresses
        self.ca_path = os.path.join(folder, "ca.crt")
        self._lock = threading.Lock()
        self._adapter = None
        self.custom = None      # details of your own certificate, when one is in use
        self.note = ""          # why your own certificate is not in use

    def url_host(self, ip):
        """The host to show for an adapter: the address itself, or your certificate's name."""
        if self.custom is None or ip in self.custom["ips"]:
            return ip
        return self.custom["host"] or ip

    def _files(self):
        if self.custom is not None:
            return self.custom["files"]
        return (os.path.join(self.folder, "server.crt"), os.path.join(self.folder, "server.key"))

    def start(self):
        os.makedirs(self.folder, exist_ok=True)
        self.custom, problem = load_custom(self.folder)
        if problem:
            self.note = f"Your certificate is not in use: {problem}."
        if self.custom is None:
            ensure_certificates(self.folder, *self.addresses())
        self._adapter = _Adapter(*self._files())
        server = _Server((self.host or "0.0.0.0", self.port), self.app,
                         numthreads=24, server_name="NavTime")
        server.ssl_adapter = self._adapter
        server.keep_alive_conn_limit = 100   # clients poll often: keep their connections open
        server.shutdown_timeout = 1
        server.prepare()
        threading.Thread(target=server.serve, daemon=True).start()
        self.server = server
        if self.custom is not None:
            threading.Thread(target=self._watch, daemon=True).start()

    def _stamp(self):
        try:
            return [os.stat(p).st_mtime_ns for p in self._files()]
        except OSError:
            return None

    def reload_custom(self):
        """Load your certificate again. A broken or half-copied file leaves the old one in use."""
        details, problem = load_custom(self.folder)
        if details is None:
            self.note = f"The new certificate is not in use: {problem or 'the files are gone'}."
            return False
        try:
            self._adapter.context.load_cert_chain(*details["files"], password=lambda: "")
        except (OSError, ValueError):
            return False
        self.custom, self.note = details, ""
        return True

    def _watch(self):
        """Pick up a renewed certificate without a restart."""
        seen = self._stamp()
        while True:
            time.sleep(WATCH_SECONDS)
            now = self._stamp()
            if now is not None and now != seen and self.reload_custom():
                seen = now

    def stop(self):
        """Needed on Ctrl+C: the server's threads would otherwise keep the process alive."""
        self.server.stop()

    def refresh(self):
        """Call when the computer's addresses may have changed."""
        if self.custom is not None:
            return             # your own certificate is yours to renew
        with self._lock:
            try:
                if ensure_certificates(self.folder, *self.addresses()):
                    self._adapter.context.load_cert_chain(*self._files())
            except (OSError, ValueError):
                pass   # keep serving with the certificate already loaded
