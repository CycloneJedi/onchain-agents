"""Stdio line pre-check (thirteenth pass, output serialization added in the fourteenth pass).

The MCP SDK reads one JSON-RPC message per stdin line. When its parser rejects a line (not JSON, an empty
line, a batch or array, a missing jsonrpc field, params that are not an object, or JSON nested too deeply),
it drops the line and sends no reply. This module sits in front of the SDK's stdin: a reader thread copies
stdin to a pipe that becomes the server's stdin, checks each line with the SDK's own message validator, and
for a line the validator rejects writes a JSON-RPC error reply to stdout. Rejected lines are not forwarded.
Lines the validator accepts are forwarded unchanged, so valid traffic behaves exactly as before.

Output (fourteenth pass): every byte that reaches the real stdout goes through one serialized path. Before the
SDK starts, the real stdout is saved and fd 1 is pointed at the write end of an internal pipe. The SDK then
duplicates that pipe end as its private wire and points fd 1 at stderr, so stray prints still miss the wire.
One writer thread reads the internal pipe and copies complete lines to the real stdout under a lock; the
reader thread's error replies go to the real stdout under the same lock, always as whole lines. A line is
never split by another writer, even when the client reads stdout slowly and the stdout pipe fills.
On shutdown the writer drains everything left in the internal pipe, including a final line without newline.

Stdin EOF (fifteenth pass): the SDK cancels requests still in flight when it sees stdin end, so a client that
sends a burst and closes stdin at once could lose replies, especially while it reads stdout slowly. When the
real stdin ends, the reader thread now waits before closing the pipe that is the SDK's stdin: it waits until
output has been quiet for EOF_QUIET seconds and no output is pending or blocked (bounded by EOF_MAX_WAIT, and
ended early if the client closed stdout). Requests already forwarded are answered before the SDK sees EOF.

Replies follow JSON-RPC 2.0: -32700 for a parse error (including nesting too deep), -32600 for an invalid
request. The id is echoed when it can be read safely, otherwise null. A malformed notification (an object
with a method and no id) gets no reply, as JSON-RPC requires. Nothing here signs, sends or reads keys.
"""
import atexit
import json
import os
import queue
import time
import select
import sys
import threading

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
MAX_LINE_BYTES = 4 * 1024 * 1024  # longer lines are scanned, and forwarded if valid (see check_line)
MAX_OVERSIZE_DEPTH_BYTES = 64 * 1024 * 1024  # oversized lines above this are forwarded as before
NEST_PRESCAN = 150  # only lines nested deeper than this can hit the SDK's recursion limit
SHUTDOWN_WAIT = 5.0  # seconds to wait for SDK output still in flight at interpreter exit
EOF_QUIET = 1.0  # fifteenth pass: seconds of no output before the SDK was told stdin ended (replaced below)
EOF_GRACE = 0.1  # seconds kept after stdin EOF even when no forwarded request is outstanding
EOF_MAX_WAIT = 120.0  # upper bound on that wait
EOF_EXIT_GRACE = 5.0  # extra seconds after EOF_MAX_WAIT before a stuck process is stopped


def _depth(raw):
    """Maximum nesting of arrays and objects, ignoring brackets inside strings. Iterative."""
    d = m = 0
    ins = esc = False
    for ch in raw:
        if ins:
            if esc:
                esc = False
            elif ch == 0x5C:  # backslash
                esc = True
            elif ch == 0x22:  # quote
                ins = False
            continue
        if ch == 0x22:
            ins = True
        elif ch in (0x5B, 0x7B):  # [ {
            d += 1
            if d > m:
                m = d
        elif ch in (0x5D, 0x7D):  # ] }
            d -= 1
    return m


def _safe_id(obj):
    if isinstance(obj, dict) and "id" in obj:
        i = obj["id"]
        if i is None or isinstance(i, str) or (isinstance(i, int) and not isinstance(i, bool)):
            if isinstance(i, str) and len(i) > 200:
                return None
            if isinstance(i, int) and i.bit_length() > 256:
                return None
            return i
    return None


