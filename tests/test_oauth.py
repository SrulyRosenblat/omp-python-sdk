"""Tests for omp.oauth against the stand-in authorization server in tests/authserver.py."""

import base64
import json
import os
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from omp import oauth

try:
    from authserver import AuthServer, ProtectedResource
except ImportError:  # tests/ became a package
    from tests.authserver import AuthServer, ProtectedResource


# --- fixtures ------------------------------------------------------------------------------


class Clock:
    """Moves `omp.oauth`'s clock forward without sleeping."""

    def __init__(self):
        self.offset = 0

    def __call__(self):
        return time.time() + self.offset

    def advance(self, seconds):
        self.offset += seconds


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(oauth, "_now", c)
    return c


@pytest.fixture
def auth():
    with AuthServer() as server:
        yield server


@pytest.fixture
def resource(auth):
    with ProtectedResource(auth) as res:
        yield res


_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _Stop(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_no_redirect = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Stop())


class Browser:
    """Stands in for webbrowser.open: fetches the authorize URL and follows the redirect."""

    def __init__(self, tamper=None):
        self.calls = []
        self.tamper = tamper

    def __call__(self, url):
        self.calls.append(url)
        try:
            with _no_redirect.open(url, timeout=10):
                return True
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location")
            if not location:
                return True
        if self.tamper:
            location = self.tamper(location)
        try:
            with _direct.open(location, timeout=10):
                pass
        except urllib.error.HTTPError:
            pass
        return True

    @property
    def params(self):
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.calls[-1]).query))


def no_browser(url):
    raise AssertionError(f"the browser should not open: {url}")


def grants(auth):
    return [p.get("grant_type") for name, p in auth.requests if name == "token"]


# --- client credentials --------------------------------------------------------------------


def test_client_credentials_caches_and_refetches(auth, resource, clock):
    auth.add_client("svc", "s3cret")
    cc = oauth.client_credentials("svc", "s3cret", token_url=auth.issuer + "/token")
    first = cc.token(resource.url)
    assert resource.get(first)[0] == 200
    assert cc.token(resource.url) == first
    assert auth.counts["token"] == 1
    request = auth.requests[-1][1]
    assert request["grant_type"] == "client_credentials"
    assert request["scope"] == "omp:read omp:write"
    assert request["resource"] == resource.url
    assert "client_secret" not in request  # sent with HTTP Basic

    clock.advance(auth.expires_in)  # past expiry, minus the margin
    second = cc.token(resource.url)
    assert second != first and auth.counts["token"] == 2

    cc.rejected(resource.url, None)
    third = cc.token(resource.url)
    assert third not in (first, second) and auth.counts["token"] == 3
    assert resource.get(third)[0] == 200


def test_client_credentials_wrong_secret(auth, resource):
    auth.add_client("svc", "s3cret")
    cc = oauth.client_credentials("svc", "nope", issuer=auth.issuer)
    with pytest.raises(oauth.OAuthError, match="invalid_client") as info:
        cc.token(resource.url)
    assert info.value.error == "invalid_client"
    assert auth.issuer + "/token" in str(info.value)


def test_client_credentials_with_issuer(auth, resource):
    auth.add_client("svc", "s3cret")
    cc = oauth.client_credentials("svc", "s3cret", issuer=auth.issuer, scope="omp:read")
    assert auth.active(cc.token(resource.url))["scope"] == "omp:read"
    assert resource.counts["metadata"] == 0  # no resource discovery needed


# --- discovery -----------------------------------------------------------------------------


def test_discovery_from_www_authenticate(auth):
    auth.add_client("svc", "s3cret")
    with ProtectedResource(auth, metadata_path="/meta/prm") as res:
        status, header = res.get(None)
        assert status == 401
        assert header == f'Bearer resource_metadata="{res.url}/meta/prm"'
        cc = oauth.client_credentials("svc", "s3cret")
        cc.rejected(res.url, header)
        assert res.get(cc.token(res.url))[0] == 200
        assert res.counts["metadata"] == 1
        assert auth.counts["metadata"] == 1


