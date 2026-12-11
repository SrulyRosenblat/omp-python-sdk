"""OAuth for OMP stores: getting tokens as a client and checking them as a server.

Client side, objects for `omp.connect(url, auth=...)`:

- `client_credentials(...)` for one service talking to another.
- `login(...)` for a person: browser sign-in with PKCE, refresh tokens, a token cache.

Both find the authorization server from the store itself: its protected resource
metadata (RFC 9728), then the authorization server metadata (RFC 8414, falling
back to OpenID Connect discovery).

Server side, verifiers for `omp.serve(store, auth=...)`: `static_tokens`,
`introspection` (RFC 7662) and `jwt`, plus `resource_metadata` and `challenge`
for the documents and headers a store serves.

Standard library only, except `jwt()`, which needs `cryptography`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import http.server
import ipaddress
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

SCOPES = ("omp:read", "omp:write", "omp:forget")

_EXPIRY_MARGIN = 30  # seconds before `expires_in` runs out that a client stops using a token
_JWT_LEEWAY = 30  # seconds of clock skew allowed when checking `exp` and `nbf`
_JWKS_MIN_INTERVAL = 5  # seconds between JWKS refetches triggered by an unknown `kid`
_TIMEOUT = 30  # seconds for each HTTP request


def _now():
    """The current time. Tests replace this to move the clock."""
    return time.time()


class OAuthError(Exception):
    """Any OAuth failure: discovery, a refused URL, a token request, a sign-in.

    `error` is the OAuth error code when the server sent one, `url` the URL involved.
    A `RemoteStore` lets it through unchanged when its auth object cannot get a token.
    """

    def __init__(self, message: str, *, error: str | None = None, url: str | None = None):
        super().__init__(message)
        self.error = error
        self.url = url


# --- HTTP ----------------------------------------------------------------------------------


def _is_loopback(host):
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_url(url, what="URL"):
    """Refuse anything but https, except plain http to a loopback host."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and _is_loopback(parts.hostname):
        return
    raise OAuthError(
        f"refusing to use {what} {url!r}: OAuth needs https (plain http only to a loopback host)",
        url=url,
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a redirect comes back as an HTTPError; never follow it blindly


def _send(request):
    """Open one request and return (status, body bytes). Tests replace this to watch traffic."""
    handlers = [_NoRedirect()]
    if _is_loopback(urllib.parse.urlsplit(request.full_url).hostname):
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=_TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _http(method, url, *, what, form=None, json_body=None, basic=None):
    """Make a request and return (status, parsed JSON or {})."""
    _check_url(url, what)
    headers = {"Accept": "application/json"}
    data = None
    if form is not None:
        data = urllib.parse.urlencode({k: v for k, v in form.items() if v is not None}).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    if basic is not None:
        # RFC 6749 2.3.1: form-encode the id and secret before joining them.
        pair = ":".join(urllib.parse.quote(x, safe="") for x in basic)
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        status, body = _send(request)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        reason = getattr(e, "reason", e)
        detail = str(reason) or type(reason).__name__
        if isinstance(reason, ConnectionRefusedError):
            detail += "; nothing is listening there, check the address and that it is running"
        elif isinstance(reason, TimeoutError):
            detail = f"no answer within {_TIMEOUT} seconds"
        raise OAuthError(f"{what} request to {url} failed: {detail}", url=url) from e
    try:
        doc = json.loads(body) if body else {}
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        if 200 <= status < 300:
            raise OAuthError(f"{what} at {url} did not return a JSON object", url=url)
        doc = {}
    return status, doc


def _get_json(url, what):
    status, doc = _http("GET", url, what=what)
    if status != 200:
        raise OAuthError(f"{what} at {url} answered HTTP {status}", url=url)
    return doc


def _token_request(url, form, basic=None):
    """POST to a token endpoint and return the token response."""
    status, doc = _http("POST", url, what="token endpoint", form=form, basic=basic)
    if status != 200 or not doc.get("access_token"):
        error = doc.get("error")
        detail = error or f"HTTP {status}"
        if doc.get("error_description"):
            detail += f": {doc['error_description']}"
        raise OAuthError(f"token request to {url} failed: {detail}", error=error, url=url)
    return doc


# --- Discovery -----------------------------------------------------------------------------


def _norm(url):
    return url.rstrip("/")


def _well_known(url, name):
    """RFC 8414 / RFC 9728: insert `/.well-known/<name>` between the host and the path."""
    parts = urllib.parse.urlsplit(url)
    path = parts.path.rstrip("/")
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, f"/.well-known/{name}{path}", "", "")
    )


