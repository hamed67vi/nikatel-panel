"""A SMALL ACME CLIENT (1.69.380): one certificate for one name from Let's Encrypt, proved over plain HTTP (http-01), nothing else of RFC 8555.

(The owner, 2026-12-23, of the page on which a customer of the gaming DNS registers the address of his line - until now plain HTTP on a bare address: "put it on this domain and make it secure".)

`issue(host, challenge)` asks for the certificate. `challenge(token, value)` is the caller's part: make `http://<host>/.well-known/acme-challenge/<token>` answer with `value` and come back when it
does; `challenge("", "")` takes it away again (always called at the end). The answer is the chain, a NEW key of the certificate, the key of the account (kept by the caller, so the next time the
same account asks) and the end of the certificate's life. The standard library and `cryptography` only; the one function that talks to the network is `_http`, which the tests replace."""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import time
import urllib.error
import urllib.request

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID

DIRECTORY = "https://acme-v02.api.letsencrypt.org/directory"
POLLS = 30          # looks at an authorization or an order ...
POLL_SECONDS = 2    # ... this far apart


class AcmeError(RuntimeError):
    pass


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _http(url: str, data: bytes | None = None, method: str | None = None) -> tuple[int, dict, bytes]:
    """One request. (status, headers with lower-case names, body) - also for an answer that says no."""
    if not url.startswith("https://"):
        raise AcmeError("the certificate authority named an address that is not https")

    req = urllib.request.Request(url, data=data, method=method or ("POST" if data is not None else "GET"), headers={"Content-Type": "application/jose+json", "User-Agent": "acme-min/1"})

    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(400_000)
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read(400_000)
    except (urllib.error.URLError, OSError) as e:
        raise AcmeError(f"the certificate authority was not reached: {e}") from e


def _load_key(pem: str | None):
    if pem:
        try:
            key = serialization.load_pem_private_key(pem.encode(), None)

            if isinstance(key, ec.EllipticCurvePrivateKey) and key.curve.name == "secp256r1":
                return key
        except (ValueError, TypeError):
            pass

    return ec.generate_private_key(ec.SECP256R1())


def _pem(key) -> str:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


def jwk_of(key) -> dict:
    n = key.public_key().public_numbers()
    return {"crv": "P-256", "kty": "EC", "x": b64(n.x.to_bytes(32, "big")), "y": b64(n.y.to_bytes(32, "big"))}


def thumbprint(jwk: dict) -> str:
    return b64(hashlib.sha256(json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode()).digest())


class _Talk:
    """The signed requests of one account."""

    def __init__(self, key, directory: str):
        self.key, self.kid, self.nonce = key, "", ""
        code, _h, body = _http(directory)

        if code != 200:
            raise AcmeError(f"the directory of the certificate authority answered {code}")

        self.dir = json.loads(body)

    def _fresh(self) -> str:
        if not self.nonce:
            _c, h, _b = _http(self.dir["newNonce"], method="HEAD")
            self.nonce = h.get("replay-nonce", "")

        n, self.nonce = self.nonce, ""

        if not n:
            raise AcmeError("the certificate authority gave no nonce")

        return n

    def post(self, url: str, payload: dict | None, again: bool = True) -> tuple[dict, bytes]:
        """A signed POST; `payload` None reads (POST-as-GET). (headers, body). AcmeError with the authority's own words when it says no."""
        head = {"alg": "ES256", "nonce": self._fresh(), "url": url, **({"kid": self.kid} if self.kid else {"jwk": jwk_of(self.key)})}
        p64 = b64(json.dumps(head).encode())
        d64 = "" if payload is None else b64(json.dumps(payload).encode())
        r, s = decode_dss_signature(self.key.sign(f"{p64}.{d64}".encode(), ec.ECDSA(hashes.SHA256())))
        code, h, body = _http(url, json.dumps({"protected": p64, "payload": d64, "signature": b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}).encode())
        self.nonce = h.get("replay-nonce", "")

        if code >= 400:
            try:
                why = json.loads(body)
            except ValueError:
                why = {}

            if again and str(why.get("type", "")).endswith("badNonce"):
                return self.post(url, payload, False)

            raise AcmeError(f"the certificate authority said no ({code}): {str(why.get('detail') or body[:200])[:300]}")

        return h, body


def _wait(talk: _Talk, url: str, good: str, sleep) -> dict:
    d: dict = {}

    for _ in range(POLLS):
        d = json.loads(talk.post(url, None)[1])

        if d.get("status") == good:
            return d

        if d.get("status") == "invalid":
            errors = [c.get("error", {}).get("detail", "") for c in d.get("challenges") or [] if c.get("error")] or [str((d.get("error") or {}).get("detail") or "")]
            raise AcmeError("the proof was not accepted: " + " ".join(e for e in errors if e)[:300])

        sleep(POLL_SECONDS)

    raise AcmeError(f"the certificate authority did not finish in time (still {d.get('status')})")


def not_after(pem: str) -> int:
    cert = x509.load_pem_x509_certificate(pem.encode())
    end = getattr(cert, "not_valid_after_utc", None)
    return int(end.timestamp()) if end is not None else int(cert.not_valid_after.replace(tzinfo=datetime.timezone.utc).timestamp())


def issue(host: str, challenge, account_key: str | None = None, directory: str = DIRECTORY, sleep=time.sleep) -> dict:
    """A certificate for `host`. {"cert": the chain (PEM), "key": its new key (PEM), "account": the account's key (PEM), "not_after": the end of its life (epoch)}. AcmeError in plain words otherwise."""
    talk = _Talk(_load_key(account_key), directory)
    h, _b = talk.post(talk.dir["newAccount"], {"termsOfServiceAgreed": True})
    talk.kid = h.get("location", "")

    if not talk.kid:
        raise AcmeError("the certificate authority named no account")

    h, body = talk.post(talk.dir["newOrder"], {"identifiers": [{"type": "dns", "value": host}]})
    order, order_url = json.loads(body), h.get("location", "")
    print_ = thumbprint(jwk_of(talk.key))

    try:
        for url in order.get("authorizations") or []:
            a = json.loads(talk.post(url, None)[1])

            if a.get("status") == "valid":
                continue

            ch = next((c for c in a.get("challenges") or [] if c.get("type") == "http-01"), None)

            if ch is None:
                raise AcmeError("the certificate authority offers no proof over plain HTTP for this name")

            challenge(ch["token"], ch["token"] + "." + print_)
            talk.post(ch["url"], {})
            _wait(talk, url, "valid", sleep)
    finally:
        challenge("", "")

    key = ec.generate_private_key(ec.SECP256R1())
    csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])).add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False).sign(key, hashes.SHA256())
    talk.post(order["finalize"], {"csr": b64(csr.public_bytes(serialization.Encoding.DER))})
    done = _wait(talk, order_url, "valid", sleep) if order_url else {}

    if not done.get("certificate"):
        raise AcmeError("the certificate authority named no certificate")

    cert = talk.post(done["certificate"], None)[1].decode()

    if "BEGIN CERTIFICATE" not in cert:
        raise AcmeError("what came back is not a certificate")

    return {"cert": cert.strip() + "\n", "key": _pem(key), "account": _pem(talk.key), "not_after": not_after(cert)}
