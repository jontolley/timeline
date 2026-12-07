import base64
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote, urlencode

import httpx
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pymongo import ReturnDocument
from pydantic import BaseModel, EmailStr

from ratelimit import RateLimiter, client_ip

from auth import (
    APP_AUTH_REDIRECT,
    APP_BASE_URL,
    AUTH_DISABLED,
    COOKIE_SECURE,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    LOGIN_CODE_MAX_ATTEMPTS,
    LOGIN_CODE_RESEND_INTERVAL_SECONDS,
    LOGIN_CODE_TTL_SECONDS,
    SESSION_COOKIE_MAX_AGE,
    SESSION_COOKIE_NAME,
    SESSION_IDLE_SECONDS,
    SESSION_SECRET,
    create_session,
    demo_login_code,
    generate_login_code,
    hash_login_code,
    is_allowed,
    make_magic_token,
    make_oauth_state,
    require_auth,
    resolve_session,
    revoke_session,
    send_login_code,
    send_magic_link,
    session_token,
    verify_login_code,
    verify_magic_token,
    verify_oauth_state,
    session_id_of,
    token_from_request,
)
from database import auth_codes_collection, sessions_collection, users_collection

router = APIRouter(prefix="/api/auth")

# Per-IP cap on the two endpoints that send a Resend email. Defaults to 5
# requests per hour; tune via env without a code change. See ratelimit.py for
# the per-process caveat.
_email_rate_limiter = RateLimiter(
    max_requests=int(os.getenv("AUTH_EMAIL_RATE_LIMIT", "5")),
    window_seconds=int(os.getenv("AUTH_EMAIL_RATE_WINDOW", "3600")),
)


def _unauthorized_redirect(email: str) -> RedirectResponse:
    """302 to the frontend's /unauthorized screen with the offending email
    in the query string, so the user lands on a real page instead of a
    raw FastAPI JSON 403."""
    return RedirectResponse(
        url=f"{APP_BASE_URL}/unauthorized?email={quote(email)}",
        status_code=302,
    )


class LoginRequest(BaseModel):
    email: EmailStr


@router.post("/request")
async def request_login(body: LoginRequest, request: Request):
    """Send a magic-link email if the address is on the allowlist. Always
    returns 200 to avoid leaking which emails are allowed."""
    _email_rate_limiter.check(client_ip(request))
    if await is_allowed(body.email):
        token = make_magic_token(body.email)
        link = f"{APP_BASE_URL}/api/auth/verify?token={token}"
        try:
            await send_magic_link(body.email, link)
        except Exception as exc:
            print(f"[auth] Failed to send magic link: {exc}", flush=True)
    return {"ok": True}


@router.get("/verify")
async def verify_login(token: str, request: Request):
    email = verify_magic_token(token)
    if not email:
        raise HTTPException(status_code=400, detail="Invalid or expired token")
    if not await is_allowed(email):
        # Token decoded fine but the user was removed from the allowlist
        # between link-send and click — route them to the friendly screen
        # instead of a 400.
        return _unauthorized_redirect(email)
    session_token = await create_session(email, request.headers.get("user-agent"))
    response = RedirectResponse(url="/", status_code=302)
    _set_session_cookie(response, session_token)
    return response


def _set_session_cookie(response: Response, session_token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=SESSION_COOKIE_MAX_AGE,
        path="/",
    )


@router.post("/logout")
async def logout(request: Request, response: Response):
    """End this session server-side, so the token stops working even where a
    copy of it survives — not just drop the cookie. Web (cookie) and API
    clients (Bearer) both call this."""
    token = token_from_request(request)
    sid = session_id_of(token) if token else None
    if sid:
        await revoke_session(sid)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@router.post("/logout-all")
async def logout_all(response: Response, user=Depends(require_auth)):
    """Sign this user out on every device, this one included."""
    result = await sessions_collection.delete_many({"user_id": user["_id"]})
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return {"ok": True, "revoked": result.deleted_count}


