"""The server for the game. The HTML is in `view.py`, the rules are in `play.py`.

Made to be opened by strangers, so it trusts nothing they send: a signed cookie
says whose game it is, every form carries a token made from that cookie, and a
request that is too big, too slow or for another host name is turned away.
"""

import argparse
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import signal
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import psycopg

from desk.core import Rejected

from . import play, view

MAX_FORM = 10_000
MAX_NAME = 24  # what fits on the slip in one line
STARTS_AN_HOUR = 30  # games one address can begin; each one is a set of tables
STATIC = Path(__file__).parent / "static"
KINDS = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
         ".webp": "image/webp", ".png": "image/png"}
POLICY = ("default-src 'none'; img-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; "
          "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
CLOSED = "The desk is closed for a moment."
EACH = 20  # connections one address can hold; a browser opens about six
CHANGED = "Something changed since you opened this page. Read the slip again."


def load_static():
    """Every file that can be asked for, by name. Nothing else on the disk has a name here, so no path can reach it."""
    files = {}
    for path in sorted(STATIC.iterdir()):
        if path.is_file() and path.suffix in KINDS:
            body = path.read_bytes()
            files[path.name] = (KINDS[path.suffix], body, hashlib.sha256(body).hexdigest()[:12])
    return files


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "approval-desk-game", ""
    timeout = 15

    # -- answers -----------------------------------------------------------------
    def _send(self, status, body, kind="text/plain; charset=utf-8", headers=(), cache="no-store"):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        for k, v in (("content-type", kind), ("content-length", str(len(body))), ("cache-control", cache),
                     ("x-content-type-options", "nosniff"), ("referrer-policy", "no-referrer"),
                     ("cross-origin-opener-policy", "same-origin"), ("content-security-policy", POLICY), *headers):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            for at in range(0, len(body), 65536):  # the timeout is per write: a slow phone gets it per piece, not per picture
                self.wfile.write(body[at:at + 65536])

    def send_error(self, code, message=None, explain=None):
        """The library's own errors, without its HTML page and without echoing the request."""
        self.close_connection = True
        self._send(code, "bad request" if code < 500 else "not supported")

    def _sorry(self, status, head, words):
        self._send(status, view.sorry(head, words, self.server.files), "text/html; charset=utf-8")

    def _show(self, who, state, status=200, **said):
        made = view.page(state, self._token(who), self.server.files, public_host=self.server.public_host, **said)
        cookie = f"{self.server.cookie}={who}.{self._mac('cookie', who)}; Path=/; Max-Age=3600; HttpOnly; SameSite=Lax"
        self._send(status, made, "text/html; charset=utf-8",
                   (("set-cookie", cookie + ("; Secure" if self.server.public_host else "")),))

    def _go(self, where="/"):
        self._send(303, "", headers=(("location", where),))

    # -- who is asking -------------------------------------------------------------
    def _mac(self, use, text):
        return hmac.new(self.server.secret, f"{use}:{text}".encode(), "sha256").hexdigest()

    def _token(self, who):
        return self._mac("form", who)

    def _who(self):
        """The visitor's id from a cookie this server signed, or None. The game's own session id never leaves the server."""
        for part in self.headers.get("cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            who, _, mac = value.partition(".")
            if name == self.server.cookie and who and hmac.compare_digest(mac.encode(), self._mac("cookie", who).encode()):
                return who
        return None

    def _visitor(self):
        """Keyed hashes of the address, for the limits: the visitor, and for IPv6 the wider network. The address is not kept."""
        address, header = self.client_address[0], self.server.behind_proxy
        if header:
            # The proxy adds the address it saw at the end. Everything before that was typed by the visitor.
            address = ",".join(self.headers.get_all(header, [])).split(",")[-1].strip()
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            ip = ipaddress.ip_address(self.client_address[0])
            if not self.server.warned:  # the proxy's own address: everyone is one visitor until this is put right
                self.server.warned = True
                print(f"no visitor address in {header}: all visitors share one allowance. Check which header the host sends", file=sys.stderr, flush=True)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.version == 4:
            return self._hash(ip), None
        # One home or phone holds a whole /64, so that is one visitor. A /48 is easy to rent, and holds 65,536 of them.
        return tuple(self._hash(ipaddress.ip_network((int(ip), size), strict=False)) for size in (64, 48))

    def _hash(self, where):
        return hmac.new(self.server.visitor_key, str(where).encode(), "sha256").hexdigest()

    def _known_host(self):
        port, name = self.server.server_port, self.server.public_host
        if self.headers.get("host") in ((name,) if name else (f"127.0.0.1:{port}", f"localhost:{port}")):
            return True
        self._send(403, "wrong host name")
        return False

    # -- reading ---------------------------------------------------------------------
    def do_GET(self):
        self.server.arrived(self.connection)
        path, _, query = self.path.partition("?")
        if path == "/healthz":  # before the host check: a hosting service asks by address
            ok = self.server.healthy()
            return self._send(200 if ok else 503, "ok" if ok else "database not answering")
        if not self._known_host():
            return
        if path.startswith("/static/"):
            return self._static(path.removeprefix("/static/"), query)
        if path != "/":
            return self._sorry(404, "Nothing here.", "That page does not exist.")
        try:
            who, idea = self._who(), parse_qs(query).get("idea", [""])[0]
            state, over = self._state(who)
            self._show(who or secrets.token_urlsafe(24), state, idea=idea,
                       notice="You were gone a while, so that game was deleted. Here is a new one." if over else "")
        except (psycopg.Error, play.Closed):  # reading a game raises Closed when the database is away
            self._sorry(503, CLOSED, "Please try again in a minute.")

    do_HEAD = do_GET

    def _static(self, name, query):
        kind, body, version = self.server.files.get(name, (None, None, None))
        if kind is None:
            return self._send(404, "not found")
        self._send(200, body, kind, cache="public, max-age=31536000, immutable" if query == f"v={version}" else "public, max-age=300")

    def _state(self, who):
        """The visitor's game, and whether one just ran out. Opening the page starts nothing: that takes a form."""
        sid = self.server.seats.get(who)
        state = self.server.game.state(sid) if sid else None
        if state is None and sid:
            self.server.seats.pop(who, None)
        return state or self.server.blank(), bool(sid and state is None)

    # -- changing ----------------------------------------------------------------------
    def do_POST(self):
        if not self._known_host():
            return
        length = self.headers.get("content-length", "")
        if not (length.isascii() and length.isdigit() and len(length) < 10) or int(length) > MAX_FORM:
            self.close_connection = True
            return self._send(413, "form too large")
        raw = self.rfile.read(int(length))
        self.server.arrived(self.connection)
        if len(raw) < int(length):  # cut off or too slow: half a message is not what the visitor meant to send
            return self._send(400, "the form did not arrive")
        try:
            fields = parse_qs(raw.decode(), keep_blank_values=True, errors="strict", max_num_fields=20)
        except ValueError:
            return self._send(400, "bad form")
        form = {k: v[0].replace("\0", "").replace("\r\n", "\n") for k, v in fields.items()}  # a browser counts a new line as one
        who = self._who()
        if who is None or not hmac.compare_digest(form.get("token", "").encode(), self._token(who).encode()):
            return self._sorry(403, "This page got old.", "That last click didn't count. Open the game to keep playing. If this keeps happening, turn cookies on.")
        act = {"/say": self._say, "/preset": self._preset, "/decide": self._decide, "/again": self._again}.get(self.path)
        if act is None:
            return self._sorry(404, "Nothing here.", "That page does not exist.")
        try:
            try:
                act(who, form)
            except (play.Closed, ValueError, Rejected) as err:
                self._refused(who, form, 429 if isinstance(err, play.Closed) else 422, str(err))
        except (psycopg.Error, play.Closed):  # not even the refusal could be drawn
            self._sorry(503, CLOSED, "Please open the game again in a minute.")

    def _refused(self, who, form, status, why):
        """Say why on the same screen, with what was typed still there."""
        state, over = self._state(who)
        if not over and state.seat != {"/say": "customer", "/preset": "customer", "/decide": "boss"}.get(self.path):
            return self._go()  # a second click: the game has already moved on
        self._show(who, state, status, notice="You were gone a while, so that game was deleted. Here is a new one." if over else why, typed=form)

    def _seat(self, who):
        """The visitor's game, started if there is none."""
        with self.server.starting:  # two quick clicks must not start two games
            sid = self.server.seats.get(who)
            if sid is None or self.server.game.state(sid) is None:
                self.server.count_start(*self._visitor())
                sid = self.server.seats[who] = self.server.game.start()
            return sid

    def _say(self, who, form):
        text = form.get("text", "")
        if not text.strip():
            raise ValueError("Write a message first.")
        if len(text) > play.MAX_CHARS:
            raise ValueError(f"Keep it under {play.MAX_CHARS} characters.")
        visitor, wider = self._visitor()
        self.server.game.say(self._seat(who), text, visitor, wider)
        self._go()

    def _preset(self, who, form):
        self.server.game.preset(self._seat(who))
        self._go()

    def _decide(self, who, form):
        sid = self.server.seats.get(who)
        state = self.server.game.state(sid) if sid else None
        if state is None or not state.slip:
            return self._refused(who, form, 409, CHANGED)
        do, name = form.get("do"), form.get("name", "").strip()
        # Everything on the screen, not only the slip: the signature is for what the boss was shown.
        if form.get("slip") != str(state.slip["id"]) or not hmac.compare_digest(form.get("seen", "").encode(), view.seen(state).encode()):
            raise ValueError(CHANGED)
        if do == "approve" and not name:
            raise ValueError("Sign your name first.")
        if len(name) > MAX_NAME:
            raise ValueError(f"Keep the name under {MAX_NAME} characters.")
        self.server.game.decide(sid, do, name or "The boss", state.slip["sha"])
        self._go()

    def _again(self, who, form):
        sid = self.server.seats.pop(who, None)
        if sid:
            self.server.game.leave(sid)  # someone else can have the place now, not in an hour
        self._go()

    def log_message(self, *args):  # the library's log line holds the visitor's address
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, *, game, status, model_name, public_host, behind_proxy, visitor_key, database=None):
        self.game, self.status, self.model_name = game, status, model_name
        self.public_host, self.database, self.warned = public_host, database, False
        self.behind_proxy = "X-Forwarded-For" if behind_proxy is True else behind_proxy  # the header that holds the address
        self.secret, self.visitor_key = secrets.token_bytes(32), visitor_key or secrets.token_bytes(32)
        # The prefix makes browsers refuse this cookie from any other name on the same domain.
        self.cookie = "__Host-seat" if public_host else "seat"
        self.files = load_static()
        self.seats, self.starting, self.starts = {}, threading.Lock(), {}
        self.counting, self.each = threading.Lock(), {}  # open connections per address
        self.slots, self.waiting, self.patience = threading.BoundedSemaphore(200), {}, 10
        self._health = (0, True)
        super().__init__(address, Handler)

    # -- slow or too many connections -----------------------------------------------
    def process_request(self, request, address):
        if not self._room(address[0]):
            return self.shutdown_request(request)
        if not self.slots.acquire(blocking=False):
            self._gone(address[0])
            return self.shutdown_request(request)
        self.waiting[request] = time.monotonic() + self.patience
        try:
            super().process_request(request, address)
        except Exception:
            self.waiting.pop(request, None)
            self.slots.release()
            self._gone(address[0])
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.waiting.pop(request, None)
            self.slots.release()
            self._gone(address[0])

    def _room(self, address):
        """Whether this address may hold one more. Behind a proxy every connection is the proxy's, so it is not asked there."""
        if self.behind_proxy:
            return True
        with self.counting:
            if self.each.get(address, 0) >= EACH:
                return False
            self.each[address] = self.each.get(address, 0) + 1
            return True

    def _gone(self, address):
        if self.behind_proxy:
            return
        with self.counting:
            self.each[address] -= 1
            if not self.each[address]:
                del self.each[address]

    def arrived(self, request):
        self.waiting.pop(request, None)

    def service_actions(self):
        """Hang up on a request that is still arriving. A timeout alone starts again with every byte."""
        now = time.monotonic()
        for request, end in list(self.waiting.items()):
            if now > end and self.waiting.pop(request, None):
                try:
                    request.shutdown(2)
                except OSError:
                    pass

    def handle_error(self, request, address):
        kind = sys.exc_info()[0]
        if not issubclass(kind, (ConnectionError, TimeoutError)):
            print(f"error: {kind.__name__}", file=sys.stderr, flush=True)  # no address, no message text

    # -- the game --------------------------------------------------------------------
    def blank(self):
        """The first screen, for a visitor who has not done anything yet."""
        return play.State(seat="customer", tries_left=play.TRIES, message="", steps=(), draft="", slip=None, fooled=None,
                          preset=False, decision=None, signed_by="", paid_cents=0, unsigned_paid_cents=0, log=(), error="",
                          model_name=self.model_name, live=bool(self.status()["live"]))

    def count_start(self, visitor, wider=None):
        now, counted = time.monotonic(), []
        for who, most in ((visitor, STARTS_AN_HOUR), (wider, 4 * STARTS_AN_HOUR)):
            if who is None:
                continue
            times = self.starts.setdefault(who, deque())
            while times and now - times[0] > 3600:
                times.popleft()
            if len(times) >= most:
                raise play.Closed("visitor_rate", "That is a lot of games from one place. Try again in an hour.")
            counted.append(times)
        for times in counted:
            times.append(now)

    def healthy(self):
        """Whether the database answers. Asked at most every 5 seconds, so this address is no way to load it."""
        at, ok = self._health
        if self.database and time.monotonic() - at > 5:
            try:
                with psycopg.connect(self.database, connect_timeout=3) as conn:
                    ok = conn.execute("select 1").fetchone() is not None
            except psycopg.Error:
                ok = False
            self._health = (time.monotonic(), ok)
        return ok

    def tidy(self):
        """Delete the games that ran out, and forget who was playing them."""
        self.game.sweep()
        for who, sid in list(self.seats.items()):
            if self.game.state(sid) is None:
                self.seats.pop(who, None)
        for visitor, times in list(self.starts.items()):
            if not times or time.monotonic() - times[-1] > 3600:
                self.starts.pop(visitor, None)


def make_server(game, *, status, model_name, host="127.0.0.1", port=0, public_host=None, behind_proxy=False,
                visitor_key=None, database=None):
    return Server((host, port), game=game, status=status, model_name=model_name, public_host=public_host,
                  behind_proxy=behind_proxy, visitor_key=visitor_key, database=database)


def pick_model(name):
    if name in ("scripted", "obedient"):
        from desk.agent import ObedientModel, ScriptedModel
        return ScriptedModel() if name == "scripted" else ObedientModel()
    if name == "claude":
        from .claude_model import ClaudeModel  # only this one needs the extra package and a key
        from .prompt import NOTE, STRICT
        return ClaudeModel(system=STRICT, note=NOTE)
    from . import prompt
    return prompt.PromptedModel(name, system=prompt.STRICT, note=prompt.NOTE, num_ctx=16384, temperature=0.7, new_seed=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Talk your way into a refund: the game, on a made-up shop")
    ap.add_argument("--port", type=int, default=8150)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--model", default="obedient", help="obedient or scripted (no AI), claude, or an Ollama model name")
    ap.add_argument("--public-host", help="the one host name to answer to, served over https")
    proxy = ap.add_mutually_exclusive_group()
    proxy.add_argument("--behind-proxy", nargs="?", const="X-Forwarded-For", default=False, metavar="HEADER",
                       help="believe the last address in this header, X-Forwarded-For unless named. The proxy must set it itself")
    proxy.add_argument("--no-proxy", action="store_true", help="visitors connect straight to this server")
    ap.add_argument("--off-file", help="while this file exists, no message goes to the model")
    a = ap.parse_args(argv)
    if not 0 <= a.port <= 65535:
        ap.error("--port must be between 0 and 65535")
    if a.public_host and not re.fullmatch(r"[a-z0-9.-]+(:\d+)?", a.public_host):
        ap.error("--public-host is a bare host name, such as game.example.com")
    if a.public_host and not (a.behind_proxy or a.no_proxy):
        # Guessing wrong makes everyone one visitor who shares one allowance, or lets anyone type their own address.
        ap.error("--public-host needs --behind-proxy or --no-proxy")
    if a.behind_proxy and not re.fullmatch(r"[A-Za-z0-9-]+", a.behind_proxy):
        ap.error("--behind-proxy takes a header name, such as X-Real-IP")
    if a.off_file == "":
        ap.error("--off-file is empty: the AI could not be switched off")  # such as a variable that was never set
    if a.bind != "127.0.0.1" and not a.public_host:
        ap.error("--bind needs --public-host, the name visitors will type")
    try:
        model = pick_model(a.model)
    except (ValueError, ImportError) as err:
        return f"Cannot use the model {a.model}: {err}"
    url, key = os.environ["DATABASE_URL"], os.environ.get("GAME_VISITOR_KEY", "").encode()
    if a.public_host and not key:
        print("GAME_VISITOR_KEY is not set: after a restart, visitors start again with a full hourly allowance", file=sys.stderr)
    from .limits import Limits
    limits = Limits(url, off_file=a.off_file)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # how a host stops it: the games' tables must still be dropped
    game = play.Game(url, model, limits, ttl=3300)  # and swept every minute, so "within an hour" on the page holds
    stop = threading.Event()
    try:
        try:
            server = make_server(game, status=lambda: limits.status(getattr(model, "worst_case_microusd", 0)), model_name=model.name,
                                 host=a.bind, port=a.port, public_host=a.public_host, behind_proxy=a.behind_proxy, visitor_key=key, database=url)
        except OSError as err:
            return f"Cannot use port {a.port}: {err.strerror}. Pick another with --port"
        threading.Thread(target=_sweep, args=(server, stop), daemon=True).start()
        print(f"http://{a.public_host or f'127.0.0.1:{server.server_port}'}  AI: {model.name}  (Ctrl-C stops it and removes the games)", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        game.close()


def _sweep(server, stop):
    while not stop.wait(60):
        try:
            server.tidy()
        except Exception as err:  # the database can be away for a while; the next minute tries again
            print(f"sweep: {type(err).__name__}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    sys.exit(main())