def test_discovery_from_well_known(auth):
    auth.add_client("svc", "s3cret")
    with ProtectedResource(auth, advertise=False) as res:
        status, header = res.get(None)
        assert status == 401 and header == "Bearer"
        cc = oauth.client_credentials("svc", "s3cret")
        assert res.get(cc.token(res.url + "/"))[0] == 200
        assert res.counts["metadata"] == 1


def test_discovery_falls_back_to_openid_configuration():
    with AuthServer(metadata="oidc") as auth, ProtectedResource(auth) as res:
        auth.add_client("svc", "s3cret")
        cc = oauth.client_credentials("svc", "s3cret")
        assert res.get(cc.token(res.url))[0] == 200
        assert auth.counts["oidc"] == 1 and auth.counts["metadata"] == 0


def test_discovery_without_metadata_is_a_clear_error(auth):
    cc = oauth.client_credentials("svc", "s3cret")
    with pytest.raises(oauth.OAuthError, match="no protected resource metadata"):
        cc.token(auth.issuer)  # the auth server is not a protected resource


def test_discovery_rejects_metadata_for_another_resource(resource):
    cc = oauth.client_credentials("svc", "s3cret")
    with pytest.raises(oauth.OAuthError, match="is for"):
        cc.token(resource.url + "/elsewhere")  # only the root document exists, for another URL


# --- the https rule ------------------------------------------------------------------------


@pytest.fixture
def traffic(monkeypatch):
    sent = []

    def fake_send(request):
        sent.append(request.full_url)
        raise AssertionError(f"no request should be sent: {request.full_url}")

    monkeypatch.setattr(oauth, "_send", fake_send)
    return sent


def test_plain_http_is_refused_before_any_request(traffic):
    with pytest.raises(oauth.OAuthError, match="https"):
        oauth.client_credentials("a", "b", token_url="http://auth.example.com/token")
    with pytest.raises(oauth.OAuthError, match="https"):
        oauth.client_credentials("a", "b", issuer="http://auth.example.com")
    with pytest.raises(oauth.OAuthError, match="http://memory.example.com"):
        oauth.client_credentials("a", "b").token("http://memory.example.com")
    browser = Browser()
    with pytest.raises(oauth.OAuthError, match="https"):
        oauth.login("app", open_browser=browser, cache=None).token("http://memory.example.com")
    with pytest.raises(oauth.OAuthError, match="https"):
        oauth.introspection("http://auth.example.com/introspect", "a", "b")
    with pytest.raises(oauth.OAuthError, match="https"):
        oauth.jwt("http://auth.example.com")
    assert traffic == [] and browser.calls == []
    # loopback and https are fine
    oauth.client_credentials("a", "b", token_url="http://127.0.0.1:9/token")
    oauth.client_credentials("a", "b", token_url="http://localhost:9/token")
    oauth.client_credentials("a", "b", token_url="http://[::1]:9/token")
    oauth.introspection("https://auth.example.com/introspect", "a", "b")


def test_plain_http_authorization_server_from_metadata_is_refused(monkeypatch):
    sent = []

    def fake_send(request):
        sent.append(request.full_url)
        doc = {"resource": "http://127.0.0.1:9", "authorization_servers": ["http://evil.example"]}
        return 200, json.dumps(doc).encode()

    monkeypatch.setattr(oauth, "_send", fake_send)
    with pytest.raises(oauth.OAuthError, match="http://evil.example"):
        oauth.client_credentials("a", "b").token("http://127.0.0.1:9")
    assert sent == ["http://127.0.0.1:9/.well-known/oauth-protected-resource"]


# --- login ---------------------------------------------------------------------------------


