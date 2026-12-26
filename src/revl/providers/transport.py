"""The one HTTP client revl uses to reach a model endpoint (issue #1461).

Every request to a model provider in this tree goes through `request_json`:
the runtime adapters in this package, and the `bench/` tools that used to carry
three private copies of the same urllib code. One client means one redirect
policy, one error shape and one place where a credential is kept out of a
message.

Standard library only. revl has no required runtime dependency, and a model
call is a POST with a JSON body, which `urllib` does without help.

THE FIVE RULES THIS FILE ENFORCES
---------------------------------
1. **No redirect is followed.** urllib follows a 301/302/303 by default and
   re-issues the POST as a GET, body dropped, at whatever host `Location`
   names. The endpoint is part of what the operator bound a model role to, and
   the placement check in `revl.providers.placement` judged THAT host. A
   redirect would move the prompt somewhere the check never saw, so it is a
   refusal, the same policy `revl.crossing_redirect` gives the emitted
   crossings.
2. **No ambient proxy is used.** urllib's default `ProxyHandler` reads
   `http_proxy`, `https_proxy` and friends from the environment. For a loopback
   endpoint that would send the prompt and its Authorization header to the
   proxy host, while `endpoint_residence` and `_check_url` judged the bytes to
   stay on this machine (issue #3109). The opener carries an empty proxy map,
   so a model request goes to the endpoint named by `base_url` and nowhere
   else. To route through a proxy, bind the role to the proxy's URL and
   declare its residence.
3. **A credential never reaches a message.** The caller passes every secret it
   put in a header as `secrets`, and every string this module raises is passed
   through `redact` first, including the provider's own error body, which is
   where a key most often comes back: several providers echo the rejected key
   in a 401. The urllib exception is not chained (`from None`), so a traceback
   does not carry the request object either.
4. **Only a JSON object is a response.** Anything else is a named error rather
   than a value the caller has to guess about. That includes JSON the decoder
   itself refuses (an integer of thousands of digits, nesting deeper than the
   interpreter's stack): each is a `ProviderError`, never the raw exception.
5. **A reply is bounded in size and in time** (issue #3111). The endpoint is
   whatever the operator bound the role to, and it may be a shared server or a
   compromised proxy. At most `max_bytes` of the reply are read; a larger one,
   declared by `Content-Length` or found by counting, is refused without being
   held in memory. `timeout` is also the deadline for the whole call, not only
   for each socket operation, so a server that sends a byte at a time cannot
   hold the call open: when it passes, the connection is shut down and the
   call fails with a timeout. Each step of connecting (name lookup, the TCP
   connect, the TLS handshake) is also limited to `timeout` on its own, so a
   stall there is cut off at `timeout` per step, and a connection made after
   the deadline is shut at once.

CONNECTIONS AND DEADLINES ARE SHARED (issue #4395, PERF-46)
-----------------------------------------------------------
A call no longer builds its own opener, its own connection and its own timer
thread. One opener serves every call, and connections are pooled per origin
and reused while the server keeps them open (HTTP/1.1 keep-alive), so a role
that makes many calls pays the TCP and TLS handshake once instead of on every
call. A connection goes back to the pool only when its reply was read whole
and the server did not say it was closing; a connection whose deadline fired,
whose reply was refused or cut short, or that the peer has closed is closed
instead. One scheduler thread fires every call's deadline, and a call cancels
its deadline under the deadline's own lock before its connection can be
pooled, so a late fire can never shut a socket a later call has borrowed.
"""

from __future__ import annotations

import heapq
import http.client
import json
import select
import socket
import threading
import time
import urllib.error
import urllib.request

#: The text a redacted secret is replaced with.
REDACTED = "[redacted]"

#: How much of a provider's error body a message quotes. Enough to read the
#: provider's reason, not so much that a message becomes a dump of the reply.
ERROR_BODY_LIMIT = 400

#: The most bytes of one reply that are read, unless the caller names another
#: limit (a binding's `max_reply_bytes`). A completion is a few kilobytes; this
#: leaves room for a long one while keeping a hostile reply from holding more
#: than this in memory.
DEFAULT_MAX_REPLY_BYTES = 8 * 1024 * 1024

_READ_CHUNK = 64 * 1024

#: The most idle keep-alive connections one origin keeps pooled. A returned
#: connection beyond this is closed instead of pooled, so a burst of
#: concurrent calls cannot pin an unbounded number of sockets (issue #4395).
_MAX_IDLE_PER_ORIGIN = 4


