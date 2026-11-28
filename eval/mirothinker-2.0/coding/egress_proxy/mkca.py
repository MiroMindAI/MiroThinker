"""Generate a local root CA certificate in a mitmproxy configuration directory."""

import datetime
import os
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

NAME = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Local Gateway Root CA"),
                  x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Local Gateway")])


def main(confdir: str) -> int:
    os.makedirs(confdir, exist_ok=True)
    pem = os.path.join(confdir, "mitmproxy-ca.pem")
    if os.path.exists(pem):
        print(f"{pem} exists, kept")
        return 0
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(NAME).issuer_name(NAME).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=2)).not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                         content_commitment=False, key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    kb = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                           serialization.NoEncryption())
    cb = cert.public_bytes(serialization.Encoding.PEM)
    fd = os.open(pem, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(kb + cb)
    with open(os.path.join(confdir, "mitmproxy-ca-cert.pem"), "wb") as fh:
        fh.write(cb)
    print(f"{pem}: new CA {cert.serial_number:x}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