def test_login_with_client_id(auth, resource, tmp_path):
    auth.add_client("app")
    browser = Browser()
    lg = oauth.login("app", open_browser=browser, cache=tmp_path / "tokens.json")
    assert browser.calls == []  # nothing happens until the first token()
    token = lg.token(resource.url)
    assert resource.get(token)[0] == 200
    assert len(browser.calls) == 1
    params = browser.params
    assert params["client_id"] == "app"
    assert params["code_challenge_method"] == "S256"
    assert params["resource"] == resource.url
    assert params["scope"] == "omp:read omp:write"
    assert params["state"]
    assert params["redirect_uri"].startswith("http://127.0.0.1:")
    exchange = auth.requests[-1][1]
    assert exchange["grant_type"] == "authorization_code"
    assert exchange["code_verifier"] and exchange["resource"] == resource.url
    assert lg.token(resource.url) == token and len(browser.calls) == 1


def test_login_with_dynamic_registration(auth, resource, tmp_path):
    browser = Browser()
    lg = oauth.login(open_browser=browser, cache=tmp_path / "tokens.json", client_name="tester")
    token = lg.token(resource.url)
    assert resource.get(token)[0] == 200
    assert auth.counts["register"] == 1
    registration = [p for name, p in auth.requests if name == "register"][0]
    assert registration["client_name"] == "tester"
    assert registration["token_endpoint_auth_method"] == "none"
    assert browser.params["client_id"].startswith("dyn-")
    cached = json.loads((tmp_path / "tokens.json").read_text())[resource.url]
    assert cached["client"]["client_id"] == browser.params["client_id"]


def test_login_without_registration_needs_client_id():
    with AuthServer(registration=False) as auth, ProtectedResource(auth) as res:
        lg = oauth.login(open_browser=Browser(), cache=None)
        with pytest.raises(oauth.OAuthError, match="dynamic client registration"):
            lg.token(res.url)


def test_login_refreshes_on_expiry_and_rejection(auth, resource, clock, tmp_path):
    browser = Browser()
    lg = oauth.login(open_browser=browser, cache=tmp_path / "tokens.json")
    first = lg.token(resource.url)
    clock.advance(auth.expires_in)
    second = lg.token(resource.url)
    assert second != first and resource.get(second)[0] == 200
    lg.rejected(resource.url, None)
    third = lg.token(resource.url)
    assert third != second and resource.get(third)[0] == 200
    assert grants(auth) == ["authorization_code", "refresh_token", "refresh_token"]
    assert len(browser.calls) == 1 and auth.counts["register"] == 1


def test_login_signs_in_again_when_refresh_is_revoked(auth, resource, clock, tmp_path):
    browser = Browser()
    lg = oauth.login(open_browser=browser, cache=tmp_path / "tokens.json")
    lg.token(resource.url)
    auth.revoke_refresh()
    clock.advance(auth.expires_in)
    token = lg.token(resource.url)
    assert resource.get(token)[0] == 200
    assert grants(auth) == ["authorization_code", "refresh_token", "authorization_code"]
    assert len(browser.calls) == 2
    assert auth.counts["register"] == 1  # the registered client is reused


def test_login_state_mismatch_is_an_error(auth, resource):
    def tamper(location):
        parts = urllib.parse.urlsplit(location)
        query = dict(urllib.parse.parse_qsl(parts.query), state="forged")
        return parts._replace(query=urllib.parse.urlencode(query)).geturl()

    lg = oauth.login(open_browser=Browser(tamper), cache=None)
    with pytest.raises(oauth.OAuthError, match="state") as info:
        lg.token(resource.url)
    assert info.value.error == "state_mismatch"
    assert grants(auth) == []  # the code was never exchanged


def test_login_wrong_pkce_verifier_is_rejected(auth, resource, monkeypatch):
    real = oauth._pkce
    monkeypatch.setattr(oauth, "_pkce", lambda: ("not-the-verifier-" + "x" * 40, real()[1]))
    lg = oauth.login(open_browser=Browser(), cache=None)
    with pytest.raises(oauth.OAuthError, match="PKCE verifier") as info:
        lg.token(resource.url)
    assert info.value.error == "invalid_grant"


