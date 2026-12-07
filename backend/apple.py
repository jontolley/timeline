"""Sign in with Apple (iOS app).

The app signs in natively and sends us Apple's identity token (a JWT) plus a
one-time authorization code. We verify the token against Apple's public keys,
then trade the code for a refresh token. Apple requires apps to revoke that
token when the account is deleted, so it's kept on the user record.

Env:
  APPLE_CLIENT_ID    bundle id the token is issued to (default app.hindsite.mobile)
  APPLE_TEAM_ID      developer team id
  APPLE_KEY_ID       id of the Sign in with Apple key (.p8)
  APPLE_PRIVATE_KEY  contents of the .p8 (literal "\\n" sequences are accepted)

Verification needs only APPLE_CLIENT_ID. The code exchange and revocation need
the key; without it they're skipped with a log line.
"""
import asyncio
import hashlib
import hmac
import os
import time
from typing import Optional

import httpx
import jwt
from fastapi import HTTPException

APPLE_ISSUER = "https://appleid.apple.com"
APPLE_KEYS_URL = "https://appleid.apple.com/auth/keys"
APPLE_TOKEN_URL = "https://appleid.apple.com/auth/token"
APPLE_REVOKE_URL = "https://appleid.apple.com/auth/revoke"

APPLE_CLIENT_ID = os.getenv("APPLE_CLIENT_ID", "app.hindsite.mobile")
APPLE_TEAM_ID = os.getenv("APPLE_TEAM_ID", "")
APPLE_KEY_ID = os.getenv("APPLE_KEY_ID", "")
APPLE_PRIVATE_KEY = os.getenv("APPLE_PRIVATE_KEY", "").replace("\\n", "\n")

# PyJWKClient caches Apple's keys and refetches when it sees an unknown kid.
_jwks = jwt.PyJWKClient(APPLE_KEYS_URL, cache_keys=True, lifespan=60 * 60 * 24)


def key_configured() -> bool:
    return bool(APPLE_TEAM_ID and APPLE_KEY_ID and APPLE_PRIVATE_KEY)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def verify_identity_token(identity_token: str, raw_nonce: str) -> dict:
    """Verified claims of an Apple identity token, or 400. The app hashes its
    random nonce (SHA-256 hex) before handing it to Apple and sends us the raw
    value, so a token replayed from elsewhere won't match."""
    invalid = HTTPException(status_code=400, detail="Apple sign-in failed. Please try again.")
    try:
        signing_key = await asyncio.to_thread(_jwks.get_signing_key_from_jwt, identity_token)
        claims = jwt.decode(
            identity_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=APPLE_CLIENT_ID,
            issuer=APPLE_ISSUER,
            options={"require": ["exp", "iat", "sub"]},
        )
    except Exception as exc:
        print(f"[apple] identity token rejected: {exc}", flush=True)
        raise invalid
    if not raw_nonce or not hmac.compare_digest(claims.get("nonce", ""), _sha256_hex(raw_nonce)):
        print("[apple] nonce mismatch", flush=True)
        raise invalid
    return claims


def verified_email(claims: dict) -> Optional[str]:
    """The token's email if Apple vouches for it and it isn't a private relay
    address (those never match an invite)."""
    email = (claims.get("email") or "").strip().lower()
    verified = claims.get("email_verified") in (True, "true")
    private = claims.get("is_private_email") in (True, "true")
    if email and verified and not private:
        return email
    return None


def _client_secret() -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": APPLE_TEAM_ID,
            "iat": now,
            "exp": now + 60 * 5,
            "aud": APPLE_ISSUER,
            "sub": APPLE_CLIENT_ID,
        },
        APPLE_PRIVATE_KEY,
        algorithm="ES256",
        headers={"kid": APPLE_KEY_ID},
    )


async def exchange_authorization_code(code: str) -> Optional[str]:
    """Refresh token for a fresh authorization code, or None (no key, or Apple
    refused). Never blocks sign-in."""
    if not code or not key_configured():
        if code:
            print("[apple] key not configured; skipping code exchange", flush=True)
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.post(
                APPLE_TOKEN_URL,
                data={
                    "client_id": APPLE_CLIENT_ID,
                    "client_secret": _client_secret(),
                    "code": code,
                    "grant_type": "authorization_code",
                },
            )
        if res.status_code != 200:
            print(f"[apple] code exchange failed: {res.status_code} {res.text[:200]}", flush=True)
            return None
        return res.json().get("refresh_token")
    except Exception as exc:
        print(f"[apple] code exchange error: {exc}", flush=True)
        return None


async def revoke_refresh_token(refresh_token: str) -> None:
    """Tell Apple the user's account is gone. Best-effort, logged."""
    if not key_configured():
        print("[apple] key not configured; can't revoke token", flush=True)
        return
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.post(
                APPLE_REVOKE_URL,
                data={
                    "client_id": APPLE_CLIENT_ID,
                    "client_secret": _client_secret(),
                    "token": refresh_token,
                    "token_type_hint": "refresh_token",
                },
            )
        if res.status_code != 200:
            print(f"[apple] revoke failed: {res.status_code} {res.text[:200]}", flush=True)
    except Exception as exc:
        print(f"[apple] revoke error: {exc}", flush=True)
