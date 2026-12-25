"""Exercise the real MinIO client with an isolated, in-memory HTTP test double."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from pydantic import HttpUrl

from app.core.config import settings
from app.providers import object_storage as storage


@pytest.fixture
def objects(monkeypatch):
    contents = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, data=b"", mime="application/xml"):
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Type", mime)
            self.send_header("ETag", '"synthetic"')
            self.end_headers()
            if data:
                self.wfile.write(data)

        def do_HEAD(self):
            self.reply(200)

        def do_GET(self):
            if "location" in self.path:
                self.reply(200, b"<LocationConstraint>us-east-1</LocationConstraint>")
            elif self.path in contents:
                data, mime, _ = contents[self.path]
                self.reply(200, data, mime)
            else:
                self.reply(
                    404,
                    b"<Error><Code>NoSuchKey</Code><Message>missing</Message></Error>",
                )

        def do_PUT(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            contents[self.path] = (
                data,
                self.headers["Content-Type"],
                self.headers["X-Amz-Meta-Sha256"],
            )
            self.reply(200)

        def do_DELETE(self):
            contents.pop(self.path, None)
            self.reply(204)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(
            settings,
            "document_s3_endpoint_url",
            HttpUrl(f"http://127.0.0.1:{server.server_port}"),
        )
        monkeypatch.setattr(settings, "MINIO_ROOT_USER", "synthetic")
        monkeypatch.setattr(settings, "MINIO_ROOT_PASSWORD", "synthetic-password")
        monkeypatch.setattr(settings, "document_s3_bucket", "test-bucket")
        storage.close_storage()
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield contents
        finally:
            storage.close_storage()
            server.shutdown()
            worker.join()
