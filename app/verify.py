from __future__ import annotations

import base64
import datetime as dt
import logging
import posixpath
import time
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

import httpx
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

logger = logging.getLogger(__name__)

_MAX_TIMESTAMP_SKEW_SECONDS = 150
_CERT_CACHE_TTL_SECONDS = 6 * 3600
_cert_cache: Dict[str, Tuple[x509.Certificate, float]] = {}


def validate_cert_url(cert_url: str) -> bool:
    """Validate Amazon's SignatureCertChainUrl requirements."""
    if not cert_url:
        return False
    parsed = urlparse(cert_url)
    if parsed.scheme.lower() != "https":
        return False
    if (parsed.hostname or "").lower() != "s3.amazonaws.com":
        return False
    if parsed.port not in (None, 443):
        return False
    normalized_path = posixpath.normpath(parsed.path)
    if not normalized_path.startswith("/echo.api/"):
        return False
    return True


def _validate_leaf_cert(cert: x509.Certificate) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    if now < cert.not_valid_before_utc or now > cert.not_valid_after_utc:
        raise ValueError("Alexa signing certificate is expired or not yet valid.")

    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        dns_names = san.value.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound as exc:
        raise ValueError("Alexa signing certificate missing SAN extension.") from exc

    if "echo-api.amazon.com" not in dns_names:
        raise ValueError("Alexa signing certificate SAN does not include echo-api.amazon.com.")


async def _get_leaf_certificate(cert_url: str) -> x509.Certificate:
    cached = _cert_cache.get(cert_url)
    if cached and (time.time() - cached[1]) < _CERT_CACHE_TTL_SECONDS:
        cert = cached[0]
        _validate_leaf_cert(cert)
        return cert

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(cert_url)
        resp.raise_for_status()
        pem_data = resp.content

    certs = x509.load_pem_x509_certificates(pem_data)
    if not certs:
        raise ValueError("Certificate chain returned no certificates.")

    leaf = certs[0]
    _validate_leaf_cert(leaf)
    _cert_cache[cert_url] = (leaf, time.time())
    return leaf


def verify_timestamp(payload: dict) -> None:
    req = payload.get("request") or {}
    raw_ts = req.get("timestamp")
    if not raw_ts or not isinstance(raw_ts, str):
        raise ValueError("Missing request timestamp.")

    ts_str = raw_ts.replace("Z", "+00:00")
    ts = dt.datetime.fromisoformat(ts_str)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    now = dt.datetime.now(dt.timezone.utc)
    skew = abs((now - ts).total_seconds())
    if skew > _MAX_TIMESTAMP_SKEW_SECONDS:
        raise ValueError(f"Request timestamp skew too large ({skew:.1f}s).")


def verify_skill_id(payload: dict, expected_skill_id: str) -> None:
    if not expected_skill_id:
        return
    app_id = (
        ((payload.get("session") or {}).get("application") or {}).get("applicationId")
        or (
            ((payload.get("context") or {}).get("System") or {}).get("application") or {}
        ).get("applicationId")
    )
    if app_id != expected_skill_id:
        raise ValueError(f"Unexpected applicationId: {app_id!r}")


async def verify_alexa_request(
    raw_body: bytes,
    headers: Dict[str, str],
    payload: dict,
    expected_skill_id: str = "",
) -> None:
    """Verify Amazon Alexa request signature, certificate, timestamp, and skill ID."""
    lower_headers = {k.lower(): v for k, v in headers.items()}
    cert_url = lower_headers.get("signaturecertchainurl") or ""
    sig_256 = lower_headers.get("signature-256") or ""
    sig_1 = lower_headers.get("signature") or ""

    if not validate_cert_url(cert_url):
        raise ValueError("Invalid or missing SignatureCertChainUrl header.")

    if not sig_256 and not sig_1:
        raise ValueError("Missing Signature-256 / Signature header.")

    leaf_cert = await _get_leaf_certificate(cert_url)
    pub_key = leaf_cert.public_key()

    if sig_256:
        signature = base64.b64decode(sig_256)
        hash_algo = hashes.SHA256()
    else:
        signature = base64.b64decode(sig_1)
        hash_algo = hashes.SHA1()  # legacy Amazon header fallback

    try:
        pub_key.verify(signature, raw_body, padding.PKCS1v15(), hash_algo)  # type: ignore[union-attr]
    except InvalidSignature as exc:
        raise ValueError("Alexa request signature verification failed.") from exc

    verify_timestamp(payload)
    verify_skill_id(payload, expected_skill_id)
