"""Local test reverse proxy. Not deployable. Serves only the lab control IP."""

import http.client
import http.server
import os
import socketserver
import ssl


class LabServer(http.server.ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.socket.getsockname()


if os.getppid() != 1 or os.getuid() != 0:
    raise SystemExit("Start through run-linux.sh only.")


class Relay(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def forward(self):
        # Only the embedded homepage and the lab REST paths go to this host.
        if self.path != "/" and not self.path.startswith("/api/v1/"):
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= 65536:
            self.send_error(413)
            return
        headers = {
            key: self.headers[key] for key in ("Cookie", "Content-Type") if key in self.headers
        }
        upstream = http.client.HTTPConnection("127.0.0.1", 11211, timeout=8)
        try:
            upstream.request(
                self.command,
                self.path,
                body=self.rfile.read(length) if length else None,
                headers=headers,
            )
            resp = upstream.getresponse()
            page = resp.read()
            self.send_response(resp.status)
            for name, value in resp.getheaders():
                if name.lower() in ("set-cookie", "content-type"):
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        except OSError:
            self.send_error(503)
        finally:
            upstream.close()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = forward


ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.minimum_version = ssl.TLSVersion.TLSv1_2
ctx.load_cert_chain("site.crt", "site.key")
ctx.load_verify_locations("ca.crt")
ctx.verify_mode = ssl.CERT_REQUIRED
with LabServer(("10.100.0.1", 443), Relay) as server:
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
