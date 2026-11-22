import errno
import hashlib
import http.client
import json
import re
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, urlsplit

from .monitor import snapshot
from .storage import FactoryError

PORT = 8741
ASSETS = {'/': ('index.html', 'text/html'), '/style.css': ('style.css', 'text/css'),
          '/app.js': ('app.js', 'text/javascript')}


def store_id(store):
    return hashlib.sha256(str(store.home).encode()).hexdigest()


def local_url(port, job=None):
    return f'http://127.0.0.1:{port}/' + ('#' + job if job else '')


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        port = self.server.server_port
        if self.headers.get('Host') not in (f'127.0.0.1:{port}', f'localhost:{port}'):
            self.send_error(403)
            return
        url = urlsplit(self.path)
        if url.path in ASSETS:
            name, content_type = ASSETS[url.path]
            body = files('softwarefactory').joinpath('web', name).read_bytes()
        elif url.path == '/api/identity':
            content_type = 'application/json'
            body = json.dumps({'store': store_id(self.server.store)}).encode()
        elif url.path == '/api/watch':
            job = parse_qs(url.query).get('job', [None])[0]
            try:
                if job and not re.fullmatch('[a-f0-9]{32}', job):
                    raise FactoryError('Demande inconnue')
                data = snapshot(self.server.store, job)
            except FactoryError:
                self.send_error(404)
                return
            content_type = 'application/json'
            body = json.dumps(data, ensure_ascii=False).encode()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', content_type + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):
        pass


def listening(store, port=PORT):
    client = http.client.HTTPConnection('127.0.0.1', port, timeout=0.4)
    try:
        client.request('GET', '/api/identity')
        response = client.getresponse()
        return response.status == 200 and json.loads(response.read(250)).get('store') == store_id(store)
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return False
    finally:
        client.close()


def serve(store, job=None, port=PORT, open_browser=False):
    if job:
        store.job(job)
    if not 0 <= port <= 65535:
        raise FactoryError('Port attendu entre 0 et 65535.')
    try:
        server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE or not listening(store, port):
            raise FactoryError(f'Impossible d’ouvrir le port {port}. Essayer sfactory watch --port 0.') from exc
        url = local_url(port, job)
        print(url, flush=True)
        if open_browser:
            webbrowser.open(url)
        return
    with server:
        server.store = store
        url = local_url(server.server_port, job)
        print(url, flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
