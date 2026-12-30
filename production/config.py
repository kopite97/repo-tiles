"""Read fixed, service-specific files. Never accept URLs, tokens or key text on argv."""
from dataclasses import asdict, dataclass
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from github_pilot.contract import Target, VERSION


class Unsafe(Exception):
    """No operation or publication is permitted in the current state."""


def check(ok):
    if not ok:
        raise Unsafe


def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


@dataclass(frozen=True)
class Config:
    target: Target
    instance: str
    host: str
    data: Path
    authority: Path
    secrets: Path

    @classmethod
    def load(cls, data=Path("/data"), authority=Path("/authority"), secrets=Path("/run/secrets")):
        obj = json.loads((secrets/"binding").read_bytes(), object_pairs_hook=unique)
        check(set(obj) == {"target", "instance", "host", "api_version"} and obj["api_version"] == VERSION)
        return cls(Target(**obj["target"]), obj["instance"], obj["host"], data, authority, secrets)

    def __post_init__(self):
        check(self.target.visibility == "private" and re.fullmatch("[a-f0-9]{32}", self.instance))
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        check(len(self.host) <= 253 and re.fullmatch(rf"(?:{label}\.)+[a-z]{{2,63}}", self.host))

    @property
    def identity(self):
        body = json.dumps([self.instance, asdict(self.target)], sort_keys=True).encode()
        return hashlib.sha256(body).hexdigest()

    @property
    def db(self):
        return self.data/"production.sqlite3"

    @property
    def hold(self):
        return self.data/"HOLD"

    def hook_key(self):
        raw = (self.secrets/"webhook").read_bytes().removesuffix(b"\n").removesuffix(b"\r")
        check(re.fullmatch(rb"[!-~]{32,256}", raw))
        return raw

    def signer(self):
        approved = json.loads((self.secrets/"signing_policy").read_bytes(), object_pairs_hook=unique)
        check(set(approved) == {"instance", "spki_sha256", "installation_metadata_probe"}
              and approved["instance"] == self.instance and approved["installation_metadata_probe"] is True)
        key = serialization.load_pem_private_key((self.secrets/"signing_key").read_bytes(), password=None)
        check(isinstance(key, rsa.RSAPrivateKey) and key.key_size >= 2048)
        public = key.public_key()
        encoded = public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        check(hmac.compare_digest(approved["spki_sha256"], hashlib.sha256(encoded).hexdigest()))

        def sign(data):
            return key.sign(data, padding.PKCS1v15(), hashes.SHA256())

        challenge = secrets.token_bytes(32)
        public.verify(sign(challenge), challenge, padding.PKCS1v15(), hashes.SHA256())
        return sign
