"""Sign-in with Google (OpenID Connect), and the account, team and history endpoints.

All of it is off unless GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are set.
"""

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Annotated, Literal
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field

from src.config import AuthSettings, load_auth_settings
from src.store import SESSION_SEC, AccountError, Store, Team, User

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
SESSION_COOKIE = "session"
STATE_COOKIE = "oauth_state"

log = logging.getLogger(__name__)
router = APIRouter()


def store() -> Store:
    return Store(load_auth_settings().database)


def _enabled() -> AuthSettings:
    settings = load_auth_settings()
    if not settings.enabled:
        raise HTTPException(404, "Google sign-in is not set up on this server.")
    return settings


def current_user(request: Request) -> User | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token or not load_auth_settings().enabled:
        return None
    return store().session_user(token)


def signed_in(request: Request) -> User:
    _enabled()
    user = current_user(request)
    if user is None:
        raise HTTPException(401, "Sign in with Google first.")
    return user


# For endpoints that need a signed-in user.
SignedIn = Annotated[User, Depends(signed_in)]


# ---- the OAuth flow -----------------------------------------------------------------


def _base_url(request: Request, settings: AuthSettings) -> str:
    return settings.public_url or str(request.base_url).rstrip("/")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@router.get("/auth/login")
def login(request: Request) -> RedirectResponse:
    settings = _enabled()
    base = _base_url(request, settings)
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    query = urlencode(
        {
            "client_id": settings.client_id,
            "redirect_uri": f"{base}/auth/callback",
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
    )
    response = RedirectResponse(f"{AUTHORIZE_URL}?{query}", status_code=302)
    response.set_cookie(
        STATE_COOKIE,
        f"{state}.{nonce}.{verifier}",
        max_age=600,
        path="/auth",
        httponly=True,
        samesite="lax",
        secure=base.startswith("https://"),
    )
    return response


def exchange_code(code: str, verifier: str, redirect_uri: str, settings: AuthSettings) -> dict:
    """Trade the code for Google's ID token and return its claims.

    The token comes straight from Google over TLS in reply to our client secret, so its
    signature does not need checking (OpenID Connect Core, section 3.1.3.7).
    """
    reply = httpx.post(
        TOKEN_URL,
        data={
            "code": code,
            "client_id": settings.client_id,
            "client_secret": settings.client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        timeout=10,
    )
    reply.raise_for_status()
    payload = reply.json()["id_token"].split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def _check_claims(claims: dict, nonce: str, client_id: str) -> None:
    if claims.get("iss") not in ISSUERS or claims.get("aud") != client_id:
        raise ValueError("the ID token is not from Google for this app")
    if claims.get("exp", 0) < time.time():
        raise ValueError("the ID token has expired")
    if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
        raise ValueError("the ID token is for a different sign-in")
    if claims.get("email_verified") is not True:
        raise ValueError("the Google account's email is not verified")


@router.get("/auth/callback")
def callback(request: Request, code: str = "", state: str = "") -> RedirectResponse:
    settings = _enabled()
    base = _base_url(request, settings)
    response = RedirectResponse("/login?signin=failed", status_code=303)
    response.delete_cookie(STATE_COOKIE, path="/auth")
    try:
        saved, nonce, verifier = request.cookies.get(STATE_COOKIE, "").split(".")
        # The state ties this reply to the browser that asked to sign in.
        if not code or not hmac.compare_digest(state.encode(), saved.encode()):
            raise ValueError("the state does not match, or there is no code")
        claims = exchange_code(code, verifier, f"{base}/auth/callback", settings)
        _check_claims(claims, nonce, settings.client_id)
        token = store().sign_in(
            claims["sub"], claims["email"], claims.get("name") or claims["email"]
        )
    except (ValueError, KeyError, IndexError, httpx.HTTPError) as exc:
        log.warning("Google sign-in failed: %s: %s", type(exc).__name__, exc)
        return response
    log.info("a user signed in")
    response.headers["location"] = "/"
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_SEC,
        httponly=True,
        samesite="lax",
        secure=base.startswith("https://"),
    )
    return response


@router.post("/auth/logout", status_code=204)
def logout(request: Request) -> Response:
    _enabled()
    if token := request.cookies.get(SESSION_COOKIE):
        store().sign_out(token)
    response = Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE)
    return response


# ---- account, team and history ------------------------------------------------------


@router.get("/api/me")
def me(request: Request) -> dict:
    """Public: says whether sign-in is on and, for a session, who is signed in."""
    settings = load_auth_settings()
    user = current_user(request)
    if user is None:
        return {"google_auth": settings.enabled, "user": None}
    accounts = store()
    team = accounts.team_of(user)
    return {
        "google_auth": True,
        "user": {"email": user.email, "name": user.name, "account_type": user.account_type},
        "team": team
        and {"name": team.name, "role": team.role, "members": accounts.members(team.id)},
        "invites": [] if team else accounts.invites_for(user),
        "runs_today": accounts.runs_today(user),
        "daily_limit": settings.daily_run_limit,
    }


class AccountChoice(BaseModel):
    type: Literal["individual", "team", "join"]
    team_name: str | None = Field(default=None, max_length=80)
    team_id: int | None = None


class Invite(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)


def _owned_team(user: User) -> Team:
    team = store().team_of(user)
    if team is None or team.role != "owner":
        raise HTTPException(403, "Only the team owner can do that.")
    return team


@router.post("/api/account")
def choose_account(choice: AccountChoice, user: SignedIn) -> dict:
    """Finish signing up, or later create or join a team."""
    try:
        if choice.type == "individual":
            store().set_individual(user)
        elif choice.type == "team":
            name = (choice.team_name or "").strip()
            if not name:
                raise AccountError("Give the team a name.")
            store().create_team(user, name)
        else:
            store().accept_invite(user, choice.team_id or 0)
    except AccountError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@router.post("/api/invites/{team_id}/decline")
def decline(team_id: int, user: SignedIn) -> dict:
    store().decline_invite(user, team_id)
    return {"ok": True}


@router.post("/api/team/invites")
def invite(body: Invite, user: SignedIn) -> dict:
    """No email is sent: the invitation shows up when that address signs in."""
    team = _owned_team(user)
    try:
        store().invite(team, body.email, user.email)
    except AccountError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@router.delete("/api/team/members/{email}")
def remove_member(email: str, user: SignedIn) -> dict:
    """The owner removes anyone else; a member can only remove themselves."""
    team = store().team_of(user)
    if team is None or (team.role != "owner" and email.lower() != user.email):
        raise HTTPException(403, "Only the team owner can do that.")
    try:
        store().remove_member(team.id, email)
    except AccountError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@router.delete("/api/team")
def delete_team(user: SignedIn) -> dict:
    store().delete_team(_owned_team(user).id)
    return {"ok": True}


@router.get("/api/runs")
def runs(user: SignedIn) -> list[dict]:
    return store().history(user)


class UserRun:
    """Records one signed-in user's run: counted when it starts, saved when it ends."""

    def __init__(self, user: User) -> None:
        self.user = user
        self.id = 0

    def start(self, request: BaseModel) -> None:
        limit = load_auth_settings().daily_run_limit
        self.id = store().start_run(self.user, request.model_dump(), limit)

    def finish(self, response: BaseModel) -> None:
        store().finish_run(self.id, response.model_dump_json())