def test_login_cache_file_is_private_and_reused(auth, resource, tmp_path):
    path = tmp_path / "sub" / "tokens.json"
    token = oauth.login(open_browser=Browser(), cache=str(path)).token(resource.url)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    data = json.loads(path.read_text())
    assert data[resource.url]["access_token"] == token
    assert data[resource.url]["refresh_token"].startswith("rt-")
    again = oauth.login(open_browser=no_browser, cache=str(path))
    assert again.token(resource.url + "/") == token
    assert auth.counts["token"] == 1


def test_login_cache_none_writes_nothing(auth, resource, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    browser = Browser()
    token = oauth.login(open_browser=browser, cache=None).token(resource.url)
    assert resource.get(token)[0] == 200
    assert list(tmp_path.iterdir()) == []
    oauth.login(open_browser=browser, cache=None).token(resource.url)
    assert len(browser.calls) == 2


def test_login_times_out(auth, resource):
    lg = oauth.login(open_browser=lambda url: True, cache=None, timeout=0.5)
    with pytest.raises(oauth.OAuthError, match="timed out"):
        lg.token(resource.url)


# --- verifiers -----------------------------------------------------------------------------


def test_static_tokens():
    verify = oauth.static_tokens({"t-read": ["omp:read"], "t-all": oauth.SCOPES})
    assert verify("t-read") == ["omp:read"]
    assert verify("t-all") == list(oauth.SCOPES)
    assert verify("t-rea") is None
    assert verify("") is None


@pytest.fixture
def introspect(auth):
    auth.add_client("store", "store-secret")
    return oauth.introspection(
        auth.issuer + "/introspect", "store", "store-secret", authorization_servers=[auth.issuer]
    )


def test_introspection(auth, introspect, clock):
    assert introspect.authorization_servers == [auth.issuer]
    token = auth.issue(scope="omp:read omp:forget")
    assert introspect(token) == ["omp:read", "omp:forget"]
    assert introspect(token) == ["omp:read", "omp:forget"]
    assert auth.counts["introspect"] == 1  # cached
    clock.advance(61)
    assert introspect(token) == ["omp:read", "omp:forget"]
    assert auth.counts["introspect"] == 2  # cache_seconds passed

    assert introspect("unknown") is None
    assert introspect(auth.issue(expires_in=-10)) is None
    inactive = auth.issue()
    auth.expire(inactive)
    assert introspect(inactive) is None


def test_introspection_cache_never_outlives_exp(auth, introspect, clock):
    token = auth.issue(expires_in=5)
    assert introspect(token) == ["omp:read", "omp:write"]
    clock.advance(10)
    assert introspect(token) is None
    assert auth.counts["introspect"] == 2


def test_introspection_bad_credentials(auth):
    auth.add_client("store", "store-secret")
    verify = oauth.introspection(auth.issuer + "/introspect", "store", "wrong")
    assert not hasattr(verify, "authorization_servers")
    with pytest.raises(oauth.OAuthError, match="/introspect"):
        verify(auth.issue())


@pytest.fixture(params=["RS256", "ES256"])
def jwt_auth(request):
    with AuthServer(token_format="jwt", alg=request.param) as server:
        yield server


AUD = "https://memory.example.com"


def _part(data):
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def test_jwt_valid(jwt_auth):
    verify = oauth.jwt(jwt_auth.issuer, audience=AUD)
    assert verify.authorization_servers == [jwt_auth.issuer]
    assert verify(jwt_auth.issue(resource=AUD, scope="omp:read")) == ["omp:read"]
    assert verify(jwt_auth.issue(resource=[AUD, "x"], scope=None, scp=["omp:write"])) == [
        "omp:write"
    ]
    assert jwt_auth.counts["metadata"] == 1 and jwt_auth.counts["jwks"] == 1


def test_jwt_rejections(jwt_auth):
    verify = oauth.jwt(jwt_auth.issuer, audience=AUD)
    now = int(time.time())
    assert verify(jwt_auth.issue(resource=AUD, iss="https://other.example")) is None
    assert verify(jwt_auth.issue(resource="https://other.example")) is None
    assert verify(jwt_auth.issue(resource=AUD, expires_in=-120)) is None
    assert verify(jwt_auth.issue(resource=AUD, nbf=now + 600)) is None
    assert verify(jwt_auth.issue(resource=AUD, exp=None)) is None
    assert verify("not a token") is None
    assert verify("a.b.c") is None

    good = jwt_auth.issue(resource=AUD, scope="omp:read")
    head, body, sig = good.split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    claims["scope"] = "omp:read omp:forget"
    assert verify(f"{head}.{_part(claims)}.{sig}") is None  # tampered claims
    flipped = sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB")
    assert verify(f"{head}.{body}.{flipped}") is None  # tampered signature

    none_head = _part({"alg": "none", "kid": jwt_auth.key.kid})
    assert verify(f"{none_head}.{body}.") is None
    other = "ES256" if jwt_auth.alg == "RS256" else "RS256"
    unlisted = oauth.jwt(jwt_auth.issuer, algorithms=(other,))
    assert unlisted(good) is None
    with pytest.raises(ValueError):
        oauth.jwt(jwt_auth.issuer, algorithms=("none",))
    with pytest.raises(ValueError):
        oauth.jwt(jwt_auth.issuer, algorithms=("HS256",))
    assert verify(good) == ["omp:read"]


def test_jwt_without_audience_and_with_jwks_url(jwt_auth):
    verify = oauth.jwt(jwt_auth.issuer, jwks_url=jwt_auth.issuer + "/jwks")
    assert verify(jwt_auth.issue(resource="https://anything.example")) == ["omp:read", "omp:write"]
    assert jwt_auth.counts["metadata"] == 0


def test_jwt_unknown_kid_refetches_once(jwt_auth, clock):
    verify = oauth.jwt(jwt_auth.issuer)
    assert verify(jwt_auth.issue()) is not None
    assert jwt_auth.counts["jwks"] == 1

    jwt_auth.rotate_key()
    rotated = jwt_auth.issue()
    clock.advance(10)
    assert verify(rotated) == ["omp:read", "omp:write"]
    assert jwt_auth.counts["jwks"] == 2  # one refetch found the new key

    claims = {"iss": jwt_auth.issuer, "exp": int(time.time()) + 600, "scope": "omp:read"}
    stranger = jwt_auth.sign(claims, header={"kid": "nobody"})
    assert verify(stranger) is None
    assert jwt_auth.counts["jwks"] == 2  # just refetched; not again so soon
    clock.advance(10)
    assert verify(stranger) is None
    assert jwt_auth.counts["jwks"] == 3  # one refetch, still unknown
    assert verify(stranger) is None
    assert jwt_auth.counts["jwks"] == 3
    assert verify(rotated) is not None and jwt_auth.counts["jwks"] == 3


def test_jwt_needs_cryptography(monkeypatch):
    for name in list(sys.modules):
        if name == "cryptography" or name.startswith("cryptography."):
            monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "cryptography", None)
    with pytest.raises(ImportError, match=r'pip install "omp-sdk\[jwt\]"'):
        oauth.jwt("https://auth.example.com")