@router.get("/sessions")
async def list_sessions(request: Request, user=Depends(require_auth)):
    """The caller's signed-in devices, most recently used first."""
    current = getattr(request.state, "session_id", None)
    out = []
    # Skip pending iOS Google handoffs nobody has claimed (yet).
    query = {"user_id": user["_id"], "app_handoff": {"$exists": False}}
    async for s in sessions_collection.find(query).sort("last_used_at", -1):
        out.append({
            "id": s["_id"],
            "user_agent": s.get("user_agent") or "",
            "created_at": s["created_at"],
            "last_used_at": s["last_used_at"],
            "expires_at": s["expires_at"],
            "current": s["_id"] == current,
        })
    return out


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, user=Depends(require_auth)):
    """Sign out one of the caller's own sessions (e.g. a lost phone)."""
    result = await sessions_collection.delete_one({"_id": session_id, "user_id": user["_id"]})
    if not result.deleted_count:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"ok": True}


class CodeRequest(BaseModel):
    email: EmailStr


class CodeExchange(BaseModel):
    email: EmailStr
    code: str
    # From /apple/app-signin when the Apple ID wasn't linked yet: proving the
    # invited email with this code also links that Apple ID to the account.
    apple_link_token: Optional[str] = None


@router.post("/request-code")
async def request_code(body: CodeRequest, request: Request):
    """Email a 6-digit login code if the address is allowlisted. Always returns 200 so callers can't probe the allowlist. Silently throttles re-requests within LOGIN_CODE_RESEND_INTERVAL_SECONDS so a stuck client can't email-bomb a user."""
    _email_rate_limiter.check(client_ip(request))
    email = body.email.lower()
    if not await is_allowed(email):
        return {"ok": True}

    now = datetime.now(timezone.utc)
    existing = await auth_codes_collection.find_one({"email": email})
    if existing:
        created = existing.get("created_at")
        if isinstance(created, datetime):
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if (now - created).total_seconds() < LOGIN_CODE_RESEND_INTERVAL_SECONDS:
                return {"ok": True}

    demo_code = demo_login_code(email)
    code = demo_code or generate_login_code()
    await auth_codes_collection.replace_one(
        {"email": email},
        {
            "email": email,
            "code_hash": hash_login_code(code),
            "expires_at": now + timedelta(seconds=LOGIN_CODE_TTL_SECONDS),
            "attempts": 0,
            "created_at": now,
        },
        upsert=True,
    )
    if demo_code:
        return {"ok": True}
    try:
        await send_login_code(email, code)
    except Exception as exc:
        print(f"[auth] Failed to send login code: {exc}", flush=True)
    return {"ok": True}


@router.post("/exchange-code")
async def exchange_code(body: CodeExchange, request: Request):
    """Verify a one-time code and return a session token as JSON. Used by API clients (e.g., iOS) — token goes into Keychain and is presented via `Authorization: Bearer`. No cookie is set."""
    email = body.email.lower()
    code = (body.code or "").strip()
    invalid = HTTPException(status_code=400, detail="Invalid or expired code")
    if not await is_allowed(email) or not code:
        raise invalid

    doc = await auth_codes_collection.find_one({"email": email})
    if not doc:
        raise invalid

    expires_at = doc.get("expires_at")
    if isinstance(expires_at, datetime) and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if not isinstance(expires_at, datetime) or datetime.now(timezone.utc) >= expires_at:
        await auth_codes_collection.delete_one({"email": email})
        raise invalid

    if not verify_login_code(code, doc.get("code_hash", "")):
        attempts = doc.get("attempts", 0) + 1
        if attempts >= LOGIN_CODE_MAX_ATTEMPTS:
            await auth_codes_collection.delete_one({"email": email})
        else:
            await auth_codes_collection.update_one(
                {"email": email}, {"$set": {"attempts": attempts}}
            )
        raise invalid

    await auth_codes_collection.delete_one({"email": email})
    if body.apple_link_token:
        await _link_apple_id(body.apple_link_token, email)
    token = await create_session(email, request.headers.get("user-agent"))
    return {"token": token, "email": email}


