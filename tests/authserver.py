"""A stand-in OAuth 2.1 authorization server and a protected resource, for tests.

Both run on 127.0.0.1 with an OS-chosen port, in a background thread.

    with AuthServer(token_format="jwt", alg="ES256") as auth:
        auth.add_client("svc", "secret")
        with ProtectedResource(auth) as store:
            ...  # store.url is the resource, auth.issuer the authorization server

`AuthServer(*, token_format="opaque", alg="RS256", expires_in=3600, registration=True,
metadata="oauth")`:

- `token_format`: "opaque" (random strings) or "jwt" (signed with `alg`, "RS256" or "ES256").
- `expires_in`: lifetime of access tokens, in seconds.
- `registration`: whether to offer dynamic client registration (RFC 7591).
- `metadata`: "oauth" serves RFC 8414 metadata; "oidc" serves only
  `/.well-known/openid-configuration`, to test the fallback.

Attributes once started: `issuer` (also `url`), `metadata_doc` (the metadata dict),
`counts` (a Counter of requests per endpoint name: "metadata", "oidc", "register",
"authorize", "token", "introspect", "jwks"), `clients` (client_id -> dict),
`tokens` (access token -> claims dict), `refresh_tokens` (refresh token -> dict),
`codes`, `requests` (a list of (endpoint, params) for every request).

Methods: `add_client(client_id, client_secret=None, redirect_uris=None)`,
`issue(client_id="test", scope="omp:read omp:write", resource=None, expires_in=None,
**claims) -> str` to mint an access token directly, `expire(token)`,
`revoke_refresh(token=None)` (None revokes all), `rotate_key()` (new signing key, old one
dropped from the JWKS), `sign(claims, header=None) -> str` (a JWT with the current key),
`active(token) -> dict | None`, `start()`, `stop()`.

Loopback redirect URIs match regardless of port (RFC 8252 7.3).
"""

from __future__ import annotations

import base64
import collections
import hashlib
import http.server
import json
import secrets
import threading
import time
import urllib.parse

from omp import oauth


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _int_b64(value, length=None):
    length = length or (value.bit_length() + 7) // 8
    return _b64url(value.to_bytes(length, "big"))


