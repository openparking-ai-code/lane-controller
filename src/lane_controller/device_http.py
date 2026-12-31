"""What the two device drivers share: one opener, one credential file, one URL rule.

The lane's camera and its gate box are LAN devices reached over plain HTTP
with a password, and three rules hold for both. They are written once, here,
because two copies of a rule are two rules, and the copy is the one that stops
refusing.

  * **A password comes out of a file, never a URL.** `refuse_credentials_in_url`
    refuses a URL with userinfo (`http://user:pass@host`) and a URL whose query
    names a credential (`?pwd=...`), at startup, before anything is built. A
    password in a URL is a password in the configuration file, in every backup
    of it, in a process listing and in every access log between here and the
    device.
  * **The file is the owner's alone.** `read_credentials_file` refuses a file
    readable by group or other (anything but 0600 or 0400), an empty file, and
    a first line that is not `user:password`. The value is never in an error,
    a log line or a `repr`.
  * **Nothing follows a redirect.** `build_opener` installs a redirect handler
    that refuses, so a 3xx arrives as an answer this lane does not act on. The
    retry that carries the credential is exactly the request a `Location`
    would take somewhere else.

Standard library only, like every other module here.
"""

from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

#: The permission bits a file holding a device's credential may not have:
#: group and other, so `0600` or `0400`. The same rule `cli._token` applies to
#: the lane's own tokens.
SECRET_FORBIDDEN_MODE = 0o077

#: Query names that carry a credential. Some cameras document their snapshot
#: route with the username and password as query arguments; such a route is
#: refused here rather than made to work by writing a password into a file.
CREDENTIAL_QUERY_NAMES = frozenset(
    {
        "user",
        "username",
        "usr",
        "login",
        "password",
        "passwd",
        "pass",
        "pwd",
        "token",
        "auth",
        "key",
        "api_key",
        "apikey",
        "secret",
    }
)


class DeviceConfigRefused(ValueError):
    """A device configuration this lane will not run on, named at startup."""


def refuse_credentials_in_url(url: str, where: str) -> None:
    """Refuse a URL that carries a credential, by SHAPE: anything urllib parses
    as userinfo is userinfo, and a query argument named like a credential is
    one. The URL itself is not repeated in the refusal, because it may hold the
    very password this exists to keep out of a log."""
    parts = urllib.parse.urlsplit(url)
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise DeviceConfigRefused(
            f"{where} has a user or password in the address. A password comes from "
            "credentials_file, never the address: an address is in the configuration file, "
            "every backup of it, and every access log between here and the device."
        )
    for name, _value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        if name.lower() in CREDENTIAL_QUERY_NAMES:
            raise DeviceConfigRefused(
                f"{where} names a credential in its query ({name}). A password comes from "
                "credentials_file and goes in a header, never the address."
            )


def device_http_url(url, where: str) -> str:
    """A device's base or snapshot address: `http://` or `https://`, a host,
    no credential in it. Plain http is the ordinary case on a lane's own
    network; the credential still goes in a header."""
    if not isinstance(url, str) or not url.strip():
        raise DeviceConfigRefused(f"{where} must be an http:// or https:// address")
    url = url.strip()
    refuse_credentials_in_url(url, where)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise DeviceConfigRefused(f"{where} must be an http:// or https:// address with a host")
    return url


def read_credentials_file(path_text, where: str) -> tuple[str, str]:
    """A device's `user:password`, out of the file that holds it.

    One line, split on the FIRST colon: a password may hold one, and HTTP
    authentication forbids a username that does. Refused, before it is read,
    when anyone but its owner can read it; refused when it is empty or its
    first line is not `user:password`. NO REFUSAL CARRIES THE VALUE.
    """
    if not isinstance(path_text, str) or not path_text.strip():
        raise DeviceConfigRefused(f"{where} must be the path to a file holding user:password")
    path = Path(path_text.strip())
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        raise DeviceConfigRefused(f"{where}: could not read {path}: {exc.strerror}") from None
    if mode & SECRET_FORBIDDEN_MODE:
        raise DeviceConfigRefused(
            f"{where}: {path} is readable by more than its owner ({mode & 0o777:04o}). It holds "
            "a device password: anyone who can read it can work that device. `chmod 600` it."
        )
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DeviceConfigRefused(f"{where}: could not read {path}: {exc.strerror}") from None
    # THE LINE AS WRITTEN, less its line ending: a password that begins or
    # ends with a space keeps it, rather than being quietly changed into one
    # the device will refuse.
    lines = raw.splitlines()
    line = lines[0] if lines else ""
    user, colon, password = line.partition(":")
    if not colon or not user or not password:
        raise DeviceConfigRefused(
            f"{where}: {path} does not hold `user:password` on its first line"
        )
    return user, password


