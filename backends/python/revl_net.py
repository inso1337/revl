"""Session-neutral HTTPS request engine for the `@py` bodies of stdlib/net.rvl
(plan slice R1, the outbound client primitive).

This is the py-tier support module the `@py` extern bodies in `stdlib/net.rvl`
and in a per-host wrapper import. The emitted module runs with `backends/python`
on `sys.path` (`src/revl/test.py`, `backends/python/loader.py`), so a body can
`import revl_net` and reach `perform`. Other tiers get no body at all: the
extern refuses at emit time, naming the backend (`stdlib/auth.rvl`'s pattern).

# Why one implementation behind a thin wire record

`perform(call)` is the ONLY function that touches the network. A generic call
and a per-host wrapper both hand it the same `NetCall` record (a plain dict on
the emitted py tier), so the HTTP semantics - HTTPS-only, no redirects, timeout,
bounded body, redaction - are enforced in exactly one place instead of being
re-derived per wrapper. The crossing carries one extra fact: `expected_host`.
When it is passed, the runtime refuses a URL whose host is not that value, which
is what makes the declared `net(host=...)` capability an ENFORCED destination
rather than prose.

# Errors are data, never exceptions

`perform` always returns the `NetReply` dict shape and never raises. Every
refusal is a `{"ok": False, "code": ..., "message": ...}` reply; the message
names the failure class and at most the host. It never contains a header value,
a request body, a URL path or a URL query string, so an `Authorization` token
cannot leak into a log line or an exception traceback through this module.
Unexpected host faults are folded into `internal_error` with the exception class
name only.

# Deliberate limits (documented in the module header as well)

  * HTTPS only, with one narrow allowance: a call whose record sets
    `loopback_http` may use plain `http://` when the URL's host is a LITERAL
    loopback address (127.0.0.0/8 or ::1, judged by `ipaddress`, never by a
    DNS lookup). `http://localhost`, `http://example.com` and any other
    name or non-loopback address are refused before a socket is opened,
    exactly as before. The streamed `NetStreamCall` carries no such flag,
    so the streamed variant stays HTTPS-only.
  * URLs carrying userinfo (`https://user:pass@host/`) are refused: the module
    will not put a secret in a URL even when the caller does.
  * No redirect following. `http.client` never follows, so a 3xx is returned as
    an ordinary response with its status and `Location` header.
  * No retries, no proxy support, no cookies, no client certificates, no
    decompression. `Accept-Encoding: identity` is sent by default and a
    caller-supplied `Accept-Encoding` is refused so the returned bytes are not
    silently compressed. The NON-streamed `perform` reads the whole body up to
    `max_bytes`; the streamed `perform_streamed` (issue #3920) instead returns
    the body as the chunks that arrived, under an idle bound, a whole bound and
    a whole-body byte bound, and distinguishes a mid-body close from a pre-byte
    close (see below).
  * One timeout per socket operation, not a whole-request deadline. In the
    streamed call the per-read timeout IS the idle bound (`idle_ms`), and
    `whole_ms` is the whole-request deadline on top of it.
  * `max_bytes` bounds the RESPONSE BODY only; response headers are bounded by
    `http.client`'s own cap (100 headers) and are not counted against it.
  * Bodies are text: request bodies are sent as UTF-8, responses must decode as
    strict UTF-8 (a non-UTF-8 body is `response_not_utf8`, never a lossy
    replacement). The streamed reader decodes incrementally, so a multi-byte
    character split across two chunks is not a fault.
  * Only `GET` and `POST`. The wire record carries a method string, and the
    public builders are the typed way to fill it.

# The streamed variant (issue #3920)

`perform_streamed(call, expected_host)` answers a server-sent-events style
reply without host code in the caller: it returns the body AS THE CHUNKS THAT
ARRIVED (`chunks`, plus `bytes`), under three bounds the non-streamed call does
not have:

  * `idle_ms` bounds the SILENCE between two reads: each socket read carries
    that timeout, so a server that stops sending is refused with
    `stream_idle_timeout` instead of hanging until the whole bound;
  * `whole_ms` bounds the WHOLE exchange (a deadline, not a per-read timeout);
    a read never waits past it, and crossing it is `stream_deadline`;
  * `max_bytes` bounds the whole body, exactly as in `perform`
    (`response_too_large`).

A connection that ends before the body is complete is reported with an error
that says whether ANY byte arrived first: `body_truncated` when at least one
body byte did (the caller may have done billed work; not safely retryable) and
`connection_closed` when none did (safe to retry). The partial chunks are
still returned on the error reply, so a caller can process what arrived. The
non-streamed `perform` cannot make that distinction: any mid-body close is
just `protocol_error` there.
"""

