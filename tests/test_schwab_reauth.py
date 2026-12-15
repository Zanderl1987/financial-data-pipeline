"""
Tests for the schwab_reauth callback listener.

The listener replaces a 30-second human copy/paste race with a local HTTPS
server that catches Schwab's redirect directly. These tests drive it with real
TLS requests against a real socket -- a mocked handler would not prove the
self-signed certificate, the TLS wrap, or the port binding work, which is
where this can actually break.
"""

import importlib.util
import os
import socket
import ssl
import threading
import urllib.error
import urllib.request

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "scripts", "schwab_reauth.py")

pytestmark = pytest.mark.skipif(
    not os.path.exists(SCRIPT), reason="schwab_reauth.py not present"
)


def _load_module():
    """Import the script by path -- scripts/ is not a package."""
    spec = importlib.util.spec_from_file_location("schwab_reauth", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def reauth():
    return _load_module()


@pytest.fixture(autouse=True)
def _sandboxed_cert_dir(reauth, tmp_path, monkeypatch):
    """
    Never let a test touch the real %LOCALAPPDATA%\\schwab_reauth\\.

    That directory holds the certificate the user has imported into
    CurrentUser\\Root. A test run that regenerated it would silently void that
    trust and put the TLS interstitial back in front of the next real re-auth,
    inside the ~30s code window -- a test breaking production, quietly.
    """
    monkeypatch.setattr(reauth, "CERT_DIR", str(tmp_path / "cert_dir"))


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _get(url: str, timeout: float = 10.0):
    """GET ignoring the self-signed cert, the way the browser will after the warning."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.urlopen(url, timeout=timeout, context=ctx)


def test_listener_captures_the_authorization_code(reauth):
    port = _free_port()
    callback = f"https://127.0.0.1:{port}"

    with reauth._CallbackCatcher(callback) as catcher:
        result = {}

        def hit():
            try:
                resp = _get(f"{callback}/?code=TESTCODE%40&session=abc")
                result["status"] = resp.status
                result["body"] = resp.read()
            except Exception as exc:  # surfaced by the assertions below
                result["error"] = exc

        t = threading.Thread(target=hit)
        t.start()
        captured = catcher.wait(15)
        t.join(15)

    assert "error" not in result, result.get("error")
    assert result["status"] == 200
    assert b"close this tab" in result["body"]
    assert captured is not None
    assert captured.startswith(callback)
    assert "code=TESTCODE" in captured
    assert "session=abc" in captured


def test_captured_url_parses_back_to_the_code(reauth):
    """
    schwabdev parses the string we hand it with urlparse + parse_qs, and
    parse_qs url-decodes -- so the %40 Schwab appends must survive as '@'.
    """
    import urllib.parse

    port = _free_port()
    callback = f"https://127.0.0.1:{port}"

    with reauth._CallbackCatcher(callback) as catcher:
        threading.Thread(target=lambda: _get(f"{callback}/?code=C0.abc%40&session=s")).start()
        captured = catcher.wait(15)

    code = urllib.parse.parse_qs(urllib.parse.urlparse(captured).query)["code"][0]
    assert code == "C0.abc@"


def test_favicon_request_does_not_end_the_wait(reauth):
    """A browser fetching /favicon.ico must not be mistaken for the redirect."""
    port = _free_port()
    callback = f"https://127.0.0.1:{port}"

    with reauth._CallbackCatcher(callback) as catcher:
        try:
            _get(f"{callback}/favicon.ico")
        except urllib.error.HTTPError:
            pass  # 204 is fine either way
        assert catcher.wait(1.5) is None
        assert catcher.captured is None


def test_server_releases_the_port_on_exit(reauth):
    """The listener must not linger and block the next run."""
    port = _free_port()
    callback = f"https://127.0.0.1:{port}"

    with reauth._CallbackCatcher(callback):
        assert not reauth._port_is_free("127.0.0.1", port)

    # Re-binding proves the socket was really closed.
    probe = socket.socket()
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind(("127.0.0.1", port))
    finally:
        probe.close()


def test_ephemeral_certificate_is_deleted(reauth):
    port = _free_port()
    with reauth._CallbackCatcher(f"https://127.0.0.1:{port}", ephemeral=True) as catcher:
        tmpdir = catcher._tmpdir
        assert os.path.exists(os.path.join(tmpdir, reauth.CERT_NAME))
        assert os.path.exists(os.path.join(tmpdir, reauth.KEY_NAME))
    assert not os.path.exists(tmpdir), "private key left on disk after the flow"


def test_persistent_certificate_is_reused(reauth, tmp_path, monkeypatch):
    """
    The trust import (`certutil -addstore`) is per-certificate. If a run
    silently minted a new one, the browser would warn again and the ~30s code
    window would be spent clicking through it -- which is the failure this
    whole listener exists to avoid.
    """
    monkeypatch.setattr(reauth, "CERT_DIR", str(tmp_path / "certs"))

    first, key1, generated1 = reauth._self_signed_cert(reauth.CERT_DIR, "127.0.0.1")
    assert generated1, "first call must create the cert"
    body = open(first, "rb").read()

    second, key2, generated2 = reauth._self_signed_cert(reauth.CERT_DIR, "127.0.0.1")
    assert (second, key2) == (first, key1)
    assert not generated2, "reported a new cert when it reused the old one"
    assert open(second, "rb").read() == body, "cert bytes changed -- trust would be void"


def test_expired_certificate_is_regenerated(reauth, tmp_path, monkeypatch):
    """
    The previous implementation returned any existing file unconditionally, so
    a cert that aged out came back expired and the browser warned again with
    no explanation. Expiry must force a regeneration AND be reported, since
    the user has to re-run the trust import.
    """
    monkeypatch.setattr(reauth, "CERT_DIR", str(tmp_path / "certs"))
    monkeypatch.setattr(reauth, "CERT_DAYS", 0)  # expires immediately

    stale, _, _ = reauth._self_signed_cert(reauth.CERT_DIR, "127.0.0.1")
    stale_body = open(stale, "rb").read()
    assert not reauth._cert_is_usable(stale, os.path.join(reauth.CERT_DIR, reauth.KEY_NAME))

    monkeypatch.setattr(reauth, "CERT_DAYS", 825)
    fresh, _, generated = reauth._self_signed_cert(reauth.CERT_DIR, "127.0.0.1")
    assert generated, "expired cert was reused"
    assert open(fresh, "rb").read() != stale_body


def test_corrupt_certificate_is_replaced_not_fatal(reauth, tmp_path, monkeypatch):
    """A truncated cert must regenerate, not raise at TLS bind time."""
    monkeypatch.setattr(reauth, "CERT_DIR", str(tmp_path / "certs"))
    cert, key, _ = reauth._self_signed_cert(reauth.CERT_DIR, "127.0.0.1")
    with open(cert, "wb") as fh:
        fh.write(b"not a certificate")

    assert not reauth._cert_is_usable(cert, key)
    _, _, generated = reauth._self_signed_cert(reauth.CERT_DIR, "127.0.0.1")
    assert generated


def test_persistent_cert_actually_serves_tls(reauth, tmp_path, monkeypatch):
    """The reused cert must still work as a server cert, not just exist."""
    monkeypatch.setattr(reauth, "CERT_DIR", str(tmp_path / "certs"))
    reauth._self_signed_cert(reauth.CERT_DIR, "127.0.0.1")  # pre-create, force reuse

    port = _free_port()
    callback = f"https://127.0.0.1:{port}"
    with reauth._CallbackCatcher(callback) as catcher:
        assert not catcher.cert_generated, "should have reused the pre-created cert"
        threading.Thread(target=lambda: _get(f"{callback}/?code=REUSED")).start()
        assert catcher.wait(15) is not None


def test_port_is_free_detects_a_listener(reauth):
    port = _free_port()
    assert reauth._port_is_free("127.0.0.1", port)
    with reauth._CallbackCatcher(f"https://127.0.0.1:{port}", ephemeral=True):
        assert not reauth._port_is_free("127.0.0.1", port)


class _Args:
    def __init__(self, paste=False, timeout=1.0, callback_url=None, ephemeral_cert=True):
        self.paste = paste
        self.timeout = timeout
        self.callback_url = callback_url
        self.ephemeral_cert = ephemeral_cert


def test_supplied_callback_url_skips_the_listener(reauth, monkeypatch):
    """
    --callback-url is the agent/non-tty path: it must hand the url straight to
    schwabdev without binding a port or prompting. Binding would fail here
    anyway -- the point is that it never tries.
    """
    seen = {}
    monkeypatch.setattr(
        reauth.schwabdev, "Client",
        lambda **kw: seen.setdefault("url", kw["call_on_auth"]("ignored-auth-url")),
    )
    port = _free_port()
    url = "https://127.0.0.1:8182/?code=SUPPLIED%40&session=x"

    reauth._authorize(f"https://127.0.0.1:{port}", {}, _Args(callback_url=f"  {url}  "))

    assert seen["url"] == url, "url must be passed through stripped and unmodified"
    assert reauth._port_is_free("127.0.0.1", port), "listener should never have bound"


def test_timeout_aborts_with_a_usable_message(reauth, monkeypatch):
    """
    No redirect arriving must abort with guidance, not hang. Drives the real
    _authorize wiring with schwabdev stubbed, so the catcher/abort handoff is
    covered without touching a browser or Schwab.
    """
    port = _free_port()
    monkeypatch.setattr(reauth.webbrowser, "open", lambda url: True)
    monkeypatch.setattr(
        reauth.schwabdev, "Client",
        lambda **kw: kw["call_on_auth"]("https://api.schwabapi.com/v1/oauth/authorize"),
    )

    with pytest.raises(reauth._AuthAborted) as exc:
        reauth._authorize(f"https://127.0.0.1:{port}", {}, _Args(timeout=1.0))

    assert "no redirect arrived" in str(exc.value)
    assert "--paste" in str(exc.value)  # the message names the fallback


def test_occupied_port_falls_back_to_paste(reauth, monkeypatch, capsys):
    """A port already in use must degrade to the manual flow, not crash."""
    port = _free_port()
    monkeypatch.setattr(reauth, "_build_client", lambda cb, coa: "client")

    with reauth._CallbackCatcher(f"https://127.0.0.1:{port}"):
        result = reauth._authorize(f"https://127.0.0.1:{port}", {}, _Args())

    assert result == "client"
    assert "falling back to manual paste" in capsys.readouterr().out


@pytest.fixture
def _qa_env(monkeypatch):
    """
    _build_client reads the credentials and token path from the environment.
    None of these tests touch a real token or a network socket; the tokens_db
    is pointed at a temp file so even a stray write could not hit the store.
    """
    monkeypatch.setenv("SCHWAB_API_KEY", "k" * 16)
    monkeypatch.setenv("SCHWAB_APP_SECRET", "s" * 32)
    monkeypatch.setenv("SCHWAB_TOKEN_PATH", os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "test_tokens_db_never.db"))


class _ValidTokenClient:
    """
    schwabdev with a refresh token that still has more than ~1h left: the
    constructor asks for no login at all (tokens.py update_tokens only calls
    _update_refresh_token under the 60.5-min threshold). Only a forced refresh
    runs the auth callback.
    """
    def __init__(self, **kw):
        self.call_on_auth = kw["call_on_auth"]
        self.forced = []

    def update_tokens(self, force_access_token=False, force_refresh_token=False):
        self.forced.append(force_refresh_token)
        if force_refresh_token:
            self.call_on_auth("https://api.schwabapi.com/v1/oauth/authorize")
        return force_refresh_token


def test_still_valid_token_forces_a_fresh_login(reauth, monkeypatch, _qa_env):
    """
    The reminder fires up to 48h before expiry. Back then schwabdev saw a
    still-valid token, never opened a browser, and the script failed with
    "refresh token did not change" (2026-12-15). A run of this script must
    always end in a new login.
    """
    asked = []
    monkeypatch.setattr(reauth.schwabdev, "Client", _ValidTokenClient)

    client = reauth._build_client("https://127.0.0.1:8182",
                                  lambda url: asked.append(url) or "redirect")

    assert client.forced == [True]
    assert asked == ["https://api.schwabapi.com/v1/oauth/authorize"]


def test_login_during_construction_is_not_repeated(reauth, monkeypatch, _qa_env):
    """An expired token already logs in inside the constructor; don't ask twice."""
    asked = []

    class _ExpiredTokenClient(_ValidTokenClient):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.call_on_auth("https://api.schwabapi.com/v1/oauth/authorize")

    monkeypatch.setattr(reauth.schwabdev, "Client", _ExpiredTokenClient)
    client = reauth._build_client("https://127.0.0.1:8182",
                                  lambda url: asked.append(url) or "redirect")

    assert client.forced == []
    assert len(asked) == 1


def test_paste_flow_also_forces_a_login(reauth, monkeypatch, _qa_env):
    """--paste must not hand schwabdev call_on_auth=None, or a valid token skips it too."""
    monkeypatch.setattr(reauth.schwabdev, "Client", _ValidTokenClient)
    monkeypatch.setattr(reauth.webbrowser, "open", lambda url: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "https://127.0.0.1:8182/?code=X")

    client = reauth._authorize_by_paste("https://127.0.0.1:8182")

    assert client.forced == [True]


def test_rejected_exchange_is_translated_not_a_bool_error(reauth, monkeypatch,
                                                          _qa_env):
    """
    schwabdev feeds the non-2xx return of _get_new_tokens() (a bool) into
    _set_tokens(), which raises "'bool' object has no attribute 'get'" at
    tokens.py:202 instead of the real invalid_grant. The reauth script must
    translate that into actionable guidance, not let the masked traceback
    stand.
    """
    monkeypatch.setattr(
        reauth.schwabdev, "Client",
        lambda **kw: (_ for _ in ()).throw(AttributeError(
            "'bool' object has no attribute 'get'")))

    with pytest.raises(reauth._AuthAborted) as exc:
        reauth._build_client("https://127.0.0.1:8182", lambda url: "url")
    assert exc.value.code == 2
    assert "Ready For Use" in str(exc.value)
    assert "schwabdev" in str(exc.value)


def test_unrelated_attribute_error_is_not_masked(reauth, monkeypatch, _qa_env):
    """A real bug in our own wiring must still traceback, not be relabeled."""
    monkeypatch.setattr(
        reauth.schwabdev, "Client",
        lambda **kw: (_ for _ in ()).throw(AttributeError(
            "'Tokens' object has no attribute 'typo'")))
    with pytest.raises(AttributeError, match="typo"):
        reauth._build_client("https://127.0.0.1:8182", lambda url: "url")


def test_locked_tokens_db_is_translated(reauth, monkeypatch, _qa_env):
    """
    A leftover reauth process holds tokens.db in an exclusive transaction;
    a fresh run then hits 'database is locked'. Give the kill-the-elsewhere
    instruction instead of the raw sqlite error.
    """
    monkeypatch.setattr(
        reauth.schwabdev, "Client",
        lambda **kw: (_ for _ in ()).throw(
            __import__("sqlite3").OperationalError("database is locked")))

    with pytest.raises(reauth._AuthAborted) as exc:
        reauth._build_client("https://127.0.0.1:8182", lambda url: "url")
    assert exc.value.code == 2
    assert "locked" in str(exc.value)
    assert "kill it" in str(exc.value).lower()


# -- the cloud copy of the token (universe-prices.yml reads it from a repo secret) -------------

def test_push_cloud_token_sends_the_store_over_stdin_not_argv(reauth, tmp_path):
    import base64
    from types import SimpleNamespace

    store = tmp_path / "tokens.db"
    store.write_bytes(b"\x00secret-bytes")
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return SimpleNamespace(returncode=0)

    ok, detail = reauth.push_cloud_token(str(store), run=fake_run)
    assert ok and "SCHWAB_TOKENS_DB" in detail
    cmd, kw = calls[0]
    assert cmd[:4] == ["gh", "secret", "set", "SCHWAB_TOKENS_DB"]
    assert base64.b64decode(kw["input"]) == b"\x00secret-bytes"
    assert not any("secret-bytes" in part or kw["input"] in part for part in cmd)


def test_push_cloud_token_reports_failure_without_raising(reauth, tmp_path):
    from types import SimpleNamespace

    store = tmp_path / "tokens.db"
    store.write_bytes(b"x")
    ok, detail = reauth.push_cloud_token(str(store), run=lambda cmd, **kw: SimpleNamespace(returncode=1))
    assert not ok and "FAILED" in detail
    ok, _ = reauth.push_cloud_token(str(tmp_path / "missing.db"))
    assert not ok