def _parse_challenge(header):
    """The parameters of a `Bearer` challenge in a WWW-Authenticate header."""
    if not header:
        return {}
    match = re.search(r"\bBearer\b(.*)", header, re.IGNORECASE)
    if not match:
        return {}
    params = {}
    for key, quoted, bare in re.findall(
        r'([\w-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]*))', match[1]
    ):
        params.setdefault(key.lower(), quoted.replace('\\"', '"') if quoted else bare)
    return params


def _protected_resource_metadata(resource, www_authenticate=None):
    """The RFC 9728 document for `resource`, from the challenge's hint or the well-known URL."""
    hint = _parse_challenge(www_authenticate).get("resource_metadata")
    candidates = [hint] if hint else []
    candidates.append(_well_known(resource, "oauth-protected-resource"))
    root = _well_known(urllib.parse.urljoin(resource, "/"), "oauth-protected-resource")
    if root not in candidates:
        candidates.append(root)
    last = None
    for url in candidates:
        try:
            doc = _get_json(url, "protected resource metadata")
        except OAuthError as e:
            if e.url != url or url == hint:
                raise
            last = e
            continue
        if doc.get("resource") and _norm(doc["resource"]) != _norm(resource):
            raise OAuthError(
                f"protected resource metadata at {url} is for {doc['resource']!r}, "
                f"not {resource!r}",
                url=url,
            )
        if not doc.get("authorization_servers"):
            raise OAuthError(
                f"protected resource metadata at {url} names no authorization_servers", url=url
            )
        return doc
    raise OAuthError(
        f"no protected resource metadata found for {resource}: {last}. The store does not say "
        "which authorization server protects it: pass issuer= (or token_url= to "
        "client_credentials()), or token= to omp.connect() if it takes fixed tokens",
        url=resource,
    )


def _server_metadata(issuer):
    """Fetch authorization server metadata (RFC 8414), falling back to OpenID Connect discovery."""
    _check_url(issuer, "authorization server")
    candidates = [
        _well_known(issuer, "oauth-authorization-server"),
        _well_known(issuer, "openid-configuration"),
        _norm(issuer) + "/.well-known/openid-configuration",
    ]
    errors = []
    for url in dict.fromkeys(candidates):
        try:
            doc = _get_json(url, "authorization server metadata")
        except OAuthError as e:
            if e.url != url:
                raise
            errors.append(str(e))
            continue
        if _norm(doc.get("issuer", "")) != _norm(issuer):
            raise OAuthError(
                f"metadata at {url} names issuer {doc.get('issuer')!r}, expected {issuer!r}",
                url=url,
            )
        return doc
    raise OAuthError(
        f"no authorization server metadata found for {issuer}: " + "; ".join(errors), url=issuer
    )


def _discover(resource, www_authenticate=None):
    """Authorization server metadata for the server protecting `resource`."""
    _check_url(resource, "resource")
    prm = _protected_resource_metadata(resource, www_authenticate)
    return _server_metadata(prm["authorization_servers"][0])


def _endpoint(metadata, name):
    url = metadata.get(name)
    if not url:
        raise OAuthError(
            f"authorization server {metadata.get('issuer')} has no {name}",
            url=metadata.get("issuer"),
        )
    _check_url(url, name)
    return url


def _expiry(doc):
    expires_in = doc.get("expires_in")
    if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
        return _now() + expires_in
    return None


def _fresh(expires_at):
    return expires_at is None or _now() < expires_at - _EXPIRY_MARGIN


# --- Client credentials --------------------------------------------------------------------