def check_line(raw, validate):
    """Return None if the line should be forwarded, or an error reply (bytes) / b'' (drop silently).

    Lines longer than MAX_LINE_BYTES used to be forwarded untouched, so an invalid one was dropped by the SDK
    with no reply. They are now checked like shorter lines. A valid long line is forwarded unchanged. An
    invalid long line gets the same reply a shorter invalid line would get. The line is already in memory
    (it was read from stdin), and the check adds no second copy of it beyond the decoded text."""
    if len(raw) > MAX_OVERSIZE_DEPTH_BYTES:
        return None
    text = raw.decode("utf-8", errors="replace")
    deep = _depth(raw) > NEST_PRESCAN
    try:
        validate(text)
        return None
    except RecursionError:
        pass
    except Exception as exc:
        if not deep and "recursion limit" not in str(exc):
            pass
        else:
            deep = True
    # The SDK would drop this line. Decide on a reply.
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        obj = _UNPARSED
    if deep:
        rid = _safe_id(obj) if obj is not _UNPARSED else None
        if obj is not _UNPARSED and isinstance(obj, dict) and "id" not in obj and "method" in obj:
            return b""
        return _reply(rid, PARSE_ERROR, "Parse error: input is nested too deeply")
    if obj is _UNPARSED:
        return _reply(None, PARSE_ERROR, "Parse error")
    if isinstance(obj, dict):
        if "id" not in obj and isinstance(obj.get("method"), str):
            return b""  # malformed notification: no reply
        return _reply(_safe_id(obj), INVALID_REQUEST, "Invalid Request")
    return _reply(None, INVALID_REQUEST, "Invalid Request: expected a single JSON-RPC object, batches are not supported")


_UNPARSED = object()


def _reply(rid, code, message):
    return (json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}) + "\n").encode()



def _id_key(i):
    """Hashable key for a JSON-RPC id. Strings and numbers are different ids. None if not a usable id."""
    if isinstance(i, bool) or i is None:
        return None
    if isinstance(i, str):
        return ("s", i)
    if isinstance(i, int):
        return ("n", i)
    if isinstance(i, float):
        return ("n", i)
    return None


def _request_key(raw):
    """Key of a forwarded line if it is a request that expects a reply (has a method and an id), else None.
    Notifications (no id) and client responses are not counted. Batch arrays are rejected by the SDK and are
    answered by the pre-check, so they are never forwarded."""
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if isinstance(obj, dict) and isinstance(obj.get("method"), str) and "id" in obj:
        return _id_key(obj["id"])
    return None


def _reply_keys(data):
    """Keys of ids carried by response lines (result or error, no method) in bytes written to stdout."""
    keys = []
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and "method" not in obj and ("result" in obj or "error" in obj) and "id" in obj:
            k = _id_key(obj["id"])
            if k is not None:
                keys.append(k)
    return keys



def _cancel_key(raw):
    """Key of the request id named by a forwarded notifications/cancelled, else None.
    The SDK sends no reply for a cancelled request, so that request must not keep holding the exit."""
    if b"notifications/cancelled" not in raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if isinstance(obj, dict) and obj.get("method") == "notifications/cancelled" and "id" not in obj:
        params = obj.get("params")
        if isinstance(params, dict) and "requestId" in params:
            return _id_key(params["requestId"])
    return None


