"""The small ACME client (nikatel/services/acme_min.py) against a certificate authority that lives in this file: every signed request is checked with the account's own key, the proof is the
token and the print of that key, and what comes back is a chain Python's own TLS takes together with the new key."""
import base64
import datetime
import json
import ssl

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.x509.oid import NameOID

from nikatel.services import acme_min as am

CA = "https://ca.example"


def _un(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Authority:
    def __init__(self, refuse: str = ""):
        self.refuse, self.nonces, self.n, self.jwk, self.asked, self.served = refuse, set(), 0, None, [], {}
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.state = "pending"
        self.csr = None
        self.bad_nonce_once = False

    def nonce(self) -> str:
        self.n += 1
        self.nonces.add(f"n{self.n}")
        return f"n{self.n}"

    def http(self, url, data=None, method=None):
        if url == CA + "/directory":
            return 200, {}, json.dumps({"newNonce": CA + "/nonce", "newAccount": CA + "/acct", "newOrder": CA + "/order"}).encode()

        if url == CA + "/nonce":
            assert method == "HEAD"
            return 200, {"replay-nonce": self.nonce()}, b""

        j = json.loads(data)
        head = json.loads(_un(j["protected"]))
        payload = json.loads(_un(j["payload"])) if j["payload"] else None
        assert head["alg"] == "ES256" and head["url"] == url and head["nonce"] in self.nonces, "a nonce is used once"
        self.nonces.discard(head["nonce"])

        if url == CA + "/acct":
            self.jwk = head["jwk"]
        else:
            assert head.get("kid") == CA + "/acct/1" and "jwk" not in head

        pub = ec.EllipticCurvePublicNumbers(int.from_bytes(_un(self.jwk["x"]), "big"), int.from_bytes(_un(self.jwk["y"]), "big"), ec.SECP256R1()).public_key()
        sig = _un(j["signature"])
        pub.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")), f"{j['protected']}.{j['payload']}".encode(), ec.ECDSA(hashes.SHA256()))
        self.asked.append((url.removeprefix(CA), payload))
        h = {"replay-nonce": self.nonce()}

        if self.bad_nonce_once:
            self.bad_nonce_once = False
            return 400, h, json.dumps({"type": "urn:ietf:params:acme:error:badNonce", "detail": "stale"}).encode()

        if url == CA + "/acct":
            assert payload == {"termsOfServiceAgreed": True}
            return 201, {**h, "location": CA + "/acct/1"}, b"{}"

        if url == CA + "/order":
            assert payload == {"identifiers": [{"type": "dns", "value": "dns.game.example"}]}
            return 201, {**h, "location": CA + "/order/1"}, json.dumps({"status": "pending", "authorizations": [CA + "/authz/1"], "finalize": CA + "/final/1"}).encode()

        if url == CA + "/authz/1":
            ch = {"type": "http-01", "url": CA + "/chal/1", "token": "tok-en_123", **({"error": {"detail": self.refuse}} if self.state == "invalid" else {})}
            return 200, h, json.dumps({"status": self.state, "challenges": [{"type": "dns-01", "url": CA + "/x", "token": "no"}, ch]}).encode()

        if url == CA + "/chal/1":
            assert payload == {} and self.served.get("tok-en_123") == "tok-en_123." + am.thumbprint(self.jwk), "the proof is in place before the authority is told to look"
            self.state = "invalid" if self.refuse else "valid"
            return 200, h, b"{}"

        if url == CA + "/final/1":
            self.csr = x509.load_der_x509_csr(_un(payload["csr"]))
            return 200, h, json.dumps({"status": "processing"}).encode()

        if url == CA + "/order/1":
            return 200, h, json.dumps({"status": "valid", "certificate": CA + "/cert/1"}).encode()

        assert url == CA + "/cert/1" and payload is None
        now = datetime.datetime(2027, 1, 1, tzinfo=datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(self.csr.subject).issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test authority")])).public_key(self.csr.public_key())
                .serial_number(7).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=90)).add_extension(self.csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value, critical=False)
                .sign(self.key, hashes.SHA256()))
        return 200, h, cert.public_bytes(serialization.Encoding.PEM)


def _proof(ca):
    def challenge(token, value):
        if token:
            ca.served[token] = value
        else:
            ca.served.clear()

    return challenge


def test_a_certificate_is_asked_for_proved_and_taken(monkeypatch, tmp_path):
    ca = Authority()
    monkeypatch.setattr(am, "_http", ca.http)
    got = am.issue("dns.game.example", _proof(ca), directory=CA + "/directory", sleep=lambda s: None)
    assert [u for u, _p in ca.asked][:5] == ["/acct", "/order", "/authz/1", "/chal/1", "/authz/1"] and ca.served == {}          # the proof is taken away again
    assert ca.csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName) == ["dns.game.example"]
    assert got["not_after"] == int(datetime.datetime(2027, 4, 1, tzinfo=datetime.timezone.utc).timestamp()) and "PRIVATE KEY" in got["account"]
    (tmp_path / "tls.pem").write_text(got["cert"] + got["key"])
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(tmp_path / "tls.pem")          # the chain and its key belong together
    assert got["key"] != got["account"]
    ca2 = Authority()
    ca2.bad_nonce_once = True          # a stale nonce is tried once more, and the account that asks again is the same one
    monkeypatch.setattr(am, "_http", ca2.http)
    again = am.issue("dns.game.example", _proof(ca2), account_key=got["account"], directory=CA + "/directory", sleep=lambda s: None)
    assert ca2.jwk == ca.jwk and again["account"] == got["account"] and again["key"] != got["key"]


def test_a_proof_that_is_not_accepted_is_said_in_the_authority_s_words_and_taken_away(monkeypatch):
    ca = Authority(refuse="Timeout during connect (likely firewall problem)")
    monkeypatch.setattr(am, "_http", ca.http)

    with pytest.raises(am.AcmeError, match="likely firewall problem"):
        am.issue("dns.game.example", _proof(ca), directory=CA + "/directory", sleep=lambda s: None)

    assert ca.served == {} and ca.csr is None


def test_only_https_is_spoken_to():
    with pytest.raises(am.AcmeError):
        am._http("http://ca.example/directory")