class _Key:
    """A signing key, made with `cryptography`."""

    def __init__(self, alg):
        from cryptography.hazmat.primitives.asymmetric import ec, rsa

        self.alg = alg
        self.kid = "k-" + secrets.token_hex(4)
        if alg == "RS256":
            self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            numbers = self.private.public_key().public_numbers()
            self.jwk = {"kty": "RSA", "n": _int_b64(numbers.n), "e": _int_b64(numbers.e)}
        elif alg == "ES256":
            self.private = ec.generate_private_key(ec.SECP256R1())
            numbers = self.private.public_key().public_numbers()
            self.jwk = {
                "kty": "EC",
                "crv": "P-256",
                "x": _int_b64(numbers.x, 32),
                "y": _int_b64(numbers.y, 32),
            }
        else:
            raise ValueError(f"unsupported alg {alg!r}")
        self.jwk.update(kid=self.kid, alg=alg, use="sig")

    def sign(self, data):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, padding
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        if self.alg == "RS256":
            return self.private.sign(data, padding.PKCS1v15(), hashes.SHA256())
        r, s = decode_dss_signature(self.private.sign(data, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def make_jwt(claims, key, header=None):
    """Sign `claims` with `key` (a `_Key`); `header` entries override the defaults."""
    head = {"alg": key.alg, "kid": key.kid, "typ": "at+jwt", **(header or {})}
    head_b64 = _b64url(json.dumps(head).encode())
    body_b64 = _b64url(json.dumps(claims).encode())
    signature = key.sign(f"{head_b64}.{body_b64}".encode())
    return f"{head_b64}.{body_b64}.{_b64url(signature)}"


def _is_loopback_uri(uri):
    host = urllib.parse.urlsplit(uri).hostname
    return host in ("127.0.0.1", "localhost", "::1")


def _same_redirect(registered, given):
    if registered == given:
        return True
    a, b = urllib.parse.urlsplit(registered), urllib.parse.urlsplit(given)
    return (
        _is_loopback_uri(registered)
        and a.scheme == b.scheme
        and a.hostname == b.hostname
        and a.path == b.path
    )


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


class _Base:
    """Start and stop an HTTP server in a thread."""

    def _serve(self, handler):
        self._httpd = _Server(("127.0.0.1", 0), handler)
        self._httpd.owner = self
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, doc=None, headers=None):
        body = json.dumps(doc).encode() if doc is not None else b""
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if doc is not None:
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _form(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode()
        if self.headers.get("Content-Type", "").startswith("application/json"):
            return json.loads(raw or "{}")
        return dict(urllib.parse.parse_qsl(raw))

    def _basic(self):
        value = self.headers.get("Authorization", "")
        if not value.startswith("Basic "):
            return None, None
        pair = base64.b64decode(value[6:]).decode()
        client_id, _, secret = pair.partition(":")
        return urllib.parse.unquote(client_id), urllib.parse.unquote(secret)


class _AuthHandler(_Handler):
    def do_GET(self):
        server = self.server.owner
        parts = urllib.parse.urlsplit(self.path)
        params = dict(urllib.parse.parse_qsl(parts.query))
        if parts.path == "/.well-known/oauth-authorization-server" and server.metadata == "oauth":
            server._count("metadata", params)
            return self._send(200, server.metadata_doc)
        if parts.path == "/.well-known/openid-configuration" and server.metadata == "oidc":
            server._count("oidc", params)
            return self._send(200, server.metadata_doc)
        if parts.path == "/jwks":
            server._count("jwks", params)
            return self._send(200, {"keys": [k.jwk for k in server._keys]})
        if parts.path == "/authorize":
            server._count("authorize", params)
            status, headers, doc = server._authorize(params)
            return self._send(status, doc, headers)
        self._send(404, {"error": "not_found"})

    def do_POST(self):
        server = self.server.owner
        path = urllib.parse.urlsplit(self.path).path
        form = self._form()
        basic = self._basic()
        if path == "/register" and server.registration:
            server._count("register", form)
            return self._send(*server._register(form))
        if path == "/token":
            server._count("token", form)
            return self._send(*server._token(form, basic))
        if path == "/introspect":
            server._count("introspect", form)
            return self._send(*server._introspect(form, basic))
        self._send(404, {"error": "not_found"})


class AuthServer(_Base):
    """A stand-in OAuth 2.1 authorization server. See the module docstring."""

    def __init__(
        self,
        *,
        token_format="opaque",
        alg="RS256",
        expires_in=3600,
        registration=True,
        metadata="oauth",
    ):
        if token_format not in ("opaque", "jwt"):
            raise ValueError("token_format is 'opaque' or 'jwt'")
        self.token_format = token_format
        self.alg = alg
        self.expires_in = expires_in
        self.registration = registration
        self.metadata = metadata
        self.counts = collections.Counter()
        self.requests = []
        self.clients = {}
        self.tokens = {}
        self.refresh_tokens = {}
        self.codes = {}
        self._keys = [_Key(alg)] if token_format == "jwt" else []
        self._lock = threading.Lock()
        self.issuer = self.url = None

    def start(self):
        self.issuer = self.url = self._serve(_AuthHandler)
        self.metadata_doc = {
            "issuer": self.issuer,
            "authorization_endpoint": self.issuer + "/authorize",
            "token_endpoint": self.issuer + "/token",
            "introspection_endpoint": self.issuer + "/introspect",
            "jwks_uri": self.issuer + "/jwks",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token", "client_credentials"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "none"],
            "scopes_supported": list(oauth.SCOPES),
        }
        if self.registration:
            self.metadata_doc["registration_endpoint"] = self.issuer + "/register"
        return self

    # --- helpers for tests ---

    @property
    def key(self):
        """The current signing key (token_format="jwt")."""
        return self._keys[-1]

    def add_client(self, client_id, client_secret=None, redirect_uris=None):
        self.clients[client_id] = {
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uris": list(redirect_uris or ["http://127.0.0.1/callback"]),
        }
        return self.clients[client_id]

    def issue(
        self, client_id="test", scope="omp:read omp:write", resource=None, expires_in=None, **claims
    ):
        """Mint an access token as the token endpoint would; `claims` override (JWT only)."""
        now = int(time.time())
        exp = now + (self.expires_in if expires_in is None else expires_in)
        info = {
            "iss": self.issuer,
            "sub": client_id,
            "client_id": client_id,
            "scope": scope,
            "iat": now,
            "nbf": now,
            "exp": exp,
            "jti": secrets.token_hex(8),
        }
        if resource:
            info["aud"] = resource
        info.update(claims)
        if self.token_format == "jwt":
            token = make_jwt(info, self.key)
        else:
            token = "at-" + secrets.token_urlsafe(24)
        with self._lock:
            self.tokens[token] = info
        return token

    def sign(self, claims, header=None):
        return make_jwt(claims, self.key, header)

    def expire(self, token):
        with self._lock:
            self.tokens[token]["exp"] = int(time.time()) - 1

    def revoke_refresh(self, token=None):
        with self._lock:
            for value, info in self.refresh_tokens.items():
                if token is None or value == token:
                    info["revoked"] = True

    def rotate_key(self):
        self._keys = [_Key(self.alg)]
        return self.key

    def active(self, token):
        """The token's claims if it is known and unexpired, else None."""
        with self._lock:
            info = self.tokens.get(token)
        if info is None or info["exp"] <= time.time():
            return None
        return info

    # --- endpoints ---

    def _count(self, name, params):
        with self._lock:
            self.counts[name] += 1
            self.requests.append((name, dict(params)))

    def _register(self, doc):
        uris = doc.get("redirect_uris") or []
        if not uris:
            return 400, {"error": "invalid_redirect_uri"}
        client_id = "dyn-" + secrets.token_hex(6)
        self.add_client(client_id, None, uris)
        return 201, {
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            "redirect_uris": uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "client_name": doc.get("client_name"),
        }

    def _authorize(self, p):
        client = self.clients.get(p.get("client_id"))
        if client is None:
            return 400, None, {"error": "invalid_client"}
        redirect = p.get("redirect_uri", "")
        if not any(_same_redirect(r, redirect) for r in client["redirect_uris"]):
            return 400, None, {"error": "invalid_redirect_uri"}
        if p.get("response_type") != "code":
            return 400, None, {"error": "unsupported_response_type"}
        if p.get("code_challenge_method") != "S256" or not p.get("code_challenge"):
            return 400, None, {"error": "invalid_request", "detail": "PKCE S256 required"}
        code = "c-" + secrets.token_urlsafe(16)
        with self._lock:
            self.codes[code] = {
                "client_id": client["client_id"],
                "redirect_uri": redirect,
                "challenge": p["code_challenge"],
                "scope": p.get("scope", ""),
                "resource": p.get("resource"),
            }
        query = {"code": code, "iss": self.issuer}
        if "state" in p:
            query["state"] = p["state"]
        sep = "&" if "?" in redirect else "?"
        return 302, {"Location": redirect + sep + urllib.parse.urlencode(query)}, None

    def _client_auth(self, form, basic):
        """The authenticated client, or None. Public clients authenticate by client_id alone."""
        client_id, secret = basic
        if client_id is None:
            client_id, secret = form.get("client_id"), form.get("client_secret")
        client = self.clients.get(client_id)
        if client is None:
            return None
        if client["client_secret"] is not None and not secrets.compare_digest(
            client["client_secret"], secret or ""
        ):
            return None
        return client

    def _tokens_for(self, client_id, scope, resource, refresh):
        token = self.issue(client_id, scope, resource)
        doc = {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": self.expires_in,
            "scope": scope,
        }
        if refresh:
            value = "rt-" + secrets.token_urlsafe(24)
            with self._lock:
                self.refresh_tokens[value] = {
                    "client_id": client_id,
                    "scope": scope,
                    "resource": resource,
                    "revoked": False,
                }
            doc["refresh_token"] = value
        return doc

    def _token(self, form, basic):
        client = self._client_auth(form, basic)
        if client is None:
            return 401, {"error": "invalid_client"}
        grant = form.get("grant_type")
        if grant == "client_credentials":
            if client["client_secret"] is None:
                return 400, {"error": "unauthorized_client"}
            scope = form.get("scope", "")
            return 200, self._tokens_for(client["client_id"], scope, form.get("resource"), False)
        if grant == "authorization_code":
            with self._lock:
                code = self.codes.pop(form.get("code", ""), None)
            if code is None or code["client_id"] != client["client_id"]:
                return 400, {"error": "invalid_grant", "error_description": "unknown code"}
            if code["redirect_uri"] != form.get("redirect_uri"):
                return 400, {"error": "invalid_grant", "error_description": "redirect_uri"}
            verifier = form.get("code_verifier", "")
            if _b64url(hashlib.sha256(verifier.encode()).digest()) != code["challenge"]:
                return 400, {"error": "invalid_grant", "error_description": "PKCE verifier"}
            return 200, self._tokens_for(client["client_id"], code["scope"], code["resource"], True)
        if grant == "refresh_token":
            with self._lock:
                info = self.refresh_tokens.get(form.get("refresh_token", ""))
                ok = info and not info["revoked"] and info["client_id"] == client["client_id"]
                if ok:
                    info["revoked"] = True  # rotate: each refresh token works once
            if not ok:
                return 400, {"error": "invalid_grant", "error_description": "refresh token"}
            resource = form.get("resource") or info["resource"]
            return 200, self._tokens_for(client["client_id"], info["scope"], resource, True)
        return 400, {"error": "unsupported_grant_type"}

    def _introspect(self, form, basic):
        client = self._client_auth(form, basic)
        if client is None or client["client_secret"] is None:
            return 401, {"error": "invalid_client"}
        info = self.active(form.get("token", ""))
        if info is None:
            return 200, {"active": False}
        doc = {"active": True, "token_type": "Bearer", **info}
        return 200, doc


class _ResourceHandler(_Handler):
    def do_GET(self):
        owner = self.server.owner
        path = urllib.parse.urlsplit(self.path).path
        if path == owner.metadata_path:
            owner.counts["metadata"] += 1
            doc = oauth.resource_metadata(owner.url, [owner.auth.issuer])
            return self._send(200, doc)
        owner.counts["request"] += 1
        value = self.headers.get("Authorization", "")
        token = value[7:] if value.startswith("Bearer ") else None
        info = owner.auth.active(token) if token else None
        hint = owner.metadata_url if owner.advertise else None
        if info is None:
            error = "invalid_token" if token else None
            header = oauth.challenge(hint, error=error)
            return self._send(401, {"error": "unauthorized"}, {"WWW-Authenticate": header})
        self._send(200, {"ok": True, "scope": info["scope"].split()})


WELL_KNOWN = "/.well-known/oauth-protected-resource"


class ProtectedResource(_Base):
    """A stand-in store that checks bearer tokens against an `AuthServer`.

    `ProtectedResource(auth, *, advertise=True, metadata_path=WELL_KNOWN)`. Serves the
    RFC 9728 document at `metadata_path`; every other GET needs a token the
    `AuthServer` issued, and otherwise gets a 401 with a `WWW-Authenticate` challenge
    (with `resource_metadata` when `advertise` is true). Attributes: `url` (the
    resource), `metadata_url`, `counts` ("metadata", "request").
    """

    def __init__(self, auth, *, advertise=True, metadata_path=WELL_KNOWN):
        self.auth = auth
        self.advertise = advertise
        self.metadata_path = metadata_path
        self.counts = collections.Counter()
        self.url = self.metadata_url = None

    def start(self):
        self.url = self._serve(_ResourceHandler)
        self.metadata_url = self.url + self.metadata_path
        return self

    def get(self, token, path="/omp/info"):
        """GET `path` with `token`; returns (status, WWW-Authenticate header or None)."""
        import urllib.error
        import urllib.request

        request = urllib.request.Request(self.url + path)
        if token:
            request.add_header("Authorization", "Bearer " + token)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, None
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("WWW-Authenticate")