from __future__ import annotations

import codecs
import http.client
import ipaddress
import re
import socket
import ssl
import time
from urllib.parse import urlencode, urlsplit

#: The methods the module sends. A wire record naming anything else is refused
#: with `invalid_request`; the public builders are the typed way to fill it.
METHODS = ("GET", "POST")

#: The two content types a `NetCall` may carry. `""` means "no body" (GET) or a
#: raw caller-supplied body with no inferred content type (POST).
CONTENT_JSON = "application/json"
CONTENT_FORM = "application/x-www-form-urlencoded"
CONTENT_TYPES = ("", CONTENT_JSON, CONTENT_FORM)

#: Ceilings chosen to bound a single request in a server process. They are
#: limits of this module, not of HTTP: a caller that needs more must make more
#: than one request.
MAX_TIMEOUT_MS = 600_000
MAX_RESPONSE_BYTES = 64 * 1024 * 1024

#: The streamed call's whole-exchange bound (issue #3920): a deadline, larger
#: than a single operation's timeout because a server-sent-events reply can
#: legitimately take minutes. 1 to 3600000 ms (one hour).
MAX_WHOLE_MS = 3_600_000

#: How many bytes one streamed read asks for. Small enough that a read returns
#: as soon as the server's flush arrives (the chunk boundary is observable),
#: large enough that a fast stream is not read one byte at a time.
STREAM_READ_SIZE = 65536

#: One Content-Length value: ASCII digits, at most 19 (past any real body), so
#: a hostile value is refused before it is converted.
_LENGTH = re.compile(r"[0-9]{1,19}")

#: Headers the module computes itself. Setting one from the caller would let a
#: request smuggle a mismatched transport claim past the caller's own intent,
#: so a caller-supplied one is refused rather than silently overwritten.
RESERVED_HEADERS = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "content-type",
    "accept-encoding",
})

#: RFC 9110 field-name token. A name outside this set is refused rather than
#: handed to `http.client`, which would accept some shapes a proxy must not.
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _err(code, message):
    """A `NetReply` refusal: the same shape as a success reply, so a caller can
    decode one type instead of handling an exception path."""
    return {
        "ok": False,
        "status": 0,
        "headers": [],
        "body": "",
        "code": code,
        "message": message,
    }


def _ok(status, headers, body):
    return {
        "ok": True,
        "status": status,
        "headers": headers,
        "body": body,
        "code": "",
        "message": "",
    }


def _stream_ok(status, headers, chunks, total):
    """A streamed success: the body AS THE CHUNKS THAT ARRIVED, plus the byte
    count. `chunks` joined is the whole body."""
    return {
        "ok": True,
        "status": status,
        "headers": headers,
        "chunks": chunks,
        "bytes": total,
        "code": "",
        "message": "",
    }


def _stream_err(code, message, status=0, headers=None, chunks=None, total=0):
    """A streamed refusal. `chunks`/`bytes` carry what arrived BEFORE the
    failure, so an error says whether any byte arrived before the connection
    ended (the `body_truncated` / `connection_closed` distinction): `bytes` is
    0 exactly when the connection ended before any body byte."""
    return {
        "ok": False,
        "status": status,
        "headers": headers if headers is not None else [],
        "chunks": chunks if chunks is not None else [],
        "bytes": total,
        "code": code,
        "message": message,
    }


