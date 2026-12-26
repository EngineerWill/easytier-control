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

    def do_GET(self):
        upstream = http.client.HTTPConnection("127.0.0.1", 11211, timeout=3)
        try:
            upstream.request("GET", "/")
            resp = upstream.getresponse()
            page = resp.read()
            self.send_response(resp.status)
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        except OSError:
            self.send_error(503)
        finally:
            upstream.close()


ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.minimum_version = ssl.TLSVersion.TLSv1_2
ctx.load_cert_chain("site.crt", "site.key")
ctx.load_verify_locations("ca.crt")
ctx.verify_mode = ssl.CERT_REQUIRED
with LabServer(("10.100.0.1", 443), Relay) as server:
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
