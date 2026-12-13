"""Expose a single anonymous health observation across the monitoring network."""

from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from socket import SHUT_RDWR
from threading import Timer


def interrupt(connection):
    if connection is None:
        return
    try:
        connection.shutdown(SHUT_RDWR)
    except (OSError, AttributeError):
        pass


def healthy():
    upstream = HTTPConnection('jellyfin-origin', 8096, timeout=2)
    deadline = None
    try:
        upstream.connect()
        deadline = Timer(3, interrupt, (upstream.sock,))
        deadline.start()
        upstream.request('GET', '/health', headers={'Accept-Encoding': 'identity'})
        response = upstream.getresponse()
        if response.status != 200 or response.getheader('Content-Encoding', 'identity').lower() != 'identity':
            return False
        data = response.read(65)
        return len(data) <= 64 and data.strip() == b'Healthy'
    except (HTTPException, OSError):
        return False
    finally:
        if deadline is not None:
            deadline.cancel()
        upstream.close()


class Relay(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()
        self.deadline = Timer(4, interrupt, (self.request,))
        self.deadline.start()

    def finish(self):
        self.deadline.cancel()
        super().finish()

    def do_GET(self):
        if self.path != '/health':
            self.send_error(404)
            return
        ok = healthy()
        body = b'Healthy' if ok else b'Unavailable'
        self.send_response(200 if ok else 503)
        self.send_header('Content-Type', 'text/plain')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    with HTTPServer(('0.0.0.0', 8096), Relay) as server:
        server.serve_forever()