def _is_literal_loopback(host):
    """Whether `host` is a literal loopback address (127.0.0.0/8 or ::1).

    `ipaddress.ip_address` accepts only literals and never resolves a name,
    so `localhost`, a resolvable name and any other non-literal are refused
    here without a lookup ever happening."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_of(url, allow_loopback_http=False):
    """`(scheme, host, port, path_query)` for a URL, or `(None, None, None, reason)`.

    Parsing lives here and nowhere else so every refusal precedes the socket.
    The reason strings are the only text derived from the URL that can reach a
    message, and none of them carries the URL itself.

    `https` is always accepted. `http` is accepted ONLY when
    `allow_loopback_http` is set AND the host is a literal loopback address
    (127.0.0.1, any 127.0.0.0/8 literal, ::1): a name that would need a DNS
    lookup, including `localhost`, is refused with `insecure_scheme`."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None, None, None, "url_not_parseable"
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None, None, None, "insecure_scheme"
    if parts.username is not None or parts.password is not None:
        return None, None, None, "credentials_in_url"
    try:
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None, None, None, "url_not_parseable"
    if not host:
        return None, None, None, "url_not_parseable"
    if scheme == "http":
        if not (allow_loopback_http and _is_literal_loopback(host)):
            return None, None, None, "insecure_scheme"
        default_port = 80
    else:
        default_port = 443
    path = parts.path or "/"
    if parts.query:
        path = path + "?" + parts.query
    return scheme, host, port or default_port, path


def _headers_of(rows):
    """`(list of (name, value) pairs, None)` or `(None, reason)`.

    The name is checked against the RFC 9110 token grammar; both name and value
    are checked for CR/LF/NUL so a value can never split the header block. The
    refusal messages name the FAILURE, never the offending value.
    """
    if not isinstance(rows, list):
        return None, "headers_not_a_list"
    pairs = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            return None, "header_not_a_record"
        name = row.get("name")
        value = row.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            return None, "header_not_text"
        if not _HEADER_NAME.match(name):
            return None, "header_name_invalid"
        if any(ch in name or ch in value for ch in ("\r", "\n", "\x00")):
            return None, "header_contains_control"
        if name.lower() in RESERVED_HEADERS:
            # The module computes these itself. Overwriting silently would let
            # a caller believe it set a transport claim the module then
            # contradicted; refusing says so.
            return None, "reserved_header:" + name.lower()
        if name.lower() in seen:
            return None, "duplicate_header:" + name.lower()
        seen.add(name.lower())
        pairs.append((name, value))
    return pairs, None


def _form_body(fields):
    """The urlencoded body for `fields`, or `(None, reason)`.

    `urllib.parse.urlencode` is the stdlib encoder: spaces become `+`, a name
    or value byte outside the safe set is percent-encoded, so the body is the
    exact `application/x-www-form-urlencoded` form a server-side parser
    expects. It never raises for str input.
    """
    if not isinstance(fields, list):
        return None, "form_not_a_list"
    pairs = []
    for field in fields:
        if not isinstance(field, dict):
            return None, "form_field_not_a_record"
        name = field.get("name")
        value = field.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            return None, "form_field_not_text"
        pairs.append((name, value))
    return urlencode(pairs), None


def perform(call, expected_host=None):
    """Execute one `NetCall` and return a `NetReply` dict. Never raises.

    `expected_host` is the capability destination the caller declared. The
    generic extern passes its `host` argument here; a trusted per-host wrapper
    passes its constant host. When it is set, a URL whose host is anything else
    is refused (`host_mismatch`) before a socket opens. It is matched
    case-insensitively on `urlsplit().hostname`, so `https://HOST/` and
    `https://host/` agree; a port, a path, a query string and a fragment do not
    participate in the check.
    """
    try:
        return _perform(call, expected_host)
    except Exception as error:  # noqa: BLE001 - the wire contract is data, not raises
        return _err(
            "internal_error",
            "net: the request could not be prepared (" + type(error).__name__ + ")",
        )


