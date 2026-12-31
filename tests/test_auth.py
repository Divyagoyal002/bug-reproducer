"""Google sign-in, individual and team accounts, history and the daily limit. No network."""

import base64
import json
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest
from fastapi.testclient import TestClient

from src import auth, service, web
from src.config import load_auth_settings
from src.schemas import ReproReport
from src.store import LimitReached, close_pools

REQUEST = {"repo_url": "https://github.com/owner/repo", "issue": "average([]) crashes"}


@pytest.fixture(params=["sqlite", "postgres"])
def database(request, monkeypatch, tmp_path):
    """Each test runs on SQLite, and on Postgres if TEST_DATABASE_URL is set.

    Postgres tests work in a schema of their own and drop only that.
    """
    if request.param == "sqlite":
        monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "app.db"))
        yield
        return
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to test against Postgres")
    schema = f"test_{secrets.token_hex(6)}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        joiner = "&" if "?" in url else "?"
        monkeypatch.setenv("DATABASE_URL", f"{url}{joiner}options=-csearch_path%3D{schema}")
        try:
            yield
        finally:
            close_pools()
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture(autouse=True)
def google(monkeypatch, database):
    """Sign-in switched on, with its own database and a run that does nothing."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "client-secret")
    report = ReproReport(
        status="REPRODUCED", iterations_used=1, total_duration_sec=1, summary="found"
    )
    monkeypatch.setattr(service, "run_pipeline", lambda *args: (report, None))


def browser():
    return TestClient(web.app, follow_redirects=False)


def start_sign_in(client):
    location = client.get("/auth/login").headers["location"]
    return {key: values[0] for key, values in parse_qs(urlsplit(location).query).items()}


def claims_for(email, sent_nonce, **changes):
    claims = {
        "iss": "https://accounts.google.com",
        "aud": "client-id",
        "exp": time.time() + 60,
        "nonce": sent_nonce,
        "email_verified": True,
        "sub": f"sub-{email}",
        "email": email,
        "name": email.split("@")[0],
    }
    return claims | changes


def sign_in(monkeypatch, email, account=None, **claim_changes):
    """A browser signed in as `email`. `account` finishes the sign-up."""
    client = browser()
    query = start_sign_in(client)
    claims = claims_for(email, query["nonce"], **claim_changes)
    monkeypatch.setattr(auth, "exchange_code", lambda *args: claims)
    client.get("/auth/callback", params={"code": "c", "state": query["state"]})
    if account:
        assert client.post("/api/account", json=account).status_code == 200
    return client


def individual(monkeypatch, email="ann@example.com"):
    return sign_in(monkeypatch, email, {"type": "individual"})


def owner(monkeypatch, email="olga@example.com", name="Core"):
    return sign_in(monkeypatch, email, {"type": "team", "team_name": name})


def invite_and_join(monkeypatch, team_owner, email):
    assert team_owner.post("/api/team/invites", json={"email": email}).status_code == 200
    member = sign_in(monkeypatch, email)
    team_id = member.get("/api/me").json()["invites"][0]["team_id"]
    choice = {"type": "join", "team_id": team_id}
    assert member.post("/api/account", json=choice).status_code == 200
    return member


# ---- signing in ----------------------------------------------------------------------


def test_login_sends_the_browser_to_google():
    response = browser().get("/auth/login")

    assert response.status_code == 302
    assert response.headers["location"].startswith(auth.AUTHORIZE_URL)
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["redirect_uri"] == ["http://testserver/auth/callback"]
    assert query["code_challenge_method"] == ["S256"]
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie
    assert "client-secret" not in response.headers["location"]


def test_a_public_https_address_is_used_and_cookies_are_secure(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://app.onrender.com/")

    response = browser().get("/auth/login")

    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["redirect_uri"] == ["https://app.onrender.com/auth/callback"]
    assert "secure" in response.headers["set-cookie"].lower()


def test_signing_in_creates_a_session_and_asks_for_the_account_type(monkeypatch):
    client = sign_in(monkeypatch, "Ann@Example.com")

    me = client.get("/api/me").json()
    assert me["user"] == {"email": "ann@example.com", "name": "Ann", "account_type": None}
    # No runs until the sign-up is finished.
    assert client.post("/api/reproduce", json=REQUEST).status_code == 403


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": "another-app"},
        {"iss": "https://evil.example"},
        {"exp": 1},
        {"nonce": "stale"},
        {"email_verified": False},
    ],
    ids=["audience", "issuer", "expired", "nonce", "unverified-email"],
)
def test_a_bad_id_token_does_not_sign_in(monkeypatch, changes):
    client = sign_in(monkeypatch, "ann@example.com", **changes)

    assert client.get("/api/me").json()["user"] is None


def test_a_wrong_state_never_reaches_google(monkeypatch):
    client = browser()
    start_sign_in(client)
    monkeypatch.setattr(auth, "exchange_code", lambda *args: pytest.fail("code was exchanged"))

    response = client.get("/auth/callback", params={"code": "c", "state": "forged"})

    assert response.headers["location"] == "/login?signin=failed"
    assert client.get("/api/me").json()["user"] is None


def test_a_callback_without_a_sign_in_is_refused():
    response = browser().get("/auth/callback", params={"code": "c", "state": "s"})

    assert response.headers["location"] == "/login?signin=failed"


def test_the_code_is_exchanged_with_the_secret_and_verifier(monkeypatch):
    sent = {}
    payload = base64.urlsafe_b64encode(json.dumps({"sub": "1"}).encode()).decode().rstrip("=")

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"id_token": f"header.{payload}.signature"}

    def post(url, data, timeout):
        sent.update(data, url=url)
        return Reply()

    monkeypatch.setattr(auth.httpx, "post", post)

    claims = auth.exchange_code("the-code", "the-verifier", "http://x/cb", load_auth_settings())

    assert claims == {"sub": "1"}
    assert sent["url"] == auth.TOKEN_URL
    assert (sent["code"], sent["code_verifier"]) == ("the-code", "the-verifier")
    assert sent["client_secret"] == "client-secret"


def test_signing_out_ends_the_session(monkeypatch):
    client = individual(monkeypatch)
    token = client.cookies[auth.SESSION_COOKIE]

    assert client.post("/auth/logout").status_code == 204

    again = browser()
    again.cookies.set(auth.SESSION_COOKIE, token)  # a copied cookie is dead too
    assert again.get("/api/me").json()["user"] is None


# ---- who may run ---------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/api/reproduce", "/api/reproduce/stream"])
def test_runs_need_a_sign_in(path):
    assert browser().post(path, json=REQUEST).status_code == 401


def test_the_access_token_still_works_without_a_session_or_limit(monkeypatch):
    monkeypatch.setenv("APP_ACCESS_TOKEN", "s3cret")
    monkeypatch.setenv("DAILY_RUN_LIMIT", "0")
    client = browser()

    response = client.post("/api/reproduce", json=REQUEST, headers={"X-Access-Token": "s3cret"})

    assert response.status_code == 200
    wrong = client.post("/api/reproduce", json=REQUEST, headers={"X-Access-Token": "nope"})
    assert wrong.status_code == 401


@pytest.mark.parametrize("path", ["/api/reproduce", "/api/reproduce/stream"])
def test_each_user_has_a_daily_limit(monkeypatch, path):
    monkeypatch.setenv("DAILY_RUN_LIMIT", "2")
    ann = individual(monkeypatch)
    bob = individual(monkeypatch, "bob@example.com")

    codes = [ann.post(path, json=REQUEST).status_code for _ in range(3)]

    assert codes == [200, 200, 429]
    assert "Daily limit of 2" in ann.post(path, json=REQUEST).json()["detail"]
    assert ann.get("/api/me").json()["runs_today"] == 2
    assert bob.post(path, json=REQUEST).status_code == 200
    assert not service._running.locked()  # a refused run frees the lock


def test_a_busy_server_does_not_use_up_the_limit(monkeypatch):
    ann = individual(monkeypatch)

    with service._running:
        assert ann.post("/api/reproduce", json=REQUEST).status_code == 429

    assert ann.get("/api/me").json()["runs_today"] == 0


def test_config_says_auth_is_required():
    assert browser().get("/api/config").json()["auth_required"] is True


def test_requests_at_the_same_moment_cannot_pass_the_limit(monkeypatch):
    individual(monkeypatch)
    user = auth.store().session_user(auth.store().sign_in("sub-ann@example.com", "a@b.co", "a"))

    def start(_):
        try:
            auth.store().start_run(user, {}, limit=3)
        except LimitReached:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(start, range(16))) == 3


# ---- teams and history ---------------------------------------------------------------


def history_of(client):
    return [(run["by"], run["request"]["issue"]) for run in client.get("/api/runs").json()]


def run(client, issue):
    assert client.post("/api/reproduce", json=REQUEST | {"issue": issue}).status_code == 200


def test_individuals_see_only_their_own_runs(monkeypatch):
    ann, bob = individual(monkeypatch), individual(monkeypatch, "bob@example.com")

    run(ann, "ann's bug")

    assert history_of(ann) == [("ann@example.com", "ann's bug")]
    assert history_of(bob) == []


def test_an_invited_person_chooses_whether_to_join(monkeypatch):
    olga = owner(monkeypatch)
    olga.post("/api/team/invites", json={"email": "Mia@example.com"})

    mia = sign_in(monkeypatch, "mia@example.com")
    me = mia.get("/api/me").json()

    assert me["team"] is None  # not joined just by being invited
    assert [i["team_name"] for i in me["invites"]] == ["Core"]
    assert olga.get("/api/me").json()["team"]["members"][1]["status"] == "invited"

    mia.post(f"/api/invites/{me['invites'][0]['team_id']}/decline")
    assert mia.get("/api/me").json()["invites"] == []
    assert len(olga.get("/api/me").json()["team"]["members"]) == 1


def test_team_members_share_runs_and_outsiders_do_not_see_them(monkeypatch):
    olga = owner(monkeypatch)
    mia = invite_and_join(monkeypatch, olga, "mia@example.com")
    outsider = owner(monkeypatch, "eve@example.com", "Other")

    run(olga, "from olga")
    run(mia, "from mia")

    both = [("mia@example.com", "from mia"), ("olga@example.com", "from olga")]
    assert history_of(olga) == both and history_of(mia) == both
    assert history_of(outsider) == []


def test_a_removed_member_loses_access_to_the_teams_runs(monkeypatch):
    olga = owner(monkeypatch)
    mia = invite_and_join(monkeypatch, olga, "mia@example.com")
    run(olga, "from olga")
    run(mia, "from mia")

    assert olga.delete("/api/team/members/mia@example.com").status_code == 200

    assert history_of(mia) == []
    assert mia.get("/api/me").json()["user"]["account_type"] == "individual"
    assert len(history_of(olga)) == 2  # team runs stay with the team


def test_deleting_a_team_gives_each_member_their_own_runs_back(monkeypatch):
    olga = owner(monkeypatch)
    mia = invite_and_join(monkeypatch, olga, "mia@example.com")
    run(mia, "from mia")

    assert olga.delete("/api/team").status_code == 200

    assert history_of(mia) == [("mia@example.com", "from mia")]
    assert history_of(olga) == []
    assert olga.get("/api/me").json()["team"] is None


def test_a_member_whose_google_address_changes_can_still_leave(monkeypatch):
    olga = owner(monkeypatch)
    invite_and_join(monkeypatch, olga, "mia@example.com")
    renamed = sign_in(monkeypatch, "mia.new@example.com", sub="sub-mia@example.com")

    assert renamed.delete("/api/team/members/mia.new@example.com").status_code == 200
    assert renamed.get("/api/me").json()["team"] is None


def test_only_the_owner_manages_the_team(monkeypatch):
    olga = owner(monkeypatch)
    mia = invite_and_join(monkeypatch, olga, "mia@example.com")

    assert mia.post("/api/team/invites", json={"email": "x@example.com"}).status_code == 403
    assert mia.delete("/api/team/members/olga@example.com").status_code == 403
    assert mia.delete("/api/team").status_code == 403
    assert olga.delete("/api/team/members/olga@example.com").status_code == 409
    assert mia.delete("/api/team/members/mia@example.com").status_code == 200  # leaving


def test_a_user_cannot_join_without_an_invitation_or_be_in_two_teams(monkeypatch):
    olga = owner(monkeypatch)
    eve = individual(monkeypatch, "eve@example.com")

    assert eve.post("/api/account", json={"type": "join", "team_id": 1}).status_code == 409
    assert olga.post("/api/account", json={"type": "team", "team_name": "2"}).status_code == 409
    assert olga.post("/api/account", json={"type": "individual"}).status_code == 409


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/runs"),
        ("post", "/api/invites/1/decline"),
        ("delete", "/api/team"),
        ("delete", "/api/team/members/a@b.co"),
    ],
)
def test_account_endpoints_need_a_session(method, path):
    assert getattr(browser(), method)(path).status_code == 401


# ---- switched off --------------------------------------------------------------------


def test_without_google_credentials_nothing_changes(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID")
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
    client = browser()

    assert client.get("/api/me").json() == {"google_auth": False, "user": None}
    assert client.get("/auth/login").status_code == 404
    assert client.get("/api/runs").status_code == 404
    assert client.post("/api/reproduce", json=REQUEST).status_code == 200


@pytest.mark.parametrize("name", ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"])
def test_half_configured_sign_in_is_an_error_not_an_open_app(monkeypatch, name):
    monkeypatch.delenv(name)

    with pytest.raises(ValueError, match="Set both"):
        load_auth_settings()


def test_signed_out_visitors_get_only_the_sign_in_page():
    client = browser()

    response = client.get("/")

    assert (response.status_code, response.headers["location"]) == (303, "/login")
    page = client.get("/login").text
    assert 'href="/auth/login"' in page and "<style>" in page
    assert 'id="form"' not in page and "__" not in page
    assert 'role="alert" hidden' in page
    assert 'role="alert" >' in client.get("/login?signin=failed").text


def test_signed_in_users_get_the_app(monkeypatch):
    client = individual(monkeypatch)

    page = client.get("/").text

    for text in ('id="form"', 'id="onboarding"', 'data-view="account"', "Just me"):
        assert text in page
    assert client.get("/login").headers["location"] == "/"


def test_without_google_there_is_no_sign_in_page(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID")
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")

    assert browser().get("/login").headers["location"] == "/"
    assert 'id="form"' in browser().get("/").text


def test_a_database_that_is_down_is_a_503(monkeypatch):
    client = individual(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret-pw@127.0.0.1:1/none")
    monkeypatch.setattr(
        "src.store._pool",
        lambda url: (_ for _ in ()).throw(psycopg.OperationalError("connection refused")),
    )

    response = client.get("/api/me")

    assert response.status_code == 503
    assert response.json() == {"detail": "The database is unavailable. Try again shortly."}


def test_the_database_url_must_be_postgres_and_is_not_printed(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mysql://u:secret-pw@host/db")
    with pytest.raises(ValueError, match="must start with postgres"):
        load_auth_settings()

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret-pw@host/db")
    assert "secret-pw" not in repr(load_auth_settings())