# --- documents and headers -----------------------------------------------------------------


def test_resource_metadata():
    assert oauth.SCOPES == ("omp:read", "omp:write", "omp:forget")
    doc = oauth.resource_metadata(AUD, ["https://auth.example.com"])
    assert doc == {
        "resource": AUD,
        "authorization_servers": ["https://auth.example.com"],
        "scopes_supported": ["omp:read", "omp:write", "omp:forget"],
        "bearer_methods_supported": ["header"],
    }
    assert oauth.resource_metadata(AUD, [], scopes=["omp:read"])["scopes_supported"] == ["omp:read"]


def test_challenge():
    url = AUD + "/.well-known/oauth-protected-resource"
    assert oauth.challenge() == "Bearer"
    assert oauth.challenge(url) == f'Bearer resource_metadata="{url}"'
    assert (
        oauth.challenge(url, error="invalid_token")
        == f'Bearer resource_metadata="{url}", error="invalid_token"'
    )
    assert (
        oauth.challenge(error="insufficient_scope", scope="omp:forget")
        == 'Bearer error="insufficient_scope", scope="omp:forget"'
    )
    parsed = oauth._parse_challenge(oauth.challenge(url, error="invalid_token", scope="omp:read"))
    assert parsed == {"resource_metadata": url, "error": "invalid_token", "scope": "omp:read"}