@router.get("/me")
async def me(request: Request):
    if AUTH_DISABLED:
        return {"authenticated": True, "email": "dev@local", "role": "admin", "ai_consent": True}
    token = token_from_request(request)
    if not token:
        return {"authenticated": False}
    doc, _ = await resolve_session(token)
    if not doc:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "email": doc["email"],
        "role": doc.get("role", "user"),
        "user_id": str(doc["_id"]),
        "name": doc.get("name"),
        "picture_url": doc.get("picture_url"),
        "ai_consent": bool(doc.get("ai_consent_at")),
    }


# ---------------------------------------------------------------------------
# AI data-sharing consent (App Store rule 5.1.2: ask before sending personal
# data to third-party AI). The iOS app asks once per account after sign-in.
# ---------------------------------------------------------------------------

@router.post("/ai-consent")
async def ai_consent(user=Depends(require_auth)):
    now = datetime.now(timezone.utc)
    await users_collection.update_one({"_id": user["_id"]}, {"$set": {"ai_consent_at": now}})
    return {"ok": True, "ai_consent": True}


# ---------------------------------------------------------------------------
# Self-service account deletion (App Store rule 5.1.1(v)). Same cascade as the
# admin delete in routes/users.py.
# ---------------------------------------------------------------------------

@router.get("/account/footprint")
async def account_footprint(user=Depends(require_auth)):
    from routes.users import _user_footprint
    return {"email": user["email"], **await _user_footprint(user["_id"])}


@router.delete("/account")
async def delete_account(response: Response, user=Depends(require_auth)):
    from routes.users import delete_user_cascade, ensure_not_last_admin
    target = await users_collection.find_one({"_id": user["_id"]})
    if not target:
        raise HTTPException(status_code=404, detail="Account not found")
    try:
        await ensure_not_last_admin(target)
    except HTTPException:
        raise HTTPException(
            status_code=400,
            detail="You're the only admin. Make someone else an admin before deleting your account.",
        )
    result = await delete_user_cascade(target)
    print(f"[auth] account self-deleted: {result}", flush=True)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return result


# ---------------------------------------------------------------------------
# Sign in with Apple (iOS app). See apple.py. Hindsite stays invite-only: an
# Apple ID only gets a session once it's linked to an invited user, either by
# a matching verified email or by proving the invited email with a code.
# ---------------------------------------------------------------------------

APPLE_LINK_TTL_SECONDS = 15 * 60
_apple_link_signer = URLSafeTimedSerializer(SESSION_SECRET, salt="apple-link")
_apple_pending = users_collection.database["apple_pending_links"]


class AppleSignIn(BaseModel):
    identity_token: str
    nonce: str
    authorization_code: Optional[str] = None
    full_name: Optional[str] = None


async def _remember_apple(user_id, sub: str, refresh_token: Optional[str], full_name: Optional[str]):
    updates = {"apple_sub": sub}
    if refresh_token:
        updates["apple_refresh_token"] = refresh_token
    user = await users_collection.find_one({"_id": user_id}, {"name": 1})
    if full_name and user is not None and not user.get("name"):
        updates["name"] = full_name.strip()[:120]
    await users_collection.update_one({"_id": user_id}, {"$set": updates})


@router.post("/apple/app-signin")
async def apple_app_signin(body: AppleSignIn, request: Request):
    import apple

    claims = await apple.verify_identity_token(body.identity_token, body.nonce)
    sub = claims["sub"]
    refresh_token = await apple.exchange_authorization_code(body.authorization_code or "")
    user_agent = request.headers.get("user-agent")

    user = await users_collection.find_one({"apple_sub": sub})
    if not user:
        email = apple.verified_email(claims)
        if email and await is_allowed(email):
            user = await users_collection.find_one({"email": email})
    if user:
        await _remember_apple(user["_id"], sub, refresh_token, body.full_name)
        token = await create_session(user["email"], user_agent)
        return {"token": token, "email": user["email"]}

    # Not linked yet: park the Apple details and let the app prove the
    # invited email with a login code (exchange-code + apple_link_token).
    link_id = secrets.token_urlsafe(24)
    await _apple_pending.insert_one({
        "_id": link_id,
        "sub": sub,
        "refresh_token": refresh_token,
        "full_name": body.full_name,
        "expires_at": datetime.now(timezone.utc) + timedelta(seconds=APPLE_LINK_TTL_SECONDS),
    })
    return {"link_required": True, "link_token": _apple_link_signer.dumps(link_id)}