def _check_bounds(value, ceiling, code, label):
    """A bound field must be an int in `1..ceiling` (bool is not an int here)."""
    if not isinstance(value, int) or isinstance(value, bool) \
            or value < 1 or value > ceiling:
        return _err(
            code,
            "net: " + label + " must be a whole number from 1 to " + str(ceiling),
        )
    return None


def _preflight(call, expected_host):
    """Everything a call is checked for BEFORE a socket opens, shared by the
    plain and the streamed call so the two cannot drift: the record shape, the
    method, the body bound, the URL (scheme, userinfo, parse), the declared
    destination, the headers, the body/content-type/form agreement, the TLS
    context and the encoded request body.

    Returns `(error_reply, None)` on a refusal, else `(None, prepared)` with
    the pieces the exchange needs: method, host, port, target, header_pairs,
    body_bytes, context, max_bytes. The per-operation timeout is NOT checked
    here: the plain call reads `timeout_ms`, the streamed call reads `idle_ms`,
    and each validates its own field first (same position in the order)."""
    if not isinstance(call, dict):
        return _err("invalid_request", "net: the call is not a record"), None

    method = call.get("method")
    if method not in METHODS:
        return _err("invalid_request", "net: method must be GET or POST"), None

    max_bytes = call.get("max_bytes")
    bound_err = _check_bounds(max_bytes, MAX_RESPONSE_BYTES,
                              "invalid_size_bound", "max_bytes")
    if bound_err:
        return bound_err, None

    url = call.get("url")
    if not isinstance(url, str) or not url:
        return _err("url_not_parseable",
                    "net: the url must be a non-empty string"), None
    allow_loopback = bool(call.get("loopback_http"))
    scheme, host, port, target = _host_of(url, allow_loopback)
    if host is None:
        if target == "insecure_scheme":
            if allow_loopback and url.lower().startswith("http:"):
                return _err(
                    "insecure_scheme",
                    "net: plain http is only sent to a literal loopback address "
                    "(127.0.0.1 or ::1); this request was refused before a "
                    "connection was opened",
                ), None
            return _err(
                "insecure_scheme",
                "net: only https URLs are sent; this request was refused "
                "before a connection was opened",
            ), None
        if target == "credentials_in_url":
            return _err(
                "credentials_in_url",
                "net: the url carries credentials; a secret belongs in a "
                "header, never in a URL",
            ), None
        return _err("url_not_parseable",
                    "net: the url could not be parsed"), None

    if expected_host is not None:
        if not isinstance(expected_host, str) or not expected_host:
            return _err(
                "invalid_request",
                "net: the declared destination host must be a non-empty string",
            ), None
        if host.lower() != expected_host.lower():
            return _err(
                "host_mismatch",
                "net: the url host is not the destination the declared reach "
                "names (the request does not state its host twice); the "
                "request was refused",
            ), None

    pairs, problem = _headers_of(call.get("headers"))
    if problem:
        return _err("invalid_header",
                    "net: a request header was refused (" + problem + ")"), None

    body = call.get("body")
    if not isinstance(body, str):
        return _err("invalid_request",
                    "net: the request body must be a string"), None
    content_type = call.get("content_type")
    if content_type not in CONTENT_TYPES:
        return _err("invalid_request", "net: unsupported content type"), None
    form = call.get("form")
    if not isinstance(form, list):
        return _err("invalid_request", "net: form must be a list of fields"), None
    if form and content_type != CONTENT_FORM:
        return _err(
            "invalid_request",
            "net: form fields are only sent with the urlencoded content type",
        ), None

    if method == "GET":
        if body or form:
            return _err("invalid_request", "net: GET carries no body"), None
    else:
        if content_type == CONTENT_FORM:
            encoded, problem = _form_body(form)
            if problem:
                return _err(
                    "invalid_request",
                    "net: a form field was refused (" + problem + ")",
                ), None
            body = encoded
        elif form:
            return _err("invalid_request",
                        "net: form fields need the urlencoded content type"), None

    # A caller-supplied content type is refused above (reserved header), so the
    # wire's declared body kind is the only one sent. http.client takes a
    # mapping, and duplicate caller names are refused above, so a dict loses
    # nothing.
    header_pairs = dict(pairs)
    if content_type:
        header_pairs["Content-Type"] = content_type
    header_pairs["Accept-Encoding"] = "identity"

    ca_file = call.get("ca_file")
    # The TLS trust story applies to https only; a plain-http loopback call
    # has no certificate to verify, so ca_file is not consulted for it.
    context = None
    if scheme == "https":
        if ca_file is not None and not isinstance(ca_file, str):
            return _err("invalid_request",
                        "net: ca_file must be a path or absent"), None
        try:
            context = ssl.create_default_context(cafile=ca_file)
        except (OSError, ssl.SSLError):
            return _err(
                "ca_file_unreadable",
                "net: the cafile could not be read; the request was not sent",
            ), None
        context.minimum_version = ssl.TLSVersion.TLSv1_2

    body_bytes = body.encode("utf-8") if method == "POST" and body else None
    if method == "POST" and body == "" and content_type:
        body_bytes = b""

    prepared = {
        "scheme": scheme,
        "method": method,
        "host": host,
        "port": port,
        "target": target,
        "header_pairs": header_pairs,
        "body_bytes": body_bytes,
        "context": context,
        "max_bytes": max_bytes,
    }
    return None, prepared