class _StdoutMux:
    """The single path to the real stdout. Writes whole lines under one lock."""

    def __init__(self, real_out, pipe_r, pipe_w, stdout_fd):
        self.real_out = real_out
        self.pipe_r = pipe_r
        self.pipe_w = pipe_w  # kept open so the writer never sees EOF while the process runs
        self.stdout_fd = stdout_fd
        self.lock = threading.Lock()
        self.buf = bytearray()
        self.broken = False
        self.wake_r, self.wake_w = os.pipe()
        self.thread = threading.Thread(target=self._run, name="stdio-stdout-writer", daemon=True)
        self.last_activity = 0.0
        self.in_write = 0
        # sixteenth pass: forwarded requests still waiting for a reply, and ids that were answered
        self.pending_lock = threading.Lock()
        self.pending = {}  # id key -> number of forwarded requests with that id not yet answered
        # onboarding kit fix: ids that were reused while still in flight (a client error under JSON-RPC).
        # For such an id a cancellation cannot say which request it names, so it does not clear anything.
        self.reused = set()

    # -- writing to the real stdout
    def write_line(self, data):
        if self.broken or not data:
            return
        with self.lock:
            self.in_write += 1
            try:
                _write_all(self.real_out, data)
            except OSError:
                self.broken = True  # client closed stdout; nothing more can be delivered
            else:
                self.note_replies(data)
            finally:
                self.in_write -= 1
                import time as _t
                self.last_activity = _t.monotonic()

    # -- tracking of unanswered requests (sixteenth pass)
    def note_request(self, key):
        if key is None:
            return
        with self.pending_lock:
            if self.pending.get(key):
                self.reused.add(key)
            self.pending[key] = self.pending.get(key, 0) + 1

    def note_cancel(self, key):
        """Drop one outstanding request with this id. Unknown ids and ids already answered are ignored.
        If another request with the same id is still waiting, or the id was reused while in flight, nothing is
        cleared: the SDK may still answer the other request, and its reply must not be lost at stdin EOF."""
        if key is None:
            return
        with self.pending_lock:
            if key in self.reused or self.pending.get(key, 0) > 1:
                return
            if self.pending.get(key):
                self.pending[key] -= 1
                if not self.pending[key]:
                    del self.pending[key]

    def note_replies(self, data):
        keys = _reply_keys(data)
        if not keys:
            return
        with self.pending_lock:
            for k in keys:
                if self.pending.get(k):
                    self.pending[k] -= 1
                    if not self.pending[k]:
                        del self.pending[k]
                        self.reused.discard(k)

    def outstanding(self):
        with self.pending_lock:
            return sum(self.pending.values())

    def _take_lines(self, chunk, final=False):
        self.buf += chunk
        nl = self.buf.rfind(b"\n")
        if nl >= 0:
            out = bytes(self.buf[: nl + 1])
            del self.buf[: nl + 1]
            self.write_line(out)
        if final and self.buf:
            out = bytes(self.buf)
            self.buf.clear()
            self.write_line(out)

    def _drain_available(self):
        while True:
            r, _, _ = select.select([self.pipe_r], [], [], 0)
            if not r:
                return
            try:
                chunk = os.read(self.pipe_r, 65536)
            except OSError:
                return
            if not chunk:
                return
            self._take_lines(chunk)

    def _run(self):
        try:
            while True:
                r, _, _ = select.select([self.pipe_r, self.wake_r], [], [])
                if self.pipe_r in r:
                    try:
                        chunk = os.read(self.pipe_r, 65536)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    self._take_lines(chunk)
                    import time as _t
                    self.last_activity = _t.monotonic()
                if self.wake_r in r:
                    break
            self._drain_available()
            self._take_lines(b"", final=True)
        except Exception:
            pass
        finally:
            self.finished.set()

    def shutdown(self):
        """Called at interpreter exit: let output still in flight arrive, then drain and flush."""
        import time
        try:
            sys.stdout.flush()
        except Exception:
            pass
        # If the SDK transport is still claimed, its stdout writer may still be writing final replies.
        # Wait (bounded) until the transport releases its claim and the pipe has been quiet for a moment.
        try:
            from mcp.server import stdio as sdk_stdio
            claims = sdk_stdio._claims
        except Exception:
            claims = None
        end = time.monotonic() + SHUTDOWN_WAIT
        quiet_since = None
        while time.monotonic() < end:
            claimed = bool(claims) and self.stdout_fd in claims
            pending = bool(select.select([self.pipe_r], [], [], 0)[0])
            if claimed or pending:
                quiet_since = None
            else:
                if quiet_since is None:
                    quiet_since = time.monotonic()
                elif time.monotonic() - quiet_since >= 0.05:
                    break
            time.sleep(0.01)
        try:
            os.write(self.wake_w, b"x")
        except OSError:
            pass
        # Bounded: if the writer is blocked on a stdout nobody reads, do not hang here.
        self.thread.join(EOF_EXIT_GRACE)