async def _link_apple_id(link_token: str, email: str) -> None:
    """Attach a parked Apple ID to the user who just proved `email`."""
    try:
        link_id = _apple_link_signer.loads(link_token, max_age=APPLE_LINK_TTL_SECONDS)
    except (BadSignature, SignatureExpired):
        raise HTTPException(status_code=400, detail="Apple sign-in expired. Please try again.")
    pending = await _apple_pending.find_one_and_delete({"_id": link_id})
    if not pending:
        raise HTTPException(status_code=400, detail="Apple sign-in expired. Please try again.")
    user = await users_collection.find_one({"email": email})
    if not user:
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    other = await users_collection.find_one({"apple_sub": pending["sub"], "_id": {"$ne": user["_id"]}})
    if other:
        raise HTTPException(status_code=409, detail="That Apple ID is already linked to another Hindsite account.")
    await _remember_apple(user["_id"], pending["sub"], pending.get("refresh_token"), pending.get("full_name"))


# ---------------------------------------------------------------------------
# Google OAuth (web redirect flow)
# ---------------------------------------------------------------------------

def _google_redirect_uri() -> str:
    """Backend's own callback URL — must match what's registered in Google
    Cloud Console for the OAuth client. For local dev this is
    http://localhost:3000/api/auth/google/callback (frontend nginx proxies
    /api to backend); for prod it's https://hindsite.pages.dev/...
    (Cloudflare Pages Function proxies to Fly)."""
    return f"{APP_BASE_URL}/api/auth/google/callback"


# A PKCE S256 challenge: base64url(sha256(verifier)) without padding.
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def _app_redirect(**params: str) -> RedirectResponse:
    """302 back into the iOS app, which is waiting on APP_AUTH_REDIRECT in an
    ASWebAuthenticationSession."""
    return RedirectResponse(url=f"{APP_AUTH_REDIRECT}?{urlencode(params)}", status_code=302)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@router.get("/google/start")
async def google_start(client: str = "", challenge: str = ""):
    """Kick off the Google OAuth redirect. Returns 302 to Google's consent
    screen; on approval Google redirects back to /api/auth/google/callback
    with a `code` we exchange for an id_token.

    The iOS app passes `client=app` plus a PKCE `challenge`; the callback then
    hands it a one-time code (claimed via POST /google/app-exchange with the
    matching verifier) instead of setting a cookie."""
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google sign-in not configured")
    app_challenge = None
    if client == "app":
        if not _PKCE_CHALLENGE_RE.match(challenge):
            raise HTTPException(status_code=400, detail="Missing or malformed challenge")
        app_challenge = challenge
    state = make_oauth_state("google", app_challenge=app_challenge)
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": _google_redirect_uri(),
        "response_type": "code",
        # `profile` gives us `name` + `picture` in the id_token claims, used
        # for the user-menu avatar + display name. No extra API call needed.
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)
    return RedirectResponse(url=url, status_code=302)