class ProviderError(RuntimeError):
    """A model endpoint could not be reached, refused the request, or answered
    with something that is not a completion.

    `status` is the HTTP status when there was one. The message is already
    redacted when this is raised; nothing on the instance holds a credential.
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class _RedirectRefused(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code
        self.response = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        exc = _RedirectRefused(code)
        # the response carries the call's pooled connection; the caller
        # closes it, because a refused redirect is never retried here
        exc.response = fp
        raise exc


class _TooLarge(Exception):
    pass


def _shutdown(sock) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _Deadline:
    """An overall time limit on one request.

    urllib's `timeout` bounds each socket operation, so a server that answers
    a byte at a time never trips it. This arms a deadline for the whole call;
    when it fires it shuts down the request's sockets, which wakes any blocked
    read, and `expired` tells the caller why the read failed. The firing is
    done by the process-wide `_SCHEDULER`, not by a per-call thread (issue
    #4395).
    """

    def __init__(self, seconds: float) -> None:
        self.expired = False
        self._lock = threading.Lock()
        self._socks: list = []
        self._seconds = seconds
        self._done = False

    def start(self) -> None:
        _SCHEDULER.arm(self, self._seconds)

    def cancel(self) -> None:
        # Taken under the lock so that a `_fire` already in progress finishes
        # before this returns: once `cancel` has returned the deadline never
        # touches a socket again, which is what lets the call hand its
        # connection to the pool without a late fire cutting the next
        # borrower off.
        with self._lock:
            self._done = True

    def watch(self, sock) -> None:
        with self._lock:
            self._socks.append(sock)
            late = self.expired
        if late:
            _shutdown(sock)

    def _fire(self) -> None:
        with self._lock:
            if self._done:
                return
            self.expired = True
            for sock in self._socks:
                _shutdown(sock)


class _DeadlineScheduler:
    """The one thread that fires every request deadline in the process.

    A `threading.Timer` per call spawns a thread per request; arming every
    deadline on one shared scheduler keeps the thread count flat no matter
    how many calls are in flight (issue #4395). A cancelled deadline stays in
    the heap until its due time and is skipped then, so cancelling never
    costs a heap search.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._heap: list = []
        self._seq = 0
        self._thread: threading.Thread | None = None

    def arm(self, deadline: _Deadline, seconds: float) -> None:
        with self._cond:
            self._seq += 1
            heapq.heappush(self._heap,
                           (time.monotonic() + seconds, self._seq, deadline))
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="revl-deadlines", daemon=True)
                self._thread.start()
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._heap:
                    self._cond.wait()
                when, _, deadline = self._heap[0]
                delay = when - time.monotonic()
                if delay > 0:
                    self._cond.wait(delay)
                    continue
                heapq.heappop(self._heap)
            deadline._fire()


_SCHEDULER = _DeadlineScheduler()


class _PooledHTTPConnection(http.client.HTTPConnection):
    """An HTTP connection whose socket the borrowing call's deadline watches."""

    _revl_deadline: _Deadline | None = None

    def connect(self):
        super().connect()
        if self._revl_deadline is not None:
            self._revl_deadline.watch(self.sock)


class _PooledHTTPSConnection(http.client.HTTPSConnection):
    """An HTTPS connection whose socket the borrowing call's deadline watches."""

    _revl_deadline: _Deadline | None = None

    def connect(self):
        super().connect()
        if self._revl_deadline is not None:
            self._revl_deadline.watch(self.sock)


def _reusable(conn) -> bool:
    """Whether an idle pooled connection still looks alive at the peer.

    A socket the peer has closed, or sent anything on, reads as readable, so
    only a silent socket is handed out again; anything else is closed and
    replaced. This is a heuristic, not a guarantee: the peer can close
    between the check and the next request, and that request then fails like
    any other network failure rather than being retried, because a POST must
    not be replayed blindly.
    """
    sock = conn.sock
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return False
    return not readable


class _OriginPool:
    """The idle keep-alive connections to one origin (issue #4395)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: list = []

    def checkout(self):
        with self._lock:
            while self._idle:
                conn = self._idle.pop()
                if _reusable(conn):
                    return conn
                conn.close()
        return None

    def checkin(self, conn) -> None:
        with self._lock:
            if len(self._idle) < _MAX_IDLE_PER_ORIGIN:
                self._idle.append(conn)
                return
        conn.close()


_POOLS: dict = {}
_POOLS_LOCK = threading.Lock()


def _pool_for(key) -> _OriginPool:
    with _POOLS_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            pool = _POOLS[key] = _OriginPool()
        return pool


def _drain_pools() -> None:
    """Close every idle pooled connection and empty the pools.

    The pool keeps connections open on purpose between calls; a test (or a
    shutdown path) that wants the descriptors back calls this. Connections in
    flight are not touched: they belong to their borrowing call.
    """
    with _POOLS_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        with pool._lock:
            idle = list(pool._idle)
            pool._idle.clear()
        for conn in idle:
            conn.close()


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return _open_on_pool(req, https=False)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return _open_on_pool(req, https=True)


def _open_on_pool(req, *, https: bool):
    """The pooled counterpart of urllib's `do_open` (issue #4395).

    The request bytes, the header shaping and the `OSError` to `URLError`
    wrapping are `do_open`'s own, except that no `Connection: close` header
    is sent: the connection is checked out of the origin's pool and stays
    open for the next call instead of being closed after one request. The
    per-call deadline travels on the request object, so one opener serves
    every call; `request_json` returns the connection to the pool when the
    reply was read whole.
    """
    host = req.host
    if not host:
        raise urllib.error.URLError("no host given")
    deadline = req._revl_deadline
    pool = _pool_for((req.type, host))
    conn = pool.checkout()
    if conn is None:
        cls = _PooledHTTPSConnection if https else _PooledHTTPConnection
        conn = cls(host, timeout=req.timeout)
    conn._revl_deadline = deadline
    conn._revl_pool = pool
    if conn.sock is not None:
        # a reused connection connected long ago: the borrowing call's
        # deadline takes over the watch
        deadline.watch(conn.sock)
    headers = dict(req.unredirected_hdrs)
    headers.update({k: v for k, v in req.headers.items() if k not in headers})
    headers = {name.title(): val for name, val in headers.items()}
    try:
        try:
            conn.request(req.get_method(), req.selector, req.data, headers,
                         encode_chunked=req.has_header("Transfer-encoding"))
        except OSError as err:
            raise urllib.error.URLError(err)
        response = conn.getresponse()
    except BaseException:
        conn.close()
        raise
    response.url = req.get_full_url()
    response.msg = response.reason
    response._revl_conn = conn
    return response


_OPENER: urllib.request.OpenerDirector | None = None
_OPENER_LOCK = threading.Lock()


def _opener() -> urllib.request.OpenerDirector:
    """The one opener every call shares (issue #4395).

    An empty proxy map replaces urllib's default `ProxyHandler`, so the
    environment's http_proxy/https_proxy/all_proxy cannot route a request
    through a proxy (issue #3109): the endpoint the placement check judged is
    the only host contacted. The handlers carry no per-call state (the
    deadline travels on the request), so the opener is built once instead of
    on every call.
    """
    global _OPENER
    with _OPENER_LOCK:
        if _OPENER is None:
            _OPENER = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), _NoRedirect,
                _HTTPHandler(), _HTTPSHandler())
        return _OPENER


def _read_capped(response, limit: int) -> bytes:
    """The body of `response`, or `_TooLarge` as soon as it exceeds `limit`
    bytes. A declared `Content-Length` over the limit is refused unread."""
    declared = response.headers.get("Content-Length")
    # ASCII only: `str.isdigit` is also true of "\\u00b2", which `int` refuses,
    # and http.client decodes header bytes as latin-1
    length = (int(declared) if declared is not None and declared.isascii()
              and declared.strip().isdigit() else None)
    if length is not None and length > limit:
        raise _TooLarge
    chunks: list = []
    total = 0
    while True:
        chunk = response.read(min(_READ_CHUNK, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise _TooLarge
        chunks.append(chunk)
    if length is not None and total < length:
        # `read(amt)` ends quietly at EOF; a whole-body read would have raised
        raise http.client.IncompleteRead(b"".join(chunks), length - total)
    return b"".join(chunks)


def _close_carried(carrier) -> None:
    """Close the pooled connection a refused response arrived on.

    A redirect refusal or an HTTP error is raised after the response headers
    were read, so the connection is no longer the call's local variable: it
    rides on the exception. It is closed here rather than pooled, because the
    body was not read whole.
    """
    conn = getattr(carrier, "_revl_conn", None)
    if conn is not None:
        conn.close()


def redact(text: str, secrets=()) -> str:
    """`text` with every non-empty secret in `secrets` replaced by `[redacted]`.

    Secrets shorter than four characters are not treated as secrets: replacing
    every `a` in a message would make it unreadable and protect nothing a real
    credential needs.
    """
    out = str(text)
    for secret in secrets or ():
        if secret and len(secret) >= 4:
            out = out.replace(secret, REDACTED)
    return out


def request_json(url: str, *, body: dict | None = None,
                 headers: dict | None = None, timeout: float = 120.0,
                 secrets=(), label: str = "model endpoint",
                 max_bytes: int = DEFAULT_MAX_REPLY_BYTES) -> dict:
    """POST `body` as JSON to `url` (GET when `body` is None) and return the
    decoded JSON object.

    `timeout` is in seconds. It is the deadline for the whole call, and also
    the limit on each socket operation and on each step of connecting.
    `max_bytes` is the most of the reply that is read; a larger reply is a
    `ProviderError`.

    `secrets` are the credential values placed in `headers`; they are redacted
    from every error this raises. `label` names the caller in those errors
    (`anthropic adapter for role cloud`, `model pin`), so a reader knows which
    configuration produced the request.
    """
    data = None if body is None else json.dumps(body).encode("utf-8")
    send = dict(headers or {})
    if data is not None:
        send.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(
        url, data=data, method="GET" if data is None else "POST",
        headers=send)
    # the per-call deadline rides on the request, so the opener itself can be
    # shared by every call (issue #4395)
    deadline = _Deadline(timeout)
    request._revl_deadline = deadline

    def fail(message: str, status: int | None = None) -> ProviderError:
        return ProviderError(redact(f"{label}: {message}", secrets),
                             status=status)

    def timed_out() -> ProviderError:
        return fail(f"timed out after {timeout}s waiting for {url}")

    conn = None
    reusable = False
    deadline.start()
    try:
        with _opener().open(request, timeout=timeout) as response:
            conn = getattr(response, "_revl_conn", None)
            status = response.status
            raw = _read_capped(response, max_bytes)
            # only a reply read whole, on a connection the server is keeping
            # open, goes back to the pool; anything else is closed
            reusable = conn is not None and not response.will_close
    except _RedirectRefused as exc:
        _close_carried(exc.response)
        raise fail(f"HTTP {exc.code} redirect refused: {url} is the endpoint "
                   f"this role is bound to, and a redirect would send the "
                   f"prompt to a host the placement check never judged",
                   exc.code) from None
    except _TooLarge:
        raise fail(f"the reply from {url} is larger than {max_bytes} bytes and "
                   f"was refused; raise `max_reply_bytes` on the role's "
                   f"binding if a reply this large is expected") from None
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(ERROR_BODY_LIMIT).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - the body is best-effort context
            detail = ""
        _close_carried(exc.fp)
        raise fail(f"HTTP {exc.code} from {url}: {detail}", exc.code) from None
    except urllib.error.URLError as exc:
        raise (timed_out() if deadline.expired else
               fail(f"cannot reach {url}: {exc.reason}")) from None
    except TimeoutError:
        raise timed_out() from None
    except OSError as exc:
        raise (timed_out() if deadline.expired else
               fail(f"connection to {url} failed: {exc}")) from None
    except http.client.HTTPException as exc:
        # not an OSError: a body shorter than its Content-Length
        # (IncompleteRead), a status line that is not HTTP (BadStatusLine)
        raise (timed_out() if deadline.expired else
               fail(f"malformed HTTP response from {url}: "
                    f"{type(exc).__name__}")) from None
    finally:
        deadline.cancel()
        if conn is not None:
            if reusable and not deadline.expired:
                conn._revl_pool.checkin(conn)
            else:
                conn.close()
    if deadline.expired:
        # the connection was shut mid-body and the read ended early, quietly
        raise timed_out()

    if status != 200:
        raise fail(f"HTTP {status} from {url}: "
                   f"{raw[:ERROR_BODY_LIMIT].decode('utf-8', 'replace')}",
                   status)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - see rule 4
        # not only JSONDecodeError: an integer of thousands of digits is a
        # ValueError and deep nesting a RecursionError
        raise fail(f"unparseable JSON from {url}: {type(exc).__name__}: "
                   f"{exc}") from None
    if not isinstance(parsed, dict):
        raise fail(f"{url} answered with a JSON {type(parsed).__name__}, "
                   f"not an object")
    return parsed