class ClientCredentials:
    """Tokens for a service, from the OAuth client credentials grant. Use `client_credentials()`."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        token_url: str | None = None,
        issuer: str | None = None,
        scope: str | None = None,
    ):
        for name, value in (("client_id", client_id), ("client_secret", client_secret)):
            if not isinstance(value, str) or not value:
                raise TypeError(f"{name} must be a non-empty string")
        if token_url:
            _check_url(token_url, "token endpoint")
        if issuer:
            _check_url(issuer, "authorization server")
        self.client_id = client_id
        self.client_secret = client_secret
        self.token_url = token_url
        self.issuer = issuer
        self.scope = scope
        self._lock = threading.Lock()
        self._tokens = {}  # resource -> (access token, expires_at)
        self._metadata = {}  # resource -> authorization server metadata
        self._hints = {}  # resource -> last WWW-Authenticate header

    def __repr__(self):
        where = self.token_url or self.issuer or "discovered from the store"
        return f"ClientCredentials({self.client_id!r}, scope={self.scope!r}, server={where!r})"

    def token(self, resource: str) -> str:
        """An access token for the store at `resource`, fetched when none is cached or the
        cached one is about to expire. Raises `OAuthError`."""
        resource = _norm(resource)
        with self._lock:
            cached = self._tokens.get(resource)
            if cached and _fresh(cached[1]):
                return cached[0]
            url, basic = self._token_endpoint(resource)
            form = {"grant_type": "client_credentials", "scope": self.scope, "resource": resource}
            if not basic:
                form.update(client_id=self.client_id, client_secret=self.client_secret)
            doc = _token_request(
                url, form, basic=(self.client_id, self.client_secret) if basic else None
            )
            self._tokens[resource] = (doc["access_token"], _expiry(doc))
            return doc["access_token"]

    def rejected(self, resource: str, www_authenticate: str | None = None) -> None:
        """Told that `resource` answered 401: drop its token so the next `token()` fetches
        a new one, and take the discovery hint from the 401's `WWW-Authenticate`."""
        resource = _norm(resource)
        with self._lock:
            self._tokens.pop(resource, None)
            if www_authenticate and _parse_challenge(www_authenticate).get("resource_metadata"):
                self._hints[resource] = www_authenticate
                self._metadata.pop(resource, None)

    def _token_endpoint(self, resource):
        """(token URL, whether to use HTTP Basic client authentication)."""
        if self.token_url:
            return self.token_url, True
        if resource not in self._metadata:
            if self.issuer:
                self._metadata[resource] = _server_metadata(self.issuer)
            else:
                self._metadata[resource] = _discover(resource, self._hints.get(resource))
        metadata = self._metadata[resource]
        methods = metadata.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        basic = "client_secret_basic" in methods or "client_secret_post" not in methods
        return _endpoint(metadata, "token_endpoint"), basic


def client_credentials(
    client_id: str,
    client_secret: str,
    *,
    token_url: str | None = None,
    issuer: str | None = None,
    scope: str | None = "omp:read omp:write",
) -> ClientCredentials:
    """Auth for a service: tokens from the client credentials grant, cached until near expiry.

    Pass the result as `omp.connect(url, auth=...)`. Without `token_url` or `issuer`, the
    authorization server is discovered from the store. `scope` is space-separated.
    Nothing is requested until the first call to the store; a failure then is an
    `OAuthError`. Every URL must be https, or plain http to a loopback host.
    """
    return ClientCredentials(
        client_id, client_secret, token_url=token_url, issuer=issuer, scope=scope
    )


# --- Login (authorization code + PKCE) -----------------------------------------------------


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _pkce():
    """A PKCE (verifier, S256 challenge) pair."""
    verifier = secrets.token_urlsafe(48)
    return verifier, _b64url(hashlib.sha256(verifier.encode()).digest())