@router.get("/google/callback")
async def google_callback(request: Request, code: str = "", state: str = ""):
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Google sign-in not configured")
    st = verify_oauth_state(state) if state else None
    if not st or st.get("provider") != "google":
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
    app_challenge = st.get("app_challenge")
    if not code:
        # Google sends `error=access_denied` (no code) when the user backs out.
        if app_challenge:
            return _app_redirect(error="cancelled")
        raise HTTPException(status_code=400, detail="Missing code or state")
    try:
        claims = await _google_claims(code)
    except HTTPException:
        if app_challenge:
            return _app_redirect(error="failed")
        raise

    email = (claims.get("email") or "").strip().lower()
    if not await is_allowed(email):
        # The user authenticated with Google but isn't on the allowlist.
        # Send them to the frontend's /unauthorized screen so they see a
        # real page (with the offending email + a way back to sign-in)
        # instead of a raw JSON 403 from FastAPI. The app shows its own.
        if app_challenge:
            return _app_redirect(error="unauthorized", email=email)
        return _unauthorized_redirect(email)

    # Persist (and refresh on each sign-in) the user's display name + avatar
    # URL from Google's claims. Magic-link sign-ins don't touch these fields,
    # so a user who switches between methods keeps whichever Google last set.
    profile_updates: dict = {}
    google_name = (claims.get("name") or "").strip()
    google_picture = (claims.get("picture") or "").strip()
    if google_name:
        profile_updates["name"] = google_name
    if google_picture:
        profile_updates["picture_url"] = google_picture
    if profile_updates:
        profile_updates["updated_at"] = datetime.now(timezone.utc)
        await users_collection.update_one(
            {"email": email}, {"$set": profile_updates}
        )

    if app_challenge:
        handoff = secrets.token_urlsafe(32)
        await create_session(email, pending={
            "app_handoff": _sha256_hex(handoff),
            "app_challenge": app_challenge,
        })
        return _app_redirect(code=handoff)

    token = await create_session(email, request.headers.get("user-agent"))
    response = RedirectResponse(url=APP_BASE_URL, status_code=302)
    _set_session_cookie(response, token)
    return response


class AppExchangeRequest(BaseModel):
    code: str
    verifier: str


@router.post("/google/app-exchange")
async def google_app_exchange(body: AppExchangeRequest, request: Request):
    """Second half of the iOS app's Google sign-in: trade the one-time code
    from the callback redirect, plus the PKCE verifier only the app holds, for
    a session token. The code works once, for APP_HANDOFF_TTL_SECONDS."""
    invalid = HTTPException(status_code=400, detail="Sign-in expired. Please try again.")
    handoff = _sha256_hex(body.code)
    pending = await sessions_collection.find_one({"app_handoff": handoff})
    if not pending:
        raise invalid
    expires_at = pending["expires_at"]
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(body.verifier.encode("utf-8")).digest()
    ).rstrip(b"=").decode("ascii")
    if expires_at <= now or not hmac.compare_digest(challenge, pending.get("app_challenge", "")):
        raise invalid

    # Claim it atomically so a replayed code can't mint a second token. The
    # browser sheet's user agent isn't the app's, so record this request's.
    claimed = await sessions_collection.find_one_and_update(
        {"_id": pending["_id"], "app_handoff": handoff},
        {
            "$unset": {"app_handoff": "", "app_challenge": ""},
            "$set": {
                "last_used_at": now,
                "expires_at": now + timedelta(seconds=SESSION_IDLE_SECONDS),
                "user_agent": (request.headers.get("user-agent") or "")[:300],
            },
        },
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        raise invalid
    user = await users_collection.find_one({"_id": claimed["user_id"]})
    return {"token": session_token(claimed["_id"]), "email": user["email"] if user else ""}


async def _google_claims(code: str) -> dict:
    """Swap Google's authorization code for verified id_token claims."""
    # Exchange the authorization code for tokens, then verify the id_token
    # via Google's tokeninfo endpoint (simpler than JWKS verification, and
    # the recommended approach for backend verification).
    async with httpx.AsyncClient(timeout=10.0) as client:
        token_res = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": _google_redirect_uri(),
                "grant_type": "authorization_code",
            },
        )
        if token_res.status_code != 200:
            print(f"[oauth] token exchange failed: {token_res.status_code} {token_res.text}", flush=True)
            raise HTTPException(status_code=400, detail="Token exchange failed")
        id_token = token_res.json().get("id_token")
        if not id_token:
            raise HTTPException(status_code=400, detail="No id_token returned by Google")

        info_res = await client.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"id_token": id_token},
        )
        if info_res.status_code != 200:
            raise HTTPException(status_code=400, detail="Token verification failed")
        claims = info_res.json()

    if claims.get("aud") != GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=400, detail="Token audience mismatch")
    if claims.get("email_verified") not in ("true", True):
        raise HTTPException(status_code=400, detail="Google says this email is not verified")
    if not (claims.get("email") or "").strip():
        raise HTTPException(status_code=400, detail="No email in Google response")
    return claims