# --- mistakes: clear errors, useful reprs --------------------------------------------------


def test_static_tokens_refuses_scopes_given_as_one_string():
    with pytest.raises(TypeError, match="list of strings"):
        oauth.static_tokens({"secret": "omp:read"})
    with pytest.raises(TypeError, match="non-empty string"):
        oauth.static_tokens({1: ["omp:read"]})
    with pytest.raises(TypeError, match="non-empty string"):
        oauth.static_tokens({"": ["omp:read"]})
    with pytest.raises(TypeError, match="must be a dict"):
        oauth.static_tokens(["secret"])
    assert oauth.static_tokens({"secret": ("omp:read",)})("secret") == ["omp:read"]


def test_client_side_arguments_are_checked_at_once():
    for client_id, secret in ((None, "s"), ("id", None), ("", "s"), ("id", 5)):
        with pytest.raises(TypeError, match="must be a non-empty string"):
            oauth.client_credentials(client_id, secret, token_url="http://127.0.0.1:9/token")
    for timeout in (0, -1, None, "300"):
        with pytest.raises(ValueError, match="timeout must be a positive number"):
            oauth.login(cache=None, timeout=timeout)
    with pytest.raises(TypeError, match="open_browser"):
        oauth.login(cache=None, open_browser=None)


def test_reprs_name_the_server_and_never_a_secret(tmp_path):
    cc = oauth.client_credentials("svc", "s3cret-value", token_url="http://127.0.0.1:9/token")
    assert repr(cc).startswith("ClientCredentials('svc'") and "127.0.0.1:9/token" in repr(cc)
    assert "discovered from the store" in repr(oauth.client_credentials("svc", "s3cret-value"))
    person = oauth.login("app", cache=str(tmp_path / "tokens.json"))
    assert repr(person).startswith("Login('app'") and "tokens.json" in repr(person)
    checker = oauth.introspection("http://127.0.0.1:9/introspect", "rs", "s3cret-value")
    assert repr(checker) == "Introspection('http://127.0.0.1:9/introspect', client_id='rs')"
    for thing in (cc, checker):
        assert "s3cret-value" not in repr(thing)


def test_unreachable_authorization_server_says_what_to_check():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    auth = oauth.client_credentials("svc", "secret", token_url=f"http://127.0.0.1:{port}/token")
    with pytest.raises(oauth.OAuthError, match="nothing is listening there") as info:
        auth.token("http://127.0.0.1:8800")
    assert info.value.url == f"http://127.0.0.1:{port}/token"


def test_discovery_without_metadata_says_what_to_pass(auth):
    with pytest.raises(oauth.OAuthError, match=r"pass issuer=.*token= to omp.connect\(\)"):
        oauth.client_credentials("svc", "s3cret").token(auth.issuer)  # not a protected resource


def test_an_answer_that_is_not_http_is_an_oauth_error():
    import socket
    import threading

    with socket.socket() as rude:
        rude.bind(("127.0.0.1", 0))
        rude.listen(1)

        def talk():
            conn, _ = rude.accept()
            conn.recv(1000)
            conn.sendall(b"220 smtp ready\r\n")
            conn.close()

        thread = threading.Thread(target=talk, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{rude.getsockname()[1]}/token"
        with pytest.raises(oauth.OAuthError, match="token endpoint request"):
            oauth.client_credentials("svc", "secret", token_url=url).token("http://127.0.0.1:1")
        thread.join()