class Answered(urllib.request.BaseHandler):
    """Records that the device ANSWERED, whatever it answered.

    Whether anything came back from that address is what tells a device that
    sent something unusable from one that sent nothing, and an exception's
    class cannot always say: urllib raises a bare `URLError` from inside its
    own auth handler after a 401 has arrived. Below `HTTPErrorProcessor`'s
    1000, so it sees a 401 too.
    """

    handler_order = 100

    def __init__(self) -> None:
        self.seen = False

    def http_response(self, request, response):
        self.seen = True
        return response

    https_response = http_response


class DigestOnce(urllib.request.HTTPDigestAuthHandler):
    """urllib's Digest handler, answering a device's challenge ONCE per request.

    Two things the standard handler does that a device driver cannot live with:

      * it answers a refused credential five more times, so every failed read
        is six failed logins at the device -- twenty reads a second of that is
        what a unit's own lockout is built to stop;
      * when it gives up it raises BEFORE resetting its count, so every later
        request through the same handler is refused at once without asking the
        device: one bad moment, and the driver never authenticates again until
        the process restarts.

    Here a 401 to a request that already carried a credential is the answer:
    it is raised as the 401 it is, so no other handler mistakes it for a
    challenge it should answer. The one exception is a challenge marked
    `stale=true` (RFC 7616: the nonce expired, the credential is fine), which
    is answered ONCE per request with the new nonce; a second stale answer to
    the same request is the refusal. The count is reset however the request
    ends.
    """

    def http_error_401(self, req, fp, code, msg, headers):
        try:
            if req.get_header(self.auth_header) is not None and not _stale_retry(req, headers):
                raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
            return super().http_error_401(req, fp, code, msg, headers)
        finally:
            self.reset_retry_count()


_UNANSWERABLE = re.compile(r"(algorithm|scheme):? '([A-Za-z0-9_-]{1,24})'")


def unanswerable_challenge(exc: BaseException) -> str:
    """What to say about a sign-in challenge urllib could not answer (it raises
    `ValueError`): the Digest type or the scheme the device asked for, when
    urllib named one. Only those names are repeated, never the message."""
    found = _UNANSWERABLE.search(str(exc))
    if found is None:
        return "sent a sign-in challenge this driver cannot answer"
    kind, name = found.groups()
    if kind == "algorithm":
        return f"asks for a Digest type this driver cannot answer ({name})"
    return f"asks for sign-in by {name!r}, which this driver does not answer"


#: Set on a request once its one stale retry has been sent.
_STALE_RETRIED = "_device_digest_stale_retried"


def _stale_retry(req, headers) -> bool:
    """Whether this 401 earns the request's one retry: the challenge says only
    that the nonce expired, and the request has not been retried for that yet.
    Marks the request when it does."""
    if not _stale(headers) or getattr(req, _STALE_RETRIED, False):
        return False
    setattr(req, _STALE_RETRIED, True)
    return True


def _stale(headers) -> bool:
    """Whether a Digest challenge's own `stale` parameter is true (RFC 7616: the
    nonce expired, the credential is fine). Parsed, not searched for: a realm
    or any other value that happens to contain "stale=true" is not a stale
    nonce, and `stale=FALSE` is a refusal."""
    challenge = headers.get("WWW-Authenticate", "") or ""
    scheme, _, params = challenge.strip().partition(" ")
    if scheme.lower() != "digest":
        return False
    try:
        fields = urllib.request.parse_keqv_list(
            filter(None, urllib.request.parse_http_list(params))
        )
    except ValueError:  # a parameter with no value: not a challenge this reads
        return False
    stale = {key.strip().lower(): value for key, value in fields.items()}.get("stale", "")
    return stale.strip().lower() == "true"


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuses to build the redirected request, so the 3xx is raised as an
    `HTTPError` with its status, exactly as a 4xx is."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_opener(*handlers) -> urllib.request.OpenerDirector:
    """An opener that follows nothing, plus the handlers a device needs. Every
    device opener in this package is built here."""
    return urllib.request.build_opener(_NoRedirects, *handlers)


def timed_out(exc: BaseException) -> bool:
    """Whether this is a deadline that passed, wrapped or not."""
    return isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)


__all__ = [
    "CREDENTIAL_QUERY_NAMES",
    "SECRET_FORBIDDEN_MODE",
    "Answered",
    "DeviceConfigRefused",
    "DigestOnce",
    "build_opener",
    "device_http_url",
    "read_credentials_file",
    "refuse_credentials_in_url",
    "timed_out",
]