class _TokenCache:
    """Per-resource entries in a JSON file written with mode 0600, or in memory."""

    def __init__(self, path):
        self.path = os.path.expanduser(path) if path else None
        self._memory = {}

    def get(self, resource):
        if self.path is None:
            return dict(self._memory.get(resource, {}))
        return dict(self._read().get(resource, {}))

    def put(self, resource, entry):
        if self.path is None:
            self._memory[resource] = dict(entry)
            return
        data = self._read()
        data[resource] = entry
        folder = os.path.dirname(self.path) or "."
        os.makedirs(folder, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tokens-")  # mkstemp creates it 0600
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def _read(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


class _Callback(http.server.BaseHTTPRequestHandler):
    """Receives the one redirect back from the authorization server."""

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        if parts.path != "/callback" or self.server.result is not None:
            self.send_error(404)
            return
        params = dict(urllib.parse.parse_qsl(parts.query))
        self.server.result = params
        ok = "code" in params and "error" not in params
        text = "Signed in. You can close this window." if ok else "Sign-in failed."
        body = f"<!doctype html><title>omp</title><p>{text}</p>".encode()
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Login:
    """Tokens for a person, from a browser sign-in. Use `login()`."""

    def __init__(
        self,
        client_id: str | None,
        *,
        scope: str,
        issuer: str | None,
        open_browser,
        cache: str | None,
        timeout: float,
        client_name: str,
    ):
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not timeout > 0:
            raise ValueError(f"timeout must be a positive number of seconds, not {timeout!r}")
        if not callable(open_browser):
            raise TypeError("open_browser must be a callable taking the sign-in URL")
        if issuer:
            _check_url(issuer, "authorization server")
        self.client_id = client_id
        self.scope = scope
        self.issuer = issuer
        self.open_browser = open_browser
        self.timeout = timeout
        self.client_name = client_name
        self._cache = _TokenCache(cache)
        self._lock = threading.Lock()
        self._metadata = {}
        self._hints = {}

    def __repr__(self):
        where = self.issuer or "discovered from the store"
        return (
            f"Login({self.client_id!r}, scope={self.scope!r}, server={where!r}, "
            f"cache={self._cache.path!r})"
        )

    def token(self, resource: str) -> str:
        """An access token for the store at `resource`: the cached one, else a refreshed
        one, else a browser sign-in that blocks for up to `timeout` seconds. Raises
        `OAuthError`."""
        resource = _norm(resource)
        with self._lock:
            entry = self._cache.get(resource)
            if entry.get("access_token") and _fresh(entry.get("expires_at")):
                return entry["access_token"]
            if entry.get("refresh_token"):
                try:
                    return self._refresh(resource, entry)
                except OAuthError:
                    entry.pop("refresh_token", None)
            return self._sign_in(resource, entry)

    def rejected(self, resource: str, www_authenticate: str | None = None) -> None:
        """Told that `resource` answered 401: drop its access token (the refresh token is
        kept), and take the discovery hint from the 401's `WWW-Authenticate`."""
        resource = _norm(resource)
        with self._lock:
            entry = self._cache.get(resource)
            entry.pop("access_token", None)
            entry.pop("expires_at", None)
            self._cache.put(resource, entry)
            if www_authenticate and _parse_challenge(www_authenticate).get("resource_metadata"):
                self._hints[resource] = www_authenticate
                self._metadata.pop(resource, None)

    def _server(self, resource):
        if resource not in self._metadata:
            if self.issuer:
                self._metadata[resource] = _server_metadata(self.issuer)
            else:
                self._metadata[resource] = _discover(resource, self._hints.get(resource))
        return self._metadata[resource]

    def _client(self, resource, entry, metadata, redirect_uri):
        """The client to use: the given `client_id`, a cached registration, or a new one."""
        if self.client_id:
            return {"client_id": self.client_id}
        client = entry.get("client")
        if client and client.get("issuer") == metadata.get("issuer"):
            return client
        url = metadata.get("registration_endpoint")
        if not url:
            raise OAuthError(
                f"authorization server {metadata.get('issuer')} does not offer dynamic client "
                "registration; pass client_id= to omp.oauth.login()",
                url=metadata.get("issuer"),
            )
        _check_url(url, "registration endpoint")
        request = {
            "client_name": self.client_name,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": self.scope,
        }
        status, doc = _http("POST", url, what="client registration", json_body=request)
        if status not in (200, 201) or not doc.get("client_id"):
            detail = doc.get("error") or f"HTTP {status}"
            raise OAuthError(f"client registration at {url} failed: {detail}", url=url)
        client = {"client_id": doc["client_id"], "issuer": metadata.get("issuer")}
        if doc.get("client_secret"):
            client["client_secret"] = doc["client_secret"]
            client["auth_method"] = doc.get("token_endpoint_auth_method", "client_secret_basic")
        entry["client"] = client
        return client

    def _token_call(self, url, client, form):
        if client.get("client_secret") and client.get("auth_method") != "client_secret_post":
            return _token_request(url, form, basic=(client["client_id"], client["client_secret"]))
        form = {
            **form,
            "client_id": client["client_id"],
            "client_secret": client.get("client_secret"),
        }
        return _token_request(url, form)

    def _store(self, resource, entry, doc):
        entry["access_token"] = doc["access_token"]
        entry["expires_at"] = _expiry(doc)
        if doc.get("refresh_token"):
            entry["refresh_token"] = doc["refresh_token"]
        self._cache.put(resource, entry)
        return doc["access_token"]

    def _refresh(self, resource, entry):
        metadata = self._server(resource)
        client = {"client_id": self.client_id} if self.client_id else entry.get("client")
        if not client:
            raise OAuthError("no client to refresh with", url=resource)
        form = {
            "grant_type": "refresh_token",
            "refresh_token": entry["refresh_token"],
            "resource": resource,
        }
        doc = self._token_call(_endpoint(metadata, "token_endpoint"), client, form)
        return self._store(resource, entry, doc)

    def _sign_in(self, resource, entry):
        metadata = self._server(resource)
        authorize_url = _endpoint(metadata, "authorization_endpoint")
        token_url = _endpoint(metadata, "token_endpoint")
        methods = metadata.get("code_challenge_methods_supported")
        if methods is not None and "S256" not in methods:
            raise OAuthError(
                f"authorization server {metadata.get('issuer')} does not support PKCE S256",
                url=metadata.get("issuer"),
            )
        listener = http.server.HTTPServer(("127.0.0.1", 0), _Callback)
        listener.result = None
        listener.timeout = 0.2
        redirect_uri = f"http://127.0.0.1:{listener.server_address[1]}/callback"
        deadline = _now() + self.timeout
        done = threading.Event()

        def serve():
            while listener.result is None and not done.is_set():
                listener.handle_request()
            done.set()

        thread = None
        try:
            client = self._client(resource, entry, metadata, redirect_uri)
            verifier, challenge = _pkce()
            state = secrets.token_urlsafe(24)
            query = {
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": redirect_uri,
                "scope": self.scope,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": resource,
            }
            sep = "&" if urllib.parse.urlsplit(authorize_url).query else "?"
            url = authorize_url + sep + urllib.parse.urlencode(query)
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            if self.open_browser(url) is False:
                print(f"Open this URL in a browser to sign in:\n{url}", file=sys.stderr)
            while not done.wait(0.2):
                if _now() > deadline:
                    break
        finally:
            done.set()
            if thread is not None:
                thread.join()
            listener.server_close()
        params = listener.result
        if params is None:
            raise OAuthError(
                f"timed out after {self.timeout}s waiting for sign-in at {authorize_url}",
                url=authorize_url,
            )
        if not hmac.compare_digest(params.get("state", "").encode(), state.encode()):
            raise OAuthError(
                f"sign-in redirect from {authorize_url} has the wrong state; ignoring it",
                error="state_mismatch",
                url=authorize_url,
            )
        if params.get("error"):
            detail = params["error"]
            if params.get("error_description"):
                detail += f": {params['error_description']}"
            raise OAuthError(
                f"sign-in at {authorize_url} failed: {detail}",
                error=params["error"],
                url=authorize_url,
            )
        if params.get("iss") and _norm(params["iss"]) != _norm(metadata.get("issuer", "")):
            raise OAuthError(
                f"sign-in redirect names issuer {params['iss']!r}, "
                f"expected {metadata.get('issuer')!r}",
                url=authorize_url,
            )
        if not params.get("code"):
            raise OAuthError(
                f"sign-in redirect from {authorize_url} has no code", url=authorize_url
            )
        form = {
            "grant_type": "authorization_code",
            "code": params["code"],
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "resource": resource,
        }
        doc = self._token_call(token_url, client, form)
        entry.pop("refresh_token", None)
        return self._store(resource, entry, doc)


def login(
    client_id: str | None = None,
    *,
    scope: str = "omp:read omp:write",
    issuer: str | None = None,
    open_browser=webbrowser.open,
    cache: str | None = "~/.omp/tokens.json",
    timeout: float = 300,
    client_name: str = "omp-sdk",
) -> Login:
    """Auth for a person: sign in once in the browser (PKCE), then refresh quietly.

    Pass the result as `omp.connect(url, auth=...)`. Nothing happens until the first
    `token(resource)`, which the first call to the store makes. Without `client_id` the
    SDK registers itself (RFC 7591). Tokens are cached per store in `cache` (mode 0600);
    `cache=None` keeps them in memory only. `open_browser` is called with the sign-in
    URL (returning False prints the URL to stderr instead), and `timeout` is the seconds
    to wait for the person to finish. Without `issuer` the authorization server is
    discovered from the store. A failure is an `OAuthError`.
    """
    return Login(
        client_id,
        scope=scope,
        issuer=issuer,
        open_browser=open_browser,
        cache=cache,
        timeout=timeout,
        client_name=client_name,
    )


# --- Server side ---------------------------------------------------------------------------


def static_tokens(mapping: dict):
    """A verifier for a fixed dict of token -> list of scopes, compared in constant time.

    `{"secret": ["omp:read", "omp:write"]}`. The result is called with a token and
    returns its scopes, or None for a token it does not know.
    """
    if not isinstance(mapping, dict):
        raise TypeError("static tokens must be a dict of token -> list of scopes")
    for token, scopes in mapping.items():
        if not isinstance(token, str) or not token:
            raise TypeError("every static token must be a non-empty string")
        if isinstance(scopes, (str, bytes)) or not all(isinstance(s, str) for s in scopes):
            raise TypeError(
                "the scopes of a static token must be a list of strings such as "
                f'["omp:read", "omp:write"], not {scopes!r}'
            )
    entries = [(token.encode(), list(scopes)) for token, scopes in mapping.items()]

    def verify(token):
        presented = token.encode() if isinstance(token, str) else b""
        found = None
        for candidate, scopes in entries:
            if hmac.compare_digest(candidate, presented):
                found = scopes
        return None if found is None else list(found)

    return verify


def _scopes(claims):
    scope = claims.get("scope")
    if isinstance(scope, str):
        return scope.split()
    scp = claims.get("scp")
    if isinstance(scp, list):
        return [s for s in scp if isinstance(s, str)]
    if isinstance(scp, str):
        return scp.split()
    return []


class Introspection:
    """Checks tokens with the authorization server (RFC 7662). Use `introspection()`."""

    _MAX_CACHE = 10000

    def __init__(
        self,
        url: str,
        client_id: str,
        client_secret: str,
        *,
        authorization_servers,
        cache_seconds: float,
    ):
        _check_url(url, "introspection endpoint")
        self.url = url
        self.client_id = client_id
        self.client_secret = client_secret
        self.cache_seconds = cache_seconds
        if authorization_servers is not None:
            self.authorization_servers = list(authorization_servers)
        self._cache = {}  # sha256 of token -> (scopes or None, valid until)
        self._lock = threading.Lock()

    def __repr__(self):
        return f"Introspection({self.url!r}, client_id={self.client_id!r})"

    def __call__(self, token: str) -> list[str] | None:
        """The scopes of `token`, or None when the authorization server says it is not
        active. Raises `OAuthError` when the server cannot be asked."""
        key = hashlib.sha256(token.encode()).hexdigest()
        now = _now()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now < hit[1]:
                return None if hit[0] is None else list(hit[0])
        status, doc = _http(
            "POST",
            self.url,
            what="introspection endpoint",
            form={"token": token, "token_type_hint": "access_token"},
            basic=(self.client_id, self.client_secret),
        )
        if status != 200:
            raise OAuthError(f"introspection at {self.url} answered HTTP {status}", url=self.url)
        scopes = None
        until = now + self.cache_seconds
        exp = doc.get("exp")
        if doc.get("active") is True:
            if isinstance(exp, (int, float)) and not isinstance(exp, bool):
                until = min(until, exp)
                if exp > now:
                    scopes = _scopes(doc)
            else:
                scopes = _scopes(doc)
        with self._lock:
            if len(self._cache) >= self._MAX_CACHE:
                self._cache = {k: v for k, v in self._cache.items() if v[1] > now}
                if len(self._cache) >= self._MAX_CACHE:
                    self._cache.clear()
            if until > now:
                self._cache[key] = (scopes, until)
        return None if scopes is None else list(scopes)


def introspection(
    url: str,
    client_id: str,
    client_secret: str,
    *,
    authorization_servers: list[str] | None = None,
    cache_seconds: float = 60,
) -> Introspection:
    """A verifier that asks the authorization server about each token (RFC 7662).

    For `omp.serve(store, auth=...)`. `url` is the introspection endpoint and
    `client_id`, `client_secret` what this store authenticates to it with. Results are cached for `cache_seconds`, never past the token's `exp`. Pass
    `authorization_servers` so the store can advertise them (RFC 9728).
    """
    return Introspection(
        url,
        client_id,
        client_secret,
        authorization_servers=authorization_servers,
        cache_seconds=cache_seconds,
    )


def _b64decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _b64int(value):
    return int.from_bytes(_b64decode(value), "big")


class JWTVerifier:
    """Checks signed JWT access tokens against the issuer's keys. Use `jwt()`."""

    def __init__(self, issuer, *, audience, jwks_url, algorithms, crypto):
        _check_url(issuer, "issuer")
        if jwks_url:
            _check_url(jwks_url, "JWKS")
        for alg in algorithms:
            if alg not in crypto["algorithms"]:
                raise ValueError(f"unsupported JWT algorithm {alg!r}")
        self.issuer = issuer
        self.audience = audience
        self.jwks_url = jwks_url
        self.algorithms = tuple(algorithms)
        self.authorization_servers = [issuer]
        self._crypto = crypto
        self._keys = None  # kid -> JWK dict
        self._fetched_at = None
        self._lock = threading.Lock()

    def __repr__(self):
        return (
            f"JWTVerifier({self.issuer!r}, audience={self.audience!r}, "
            f"algorithms={self.algorithms!r})"
        )

    def __call__(self, token: str) -> list[str] | None:
        """The scopes of `token`, or None when it is not a valid token of this issuer.
        Raises `OAuthError` when the issuer's keys cannot be fetched."""
        try:
            return self._verify(token)
        except OAuthError:
            raise
        except Exception:  # anything malformed is simply not a valid token
            return None

    def _verify(self, token):
        if not isinstance(token, str) or token.count(".") != 2:
            return None
        head_b64, body_b64, sig_b64 = token.split(".")
        header = json.loads(_b64decode(head_b64))
        alg = header.get("alg")
        if not isinstance(alg, str) or alg.lower() == "none" or alg not in self.algorithms:
            return None
        jwk = self._key(header.get("kid"))
        if jwk is None:
            return None
        if (jwk.get("alg") and jwk["alg"] != alg) or jwk.get("use", "sig") != "sig":
            return None
        signing_input = f"{head_b64}.{body_b64}".encode()
        if not self._crypto["verify"](alg, jwk, signing_input, _b64decode(sig_b64)):
            return None
        claims = json.loads(_b64decode(body_b64))
        if not isinstance(claims, dict) or claims.get("iss") != self.issuer:
            return None
        now = _now()
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or isinstance(exp, bool) or now >= exp + _JWT_LEEWAY:
            return None
        nbf = claims.get("nbf")
        if nbf is not None and (not isinstance(nbf, (int, float)) or now < nbf - _JWT_LEEWAY):
            return None
        if self.audience is not None:
            aud = claims.get("aud")
            auds = aud if isinstance(aud, list) else [aud]
            if self.audience not in auds:
                return None
        return _scopes(claims)

    def _key(self, kid):
        with self._lock:
            if self._keys is None:
                self._fetch()
            elif self._find(kid) is None and _now() - self._fetched_at >= _JWKS_MIN_INTERVAL:
                self._fetch()
            return self._find(kid)

    def _find(self, kid):
        if kid is None:  # a token without `kid` is fine only when the issuer has one key
            return next(iter(self._keys.values())) if len(self._keys) == 1 else None
        return self._keys.get(kid)

    def _fetch(self):
        if not self.jwks_url:
            self.jwks_url = _endpoint(_server_metadata(self.issuer), "jwks_uri")
        doc = _get_json(self.jwks_url, "JWKS")
        keys = {}
        for jwk in doc.get("keys", []):
            if isinstance(jwk, dict):
                keys[jwk.get("kid")] = jwk
        self._keys = keys
        self._fetched_at = _now()


def _load_crypto():
    """The signature checks `jwt()` needs, built on `cryptography`."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except ImportError as e:
        raise ImportError(
            'omp.oauth.jwt() needs the cryptography package: pip install "omp-sdk[jwt]"'
        ) from e

    hashers = {"256": hashes.SHA256, "384": hashes.SHA384, "512": hashes.SHA512}
    curves = {"ES256": ("P-256", ec.SECP256R1, 32), "ES384": ("P-384", ec.SECP384R1, 48)}
    curves["ES512"] = ("P-521", ec.SECP521R1, 66)

    def verify(alg, jwk, data, signature):
        hasher = hashers[alg[2:]]()
        try:
            if alg[:2] in ("RS", "PS"):
                if jwk.get("kty") != "RSA":
                    return False
                key = rsa.RSAPublicNumbers(_b64int(jwk["e"]), _b64int(jwk["n"])).public_key()
                if key.key_size < 2048:
                    return False
                if alg[:2] == "RS":
                    pad = padding.PKCS1v15()
                else:
                    pad = padding.PSS(mgf=padding.MGF1(hasher), salt_length=hasher.digest_size)
                key.verify(signature, data, pad, hasher)
                return True
            crv, curve, size = curves[alg]
            if jwk.get("kty") != "EC" or jwk.get("crv") != crv or len(signature) != 2 * size:
                return False
            numbers = ec.EllipticCurvePublicNumbers(_b64int(jwk["x"]), _b64int(jwk["y"]), curve())
            r = int.from_bytes(signature[:size], "big")
            s = int.from_bytes(signature[size:], "big")
            numbers.public_key().verify(encode_dss_signature(r, s), data, ec.ECDSA(hasher))
            return True
        except (InvalidSignature, ValueError, KeyError):
            return False

    algorithms = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", *curves}
    return {"verify": verify, "algorithms": algorithms}


def jwt(
    issuer: str,
    *,
    audience: str | None = None,
    jwks_url: str | None = None,
    algorithms: tuple[str, ...] = ("RS256", "ES256"),
) -> JWTVerifier:
    """A verifier for JWT access tokens signed by `issuer`. Needs `cryptography`.

    For `omp.serve(store, auth=...)`. Raises ImportError without `cryptography`. Keys come from `jwks_url`, or from the issuer's metadata. Checks the signature,
    `iss`, `exp`, `nbf` and, when given, `aud`. Scopes come from `scope` or `scp`.
    """
    return JWTVerifier(
        issuer,
        audience=audience,
        jwks_url=jwks_url,
        algorithms=algorithms,
        crypto=_load_crypto(),
    )


def resource_metadata(resource: str, authorization_servers, scopes=SCOPES) -> dict:
    """The protected resource metadata document (RFC 9728) a store serves."""
    return {
        "resource": resource,
        "authorization_servers": list(authorization_servers),
        "scopes_supported": list(scopes),
        "bearer_methods_supported": ["header"],
    }


def challenge(
    resource_metadata_url: str | None = None, *, error: str | None = None, scope=None
) -> str:
    """The `WWW-Authenticate` value for a 401 or 403, e.g. `Bearer resource_metadata="..."`."""
    params = []
    if resource_metadata_url:
        params.append(f'resource_metadata="{resource_metadata_url}"')
    if error:
        params.append(f'error="{error}"')
    if scope:
        params.append(f'scope="{scope if isinstance(scope, str) else " ".join(scope)}"')
    return "Bearer " + ", ".join(params) if params else "Bearer"
