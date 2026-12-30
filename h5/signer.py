"""Accept only the GitHub App JWT format for this issuer and a near-current timestamp."""

from base64 import urlsafe_b64encode
import hashlib
import hmac
import json
import time
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from . import config, ipc


def encoded(body):
    return urlsafe_b64encode(body).rstrip(b"=")


def signer(cfg, pem, clock=time.time):
    config.require(cfg.spki_sha256 is not None and cfg.installation_metadata_probe)
    key = serialization.load_pem_private_key(pem, password=None)
    config.require(isinstance(key, rsa.RSAPrivateKey) and 2048 <= key.key_size <= 8192)
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    config.require(hmac.compare_digest(hashlib.sha256(public).hexdigest(), cfg.spki_sha256))
    prefix = encoded(b'{"alg":"RS256","typ":"JWT"}') + b"."

    def sign(message):
        now = int(clock())
        if cfg.open_signup and now >= cfg.launch.until:
            return ipc.UNAVAILABLE
        for stamp in range(now - 5, now + 6):
            claims = {"iss": cfg.client_id, "iat": stamp - 60, "exp": stamp + 300}
            if message == prefix + encoded(json.dumps(claims).encode()):
                return ipc.OK + key.sign(message, padding.PKCS1v15(), hashes.SHA256())
        return ipc.UNAVAILABLE

    return sign


def main():
    fn = signer(config.read(), config.credential("app_pem"))
    with ipc.server(config.SIGN, fn, 512) as sock:
        ipc.serve(sock)


if __name__ == "__main__":
    main()
