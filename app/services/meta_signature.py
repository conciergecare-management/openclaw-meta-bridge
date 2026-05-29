import hashlib
import hmac
from fastapi import HTTPException
from ..config import get_settings

def verify_meta_signature(raw_body: bytes, signature_header: str | None) -> None:
    secrets = get_settings().app_secrets()
    if not secrets:
        raise HTTPException(status_code=500, detail="No Meta app secret configured for signature verification")
    if not signature_header or not signature_header.startswith("sha256="):
        raise HTTPException(status_code=403, detail="Missing Meta signature")
    supplied = signature_header.split("=", 1)[1]
    for secret in secrets:
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, supplied):
            return
    raise HTTPException(status_code=403, detail="Invalid Meta signature")
