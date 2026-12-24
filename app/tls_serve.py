"""tls_serve.py -- serve an existing `http.server` handler on EXTRA ports: plain HTTP (e.g. 80,
for a bare-hostname URL) and HTTPS (e.g. 443) from a PEM pair that is RE-READ WHEN IT CHANGES.

Stdlib only. For small stdlib web apps (ThreadingHTTPServer + a handler class), so each can
serve its own certificate without a proxy. The app keeps its own canonical port;
this only ADDS listeners, and every one of them is fail-soft: a port that will not bind or a
certificate that is missing costs that listener, never the app.

    import tls_serve
    tls_serve.start_extra(Handler, log=log.info)       # reads WEB_HTTP_ALT_PORT / WEB_HTTPS_PORT
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler); srv.serve_forever()

Environment (all optional; unset = that listener is off):
    WEB_HTTP_ALT_PORT   extra plain-HTTP port, e.g. 80
    WEB_HTTP_ALT_REDIRECT  1 = that port REDIRECTS (302, or 307 for a write) to https on WEB_HTTPS_PORT instead of
                        serving the app -- only once the HTTPS listener is up; if it is not,
                        the port serves the app as before, so a bad certificate never leaves a
                        bare-hostname URL pointing at nothing
    WEB_HTTPS_PORT      HTTPS port, e.g. 443
    WEB_TLS_CERT        chain PEM   (default /certs/fullchain.pem)
    WEB_TLS_KEY         key PEM     (default /certs/privkey.pem)

Two things that are easy to get wrong:
  * RELOAD. A public CA's leaf is replaced ~30 days before it expires. A context loaded once
    serves the old leaf past its expiry while the app looks healthy. load_cert_chain() on the
    LIVE context is enough -- new handshakes take the new certificate -- so a thread checks the
    files' mtimes hourly; a failed load (a half-written file) keeps the previous one.
  * THE HANDSHAKE RUNS IN THE WORKER THREAD, not the accept loop (do_handshake_on_connect is
    off, so it happens on the first read, inside the per-request thread). Otherwise one client
    that opens a socket and says nothing stalls every other connection to that port.
"""
import os
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__all__ = ["start_extra"]


class _TLSServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, handler, ctx):
        self._ctx = ctx
        super().__init__(addr, handler)

    def get_request(self):
        sock, addr = self.socket.accept()
        return self._ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    def handle_error(self, request, client_address):
        pass   # a scanner or a client that hangs up mid-handshake is not an app error


def _watch(ctx, cert, key, log, every_s):
    def stamp():
        return tuple(os.stat(p).st_mtime_ns for p in (cert, key))
    seen = stamp()
    while True:
        threading.Event().wait(every_s)
        try:
            now = stamp()
            if now != seen:
                ctx.load_cert_chain(cert, key)
                seen = now
                log("HTTPS certificate reloaded from disk")
        except (OSError, ssl.SSLError) as exc:
            log("HTTPS certificate reload failed (%s); still serving the previous one" % exc)


def _redirect_handler(https_port):
    """A handler that sends every request to the same host and path over https."""
    suffix = "" if https_port == 443 else ":%d" % https_port

    class Redirect(BaseHTTPRequestHandler):
        def _go(self):
            host = self.headers.get("Host") or self.server.server_address[0]
            host = host.split("]")[0] + "]" if host.startswith("[") else host.split(":")[0]
            # Temporary on purpose: a cached 301 outlives a later HTTPS failure, and 307
            # keeps a POST a POST.
            self.send_response(302 if self.command in ("GET", "HEAD") else 307)
            self.send_header("Location", "https://%s%s%s" % (host, suffix, self.path))
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _go

        def log_message(self, *args):
            pass

    return Redirect


def _serve(srv):
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()


def start_extra(handler, host="0.0.0.0", http_port=None, https_port=None,
                cert=None, key=None, log=print, reload_every_s=3600.0):
    """Start the extra listeners in daemon threads; return a list of what is serving."""
    env = os.environ.get
    http_port = int(http_port if http_port is not None else env("WEB_HTTP_ALT_PORT") or 0)
    https_port = int(https_port if https_port is not None else env("WEB_HTTPS_PORT") or 0)
    cert = cert or env("WEB_TLS_CERT") or "/certs/fullchain.pem"
    key = key or env("WEB_TLS_KEY") or "/certs/privkey.pem"
    up = []
    https_up = False
    if https_port:
        try:
            ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            ctx.load_cert_chain(cert, key)
            _serve(_TLSServer((host, https_port), handler, ctx))
            threading.Thread(target=_watch, args=(ctx, cert, key, log, reload_every_s),
                             daemon=True).start()
            up.append("https:%d" % https_port)
            https_up = True
        except (OSError, ssl.SSLError) as exc:
            log("not serving HTTPS on :%d (%s); the main port is unaffected" % (https_port, exc))
    if http_port:
        redirect = https_up and (env("WEB_HTTP_ALT_REDIRECT") or "").lower() in ("1", "true", "yes")
        try:
            srv = ThreadingHTTPServer((host, http_port),
                                      _redirect_handler(https_port) if redirect else handler)
            srv.daemon_threads = True
            _serve(srv)
            up.append(("http:%d->https" if redirect else "http:%d") % http_port)
        except OSError as exc:
            log("not serving HTTP on :%d (%s); the main port is unaffected" % (http_port, exc))
    if up:
        log("also serving on " + ", ".join(up))
    return up