def install(stdin_fd=0, stdout_fd=1):
    """Put the pre-check in front of fd 0 and the serialized writer behind fd 1. Call before the SDK takes over stdio."""
    import mcp_types as types

    def validate(text):
        types.jsonrpc_message_adapter.validate_json(text, by_name=False)

    saved_in = os.dup(stdin_fd)
    real_out = os.dup(stdout_fd)

    # stdout: fd 1 -> internal pipe; one writer thread copies complete lines to the real stdout
    out_r, out_w = os.pipe()
    os.dup2(out_w, stdout_fd)
    mux = _StdoutMux(real_out, out_r, out_w, stdout_fd)
    mux.finished = threading.Event()
    mux.thread.start()

    # stdin: reader thread -> pipe -> SDK
    r, w = os.pipe()
    os.dup2(r, stdin_fd)
    os.close(r)

    lines = queue.Queue()
    eof_at = []  # set once, when the real stdin ends

    def read_stdin():
        """Reads the real stdin into a queue, so stdin EOF is noticed even if processing a line blocks
        on a stdout that the client is not reading."""
        src = os.fdopen(saved_in, "rb", buffering=0)
        try:
            for raw in iter(src.readline, b""):
                lines.put(raw)
        except Exception:
            pass
        finally:
            eof_at.append(time.monotonic())
            lines.put(None)

    def pump():
        last_forwarded = b"\n"
        try:
            while True:
                raw = lines.get()
                if raw is None:
                    break
                body = raw.rstrip(b"\r\n")
                try:
                    verdict = check_line(body, validate)
                except Exception:
                    verdict = None  # never lose a line because of the pre-check itself
                if verdict is None:
                    try:
                        mux.note_request(_request_key(body))
                        mux.note_cancel(_cancel_key(body))
                    except Exception:
                        pass
                    _write_all(w, raw)
                    last_forwarded = raw
                elif verdict:
                    mux.write_line(verdict)
        except Exception:
            pass
        finally:
            # A last line without a newline reaches the SDK only when its stdin ends. End that line first,
            # so the SDK can answer it while we still hold the EOF.
            if last_forwarded and not last_forwarded.endswith(b"\n"):
                try:
                    _write_all(w, b"\n")
                except OSError:
                    pass
            # Hold the SDK's stdin EOF until every forwarded request has its reply on stdout, or a bound applies.
            # If nothing is outstanding, only a short grace is kept, so exit is not delayed by the full quiet time.
            hard = time.monotonic() + EOF_MAX_WAIT
            grace_until = time.monotonic() + EOF_GRACE
            while time.monotonic() < hard and not mux.broken:
                busy = mux.in_write > 0 or bool(select.select([mux.pipe_r], [], [], 0)[0]) or len(mux.buf) > 0
                if mux.outstanding() == 0 and not busy and time.monotonic() >= grace_until:
                    break
                time.sleep(0.02)
            try:
                os.close(w)
            except OSError:
                pass

    def watchdog():
        """If the client closed stdin and then nothing can be delivered for EOF_MAX_WAIT seconds (for example
        the client never reads stdout, so every write blocks), stop the process instead of hanging. While the
        client keeps reading, even slowly, writes keep completing and the process stays alive."""
        while not eof_at:
            time.sleep(0.1)
        while True:
            time.sleep(0.5)
            if mux.broken:
                return
            last = max(eof_at[0], mux.last_activity)
            if time.monotonic() - last >= EOF_MAX_WAIT + EOF_EXIT_GRACE:
                os._exit(0)

    threading.Thread(target=read_stdin, name="stdio-stdin-reader", daemon=True).start()
    threading.Thread(target=watchdog, name="stdio-eof-watchdog", daemon=True).start()
    threading.Thread(target=pump, name="stdio-precheck", daemon=True).start()
    atexit.register(mux.shutdown)
    return mux


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]