def _length_is_malformed(response):
    """Whether the response declares its length as anything but one decimal
    number (issue #4197). `http.client` turns a value it cannot read into "no
    length" and takes the first of several headers, so a cut body would look
    complete. Repeated equal headers are one length. The header does not frame
    a chunked body or a status that has no body, so it is not judged there."""
    if response.chunked or response.status in (204, 304):
        return False
    lengths = set()
    for value in response.headers.get_all("Content-Length", []):
        value = value.strip(" \t")
        if not _LENGTH.fullmatch(value):
            return True
        lengths.add(int(value))
    return len(lengths) > 1


def _perform(call, expected_host):
    # Same check order as always: record shape, method, THEN the timeout, then
    # the shared preflight (body bound, URL, destination, headers, body, TLS).
    if not isinstance(call, dict):
        return _err("invalid_request", "net: the call is not a record")
    if call.get("method") not in METHODS:
        return _err("invalid_request", "net: method must be GET or POST")
    timeout_ms = call.get("timeout_ms")
    timeout_err = _check_bounds(timeout_ms, MAX_TIMEOUT_MS,
                                "invalid_timeout", "timeout_ms")
    if timeout_err:
        return timeout_err
    error, prep = _preflight(call, expected_host)
    if error:
        return error

    host = prep["host"]
    connection = None
    try:
        if prep["scheme"] == "http":
            connection = http.client.HTTPConnection(
                host, prep["port"], timeout=timeout_ms / 1000)
        else:
            connection = http.client.HTTPSConnection(
                host, prep["port"], timeout=timeout_ms / 1000,
                context=prep["context"])
        connection.request(prep["method"], prep["target"], body=prep["body_bytes"],
                           headers=prep["header_pairs"])
        response = connection.getresponse()
        if _length_is_malformed(response):
            return _err(
                "protocol_error",
                "net: the response from " + host + " was not valid HTTP",
            )
        data = response.read(prep["max_bytes"] + 1)
        if len(data) > prep["max_bytes"]:
            return _err(
                "response_too_large",
                "net: the response body from " + host + " exceeded max_bytes",
            )
        # A sized `read` returns what arrived when the connection ends early and
        # leaves the undelivered part of Content-Length in `length` (issue
        # #4197). It is None for a chunked body, whose early end raises
        # IncompleteRead below, and for one that ends when the connection does.
        if response.length:
            return _err(
                "protocol_error",
                "net: the connection to " + host + " ended before the response "
                "body was complete",
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return _err(
                "response_not_utf8",
                "net: the response body from " + host + " is not UTF-8 text",
            )
        headers = [
            {"name": name, "value": value} for name, value in response.getheaders()
        ]
        return _ok(response.status, headers, text)
    except (socket.timeout, TimeoutError):
        return _err(
            "timeout",
            "net: the request to " + host + " timed out after "
            + str(timeout_ms) + " ms",
        )
    except ssl.SSLCertVerificationError:
        return _err(
            "tls_verification",
            "net: the certificate presented by " + host + " did not verify",
        )
    except ssl.SSLError:
        return _err("tls_error", "net: TLS failed for " + host)
    except (ConnectionError, OSError):
        return _err("network_error", "net: could not reach " + host)
    except http.client.HTTPException:
        return _err(
            "protocol_error",
            "net: the response from " + host + " was not valid HTTP",
        )
    finally:
        if connection is not None:
            connection.close()


# ---------------------------------------------------------------------------
# the streamed call (issue #3920)
# ---------------------------------------------------------------------------

def perform_streamed(call, expected_host=None):
    """Execute one streamed `NetStreamCall` and return a `NetStreamReply` dict.
    Never raises.

    Same contract as `perform`, plus: the body is returned as the chunks that
    arrived (`chunks`, `bytes`), reads are bounded by `idle_ms` (the silence
    between two chunks) and the whole exchange by `whole_ms` (a deadline), and
    a connection that ends mid-body is `body_truncated` when at least one body
    byte arrived, `connection_closed` when none did. The error reply still
    carries the chunks received before the failure."""
    try:
        return _perform_streamed(call, expected_host)
    except Exception as error:  # noqa: BLE001 - the wire contract is data, not raises
        return _stream_err(
            "internal_error",
            "net: the streamed request could not be prepared ("
            + type(error).__name__ + ")",
        )


def _perform_streamed(call, expected_host):
    if not isinstance(call, dict):
        return _stream_err("invalid_request", "net: the call is not a record")
    if call.get("method") not in METHODS:
        return _stream_err("invalid_request", "net: method must be GET or POST")
    idle_ms = call.get("idle_ms")
    idle_err = _check_bounds(idle_ms, MAX_TIMEOUT_MS,
                             "invalid_idle_bound", "idle_ms")
    if idle_err:
        return _stream_err(idle_err["code"], idle_err["message"])
    whole_ms = call.get("whole_ms")
    whole_err = _check_bounds(whole_ms, MAX_WHOLE_MS,
                              "invalid_whole_bound", "whole_ms")
    if whole_err:
        return _stream_err(whole_err["code"], whole_err["message"])

    error, prep = _preflight(call, expected_host)
    if error:
        return _stream_err(error["code"], error["message"])

    host = prep["host"]
    deadline = time.monotonic() + whole_ms / 1000.0
    connection = None
    try:
        if prep["scheme"] == "http":
            connection = http.client.HTTPConnection(
                host, prep["port"], timeout=idle_ms / 1000)
        else:
            connection = http.client.HTTPSConnection(
                host, prep["port"], timeout=idle_ms / 1000,
                context=prep["context"])
        connection.request(prep["method"], prep["target"], body=prep["body_bytes"],
                           headers=prep["header_pairs"])
        response = connection.getresponse()
        headers = [
            {"name": name, "value": value} for name, value in response.getheaders()
        ]
        if _length_is_malformed(response):
            return _stream_err(
                "protocol_error",
                "net: the response from " + host + " was not valid HTTP",
                status=response.status, headers=headers,
            )
        chunks, total, failure = _read_streamed_body(
            response, connection, idle_ms, deadline, prep["max_bytes"], host)
        if failure is not None:
            return _stream_err(failure["code"], failure["message"],
                               status=response.status, headers=headers,
                               chunks=chunks, total=total)
        return _stream_ok(response.status, headers, chunks, total)
    except (socket.timeout, TimeoutError):
        # No byte (or no chunk) arrived within the bound that was in force.
        if time.monotonic() >= deadline:
            return _stream_err(
                "stream_deadline",
                "net: the streamed response from " + host + " passed the whole "
                "bound of " + str(whole_ms) + " ms",
            )
        return _stream_err(
            "stream_idle_timeout",
            "net: no response chunk arrived from " + host + " within the idle "
            "bound of " + str(idle_ms) + " ms",
        )
    except ssl.SSLCertVerificationError:
        return _stream_err(
            "tls_verification",
            "net: the certificate presented by " + host + " did not verify",
        )
    except ssl.SSLError:
        return _stream_err("tls_error", "net: TLS failed for " + host)
    except (ConnectionError, OSError):
        return _stream_err("network_error", "net: could not reach " + host)
    except http.client.HTTPException:
        return _stream_err(
            "protocol_error",
            "net: the response from " + host + " was not valid HTTP",
        )
    finally:
        if connection is not None:
            connection.close()


def _read_streamed_body(response, connection, idle_ms, deadline, max_bytes, host):
    """Read the response body AS IT ARRIVES.

    Returns `(chunks, total_bytes, failure)` where `failure` is None on a
    complete body or a `{"code", "message"}` dict. `read1` returns what a
    single server flush delivered, so the chunk boundaries the caller sees are
    the arrival boundaries. Each read's socket timeout is the SMALLER of the
    idle bound and the time left before the whole deadline, so neither bound
    can be exceeded by one blocking read. The body is decoded with an
    incremental UTF-8 decoder: a multi-byte character split across two chunks
    is reassembled, not a fault."""
    chunks = []
    total = 0
    decoder = codecs.getincrementaldecoder("utf-8")()

    def _truncated(extra=b""):
        # The connection ended before the body was complete. The error says
        # whether ANY byte arrived: that is the retry-safe distinction.
        nonlocal total
        if extra:
            total += len(extra)
            try:
                text = decoder.decode(extra, True)
            except UnicodeDecodeError:
                text = ""
            if text:
                chunks.append(text)
        if total > 0:
            return {"code": "body_truncated",
                    "message": "net: the connection to " + host + " ended after "
                               + str(total) + " body byte(s), before the body "
                               "was complete"}
        return {"code": "connection_closed",
                "message": "net: the connection to " + host + " ended before "
                           "any body byte arrived"}

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return chunks, total, {
                "code": "stream_deadline",
                "message": "net: the streamed response from " + host
                           + " passed the whole bound",
            }
        if connection.sock is not None:
            connection.sock.settimeout(min(idle_ms / 1000.0, remaining))
        try:
            raw = response.read1(STREAM_READ_SIZE)
        except (socket.timeout, TimeoutError):
            if deadline - time.monotonic() <= 0:
                return chunks, total, {
                    "code": "stream_deadline",
                    "message": "net: the streamed response from " + host
                               + " passed the whole bound",
                }
            return chunks, total, {
                "code": "stream_idle_timeout",
                "message": "net: no response chunk arrived from " + host
                           + " within the idle bound of " + str(idle_ms) + " ms",
            }
        except http.client.IncompleteRead as error:
            # A Content-Length or chunked body the connection did not deliver.
            return chunks, total, _truncated(error.partial or b"")
        except (ConnectionError, OSError):
            # A reset mid-body is a truncation when bytes already arrived.
            return chunks, total, _truncated()
        if not raw:
            break  # clean EOF: the body is complete
        total += len(raw)
        if total > max_bytes:
            return chunks, total, {
                "code": "response_too_large",
                "message": "net: the response body from " + host
                           + " exceeded max_bytes",
            }
        try:
            text = decoder.decode(raw)
        except UnicodeDecodeError:
            return chunks, total, {
                "code": "response_not_utf8",
                "message": "net: the response body from " + host
                           + " is not UTF-8 text",
            }
        if text:
            chunks.append(text)

    # A known Content-Length that the connection did not satisfy means the
    # server closed mid-body; `read1` alone returns a short read silently.
    # Checked before the tail: a cut inside a character is a truncation.
    if getattr(response, "length", None):
        return chunks, total, _truncated()
    try:
        tail = decoder.decode(b"", True)
    except UnicodeDecodeError:
        return chunks, total, {
            "code": "response_not_utf8",
            "message": "net: the response body from " + host + " is not UTF-8 text",
        }
    if tail:
        chunks.append(tail)
    return chunks, total, None
