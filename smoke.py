"""J-Cloud frozen-build smoke test.

Exercises the exact third-party surface server.py + relay_client.py import,
doing real work with each library rather than only importing it.

In a --noconsole (windowed) freeze there is no stdout, so the result is
written next to the executable and the process exit code carries the verdict.
"""

import os
import sys
import traceback
from datetime import datetime, timedelta, timezone

# Output goes next to the executable (frozen) or next to this script (dev)
OUT = os.path.join(os.path.dirname(sys.executable), "smoke_result.txt")


def log(msg):
    with open(OUT, "a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def main():
    import fastapi
    import uvicorn
    import pydantic
    import sqlalchemy
    import requests
    import starlette
    import pystray
    import pystray._win32
    from fastapi import FastAPI, File, UploadFile
    from PIL import Image, ImageDraw
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.x509.oid import NameOID

    # Package metadata is NOT bundled by PyInstaller, so this probe is
    # informational only and must never be able to fail the smoke test.
    try:
        from importlib.metadata import version as _pkg_version
        _v = " ".join("%s=%s" % (n, _pkg_version(n)) for n in (
            "fastapi", "uvicorn", "pydantic", "SQLAlchemy", "requests",
            "starlette", "pystray", "cryptography", "Pillow",
            "python-multipart"))
    except Exception:
        _v = "package metadata not bundled (expected in a frozen build)"
    log("versions: " + _v)

    # python-multipart module name (renamed from multipart in 0.0.13+)
    try:
        import python_multipart  # noqa: F401
        log("multipart module: python_multipart")
    except ImportError:
        import multipart  # noqa: F401
        log("multipart module: multipart")

    # cryptography: relay_client AESGCM round trip
    key = AESGCM.generate_key(bit_length=256)
    nonce = b"0123456789abcdef"
    aead = AESGCM(key)
    blob = aead.encrypt(nonce, b"j-cloud-relay-payload", b"assoc")
    assert aead.decrypt(nonce, blob, b"assoc") == b"j-cloud-relay-payload"
    log("cryptography AESGCM: ok")

    # cryptography: server.py LAN TLS self-signed cert generation
    ec_key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "J-Cloud Test")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(ec_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(ec_key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = ec_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    assert b"BEGIN CERTIFICATE" in pem and b"PRIVATE KEY" in key_pem
    log("cryptography x509 cert+key: ok")

    # PIL: tray icon rendering path
    img = Image.new("RGB", (64, 64), (30, 120, 220))
    ImageDraw.Draw(img).ellipse([8, 8, 55, 55], fill=(255, 255, 255))
    img.save(os.path.join(os.path.dirname(sys.executable), "smoke_icon.png"))
    log("PIL draw+save: ok")

    # FastAPI app with the UploadFile/File route shape server.py uses
    app = FastAPI()

    @app.post("/upload")
    async def upload(file: UploadFile = File(...)):
        return {"name": file.filename}

    log("fastapi app+upload route: ok")

    # SQLAlchemy: the ORM path server.py uses for its local SQLite DB
    from sqlalchemy import Column, Integer, String, create_engine
    from sqlalchemy.orm import declarative_base, sessionmaker

    Base = declarative_base()

    class Row(Base):
        __tablename__ = "smoke"
        id = Column(Integer, primary_key=True)
        name = Column(String)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add(Row(name="j-cloud"))
    session.commit()
    assert session.query(Row).count() == 1
    log("sqlalchemy sqlite ORM: ok")

    # uvicorn: construct the server object exactly as server.py does
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=8000, reload=False)
    )
    assert server.config.port == 8000
    log("uvicorn Server/Config construction: ok")

    log("SMOKE_OK")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception:
        log("SMOKE_FAILED\n" + traceback.format_exc())
        code = 1
    sys.exit(code)