"""The client, the server and OAuth together, against the stand-in authorization server."""

import json
import socket
import urllib.error
import urllib.parse
import urllib.request

import pytest

import omp
from omp import oauth

try:
    from authserver import AuthServer
except ImportError:  # tests/ became a package
    from tests.authserver import AuthServer

ALL = "omp:read omp:write omp:forget"

_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _Stop(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_no_redirect = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Stop())


class Browser:
    """Stands in for webbrowser.open: fetches the authorize URL and follows the redirect."""

    def __init__(self):
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        try:
            with _no_redirect.open(url, timeout=10):
                return True
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location")
        try:
            with _direct.open(location, timeout=10):
                pass
        except urllib.error.HTTPError:
            pass
        return True


def grants(auth):
    return [p.get("grant_type") for name, p in auth.requests if name == "token"]


def challenge_of(url):
    """The status and WWW-Authenticate header of an unauthenticated pull."""
    try:
        with _direct.open(url + "/omp/changes", timeout=10) as response:
            return response.status, None
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("WWW-Authenticate")


@pytest.fixture
def auth():
    with AuthServer() as server:
        server.add_client("store", "store-secret")  # the store's own client, for introspection
        server.add_client("svc", "svc-secret")
        yield server


def introspecting(auth, **kwargs):
    return oauth.introspection(
        auth.issuer + "/introspect",
        "store",
        "store-secret",
        authorization_servers=[auth.issuer],
        **kwargs,
    )


def test_client_credentials_find_the_authorization_server_through_the_store(auth):
    with omp.serve(omp.MemoryStore(), auth=introspecting(auth, cache_seconds=0)) as server:
        status, header = challenge_of(server.url)
        assert status == 401
        assert f'resource_metadata="{server.metadata_url}"' in header
        doc = oauth.resource_metadata(server.url, [auth.issuer])
        with _direct.open(server.metadata_url, timeout=10) as response:
            assert json.loads(response.read()) == doc

        # no token URL and no issuer: only the store's address
        creds = oauth.client_credentials("svc", "svc-secret", scope=ALL)
        remote = omp.connect(server.url, auth=creds)
        m = remote.remember("Found the authorization server through the store.")
        assert omp.connect(server.url, auth=creds).get(m.identifier).body == m.body
        assert grants(auth) == ["client_credentials"]
        token_request = next(p for name, p in auth.requests if name == "token")
        assert token_request["resource"] == server.url

        # the token expires at the authorization server: the store's 401 challenge
        # is handed to the auth object, which rediscovers and gets a new token
        for token in list(auth.tokens):
            auth.expire(token)
        metadata_fetches = auth.counts["metadata"]
        assert remote.recall("authorization")[0].identifier == m.identifier
        assert grants(auth) == ["client_credentials", "client_credentials"]
        assert auth.counts["metadata"] == metadata_fetches + 1


def test_jwt_store_with_browser_login_and_dynamic_registration():
    pytest.importorskip("cryptography")
    with AuthServer(token_format="jwt", alg="ES256") as auth:
        verifier = oauth.jwt(auth.issuer)
        with omp.serve(omp.MemoryStore(), auth=verifier) as server:
            verifier.audience = server.url  # tokens must be issued for this store
            browser = Browser()
            login = oauth.login(open_browser=browser, cache=None, scope=ALL)
            remote = omp.connect(server.url, auth=login)
            m = remote.remember("Signed in through the browser.", title="login")
            remote.revise(m.identifier, "Signed in once, then quietly.")
            other = omp.connect(server.url, auth=login)
            assert other.get(m.identifier).body == "Signed in once, then quietly."
            other.forget(m.identifier)
            assert remote.get(m.identifier) is None

            assert len(browser.calls) == 1
            assert auth.counts["register"] == 1
            params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(browser.calls[0]).query))
            assert params["resource"] == server.url and params["client_id"].startswith("dyn-")
            assert server.store.get(m.identifier) is None

            # a token for another store is refused
            stranger = auth.issue(scope=ALL, resource="http://127.0.0.1:1")
            with pytest.raises(omp.RemoteError) as info:
                omp.connect(server.url, token=stranger).pull()
            assert info.value.status == 401


def test_expired_access_token_is_refreshed_without_the_caller_noticing(auth):
    with omp.serve(omp.MemoryStore(), auth=introspecting(auth, cache_seconds=0)) as server:
        browser = Browser()
        login = oauth.login(open_browser=browser, cache=None, scope=ALL)
        remote = omp.connect(server.url, auth=login)
        remote.remember("Before the token expired.")
        for token in list(auth.tokens):
            auth.expire(token)
        m = remote.remember("After the token expired.")
        assert server.store.get(m.identifier).body == "After the token expired."
        assert grants(auth) == ["authorization_code", "refresh_token"]
        assert len(browser.calls) == 1


def test_scopes_of_oauth_tokens_are_enforced(auth):
    with omp.serve(omp.MemoryStore(), auth=introspecting(auth)) as server:
        writer = omp.connect(
            server.url, auth=oauth.client_credentials("svc", "svc-secret", scope=ALL)
        )
        m = writer.remember("Written with every scope.")

        reader = omp.connect(
            server.url, auth=oauth.client_credentials("svc", "svc-secret", scope="omp:read")
        )
        assert reader.get(m.identifier).body == "Written with every scope."
        with pytest.raises(omp.RemoteError) as info:
            reader.remember("Not allowed.")
        assert (info.value.status, info.value.code) == (403, "forbidden")

        no_forget = omp.connect(
            server.url,
            auth=oauth.client_credentials("svc", "svc-secret", scope="omp:read omp:write"),
        )
        local = omp.MemoryStore()
        local.sync(writer)
        local.forget(m.identifier)
        fresh = local.remember("Pushed beside a forget.")
        pushed = {(x.identifier, x.outcome, x.reason) for x in local.sync(no_forget).pushed}
        assert pushed == {
            (fresh.identifier, "accepted", None),
            (m.identifier, "rejected", "forbidden"),
        }
        assert server.store.get(fresh.identifier) is not None
        assert server.store.get(m.identifier) is not None


def test_unreachable_introspection_is_503_not_401():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # closed again before use: nothing listens there
    verifier = oauth.introspection(f"http://127.0.0.1:{port}/introspect", "store", "secret")
    with omp.serve(omp.MemoryStore(), auth=verifier) as server:
        with pytest.raises(omp.RemoteError) as info:
            omp.connect(server.url, token="anything").pull()
        assert (info.value.status, info.value.code) == (503, "unavailable")
