"""Real-browser acceptance tests for action-triggered download capture."""

import base64
import os
import threading
import time
import uuid
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
import requests

pytestmark = pytest.mark.integration

BINARY_PAYLOAD = bytes((i * 37 + 11) % 256 for i in range(2048))
POST_PAYLOAD = bytes((i * 19 + 7) % 256 for i in range(1024))
PAUSED_PAYLOAD = bytes((i * 13 + 3) % 256 for i in range(1536))
BLOB_PAYLOAD = bytes(range(256))
PNG_PAYLOAD = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

PAGE_HTML = b"""<!doctype html>
<html><body style="padding: 200px">
<a id="direct" href="/attachment?filename=click.bin">download</a>
<button id="delayed" onclick="setTimeout(function(){ window.location.href='/attachment?filename=delayed.bin'; }, 1200)">delayed</button>
<script>
function blobDownload() {
  const bytes = new Uint8Array(256);
  for (let i = 0; i < bytes.length; i++) { bytes[i] = i; }
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([bytes], {type: 'application/octet-stream'}));
  a.download = 'blob.bin';
  a.click();
}
</script>
<button id="blob" onclick="blobDownload()">blob</button>
</body></html>"""


class DownloadFixtureHandler(BaseHTTPRequestHandler):
    counts: Counter[str] = Counter()
    post_bodies: list[bytes] = []
    state_lock = threading.Lock()

    def log_message(self, fmt, *args):
        return

    @classmethod
    def reset(cls):
        with cls.state_lock:
            cls.counts.clear()
            cls.post_bodies.clear()

    @classmethod
    def count(cls, path: str) -> int:
        with cls.state_lock:
            return cls.counts[path]

    def _count(self, key: str) -> None:
        with self.state_lock:
            self.counts[key] += 1

    @staticmethod
    def _filename(query: str, default: str) -> str:
        filename = parse_qs(query).get("filename", [default])[0]
        if not filename.replace(".", "").replace("-", "").replace("_", "").isalnum():
            return default
        return filename

    def _send_bytes(self, payload: bytes, content_type: str, filename: str | None = None, pause_after: int = 0):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if pause_after:
            self.wfile.write(payload[:pause_after])
            self.wfile.flush()
            time.sleep(1.2)
            self.wfile.write(payload[pause_after:])
        else:
            self.wfile.write(payload)

    def do_GET(self):
        parsed = urlparse(self.path)
        self._count(f"GET {parsed.path}")
        if parsed.path == "/page":
            self._send_bytes(PAGE_HTML, "text/html")
        elif parsed.path == "/attachment":
            self._send_bytes(BINARY_PAYLOAD, "application/octet-stream", self._filename(parsed.query, "attachment.bin"))
        elif parsed.path == "/paused":
            self._send_bytes(PAUSED_PAYLOAD, "application/octet-stream", "paused.bin", pause_after=128)
        elif parsed.path == "/inline-image":
            self._send_bytes(PNG_PAYLOAD, "image/png")
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        self._count(f"POST {parsed.path}")
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        with self.state_lock:
            self.post_bodies.append(body)
        if parsed.path == "/post-attachment":
            self._send_bytes(POST_PAYLOAD, "application/octet-stream", "post.bin")
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def download_fixture():
    DownloadFixtureHandler.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), DownloadFixtureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture(scope="module")
def api_url():
    return os.environ.get("FLARESOLVERR_URL", "http://localhost:8191")


def api(api_url: str, payload: dict, timeout: int = 30) -> dict:
    response = requests.post(f"{api_url}/v1", json=payload, timeout=timeout)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok", body.get("message")
    return body


def solution_file(body: dict) -> bytes:
    solution = body["solution"]
    assert "status" in solution
    assert solution["status"] is None
    assert solution["downloadFilename"]
    assert solution["headers"]["Content-Length"] is not None
    if solution["isBinary"]:
        return base64.b64decode(solution["response"])
    return solution["response"].encode("utf-8")


def assert_download(body: dict, filename: str, payload: bytes):
    solution = body["solution"]
    assert solution["downloadFilename"] == filename
    assert solution_file(body) == payload
    assert solution["headers"]["Content-Length"] == str(len(payload))


def navigate_session_page(api_url: str, session_id: str, page_url: str):
    api(
        api_url,
        {
            "cmd": "sessions.cdp",
            "session": session_id,
            "cdp": {"cmd": "Page.navigate", "params": {"url": page_url}},
        },
    )
    for _ in range(50):
        body = api(
            api_url,
            {
                "cmd": "sessions.eval",
                "session": session_id,
                "script": "return document.readyState === 'complete' && !!document.getElementById('direct')",
            },
        )
        if body["solution"].get("evalResult") is True:
            time.sleep(0.5)
            return
        time.sleep(0.1)
    raise AssertionError("fixture page did not load in session")


@pytest.fixture(scope="module")
def download_session(api_url):
    session_id = f"download-test-{uuid.uuid4().hex[:8]}"
    api(api_url, {"cmd": "sessions.create", "session": session_id}, timeout=60)
    yield session_id
    try:
        requests.post(f"{api_url}/v1", json={"cmd": "sessions.destroy", "session": session_id}, timeout=20)
    except requests.RequestException:
        pass


def test_request_get_direct_attachment(api_url, download_fixture):
    before = DownloadFixtureHandler.count("GET /attachment")
    body = api(
        api_url,
        {
            "cmd": "request.get",
            "url": f"{download_fixture}/attachment?filename=direct.bin",
            "download": True,
            "maxTimeout": 15000,
        },
    )
    assert_download(body, "direct.bin", BINARY_PAYLOAD)
    assert DownloadFixtureHandler.count("GET /attachment") == before + 1


def test_request_post_form_attachment_is_not_replayed(api_url, download_fixture):
    before = DownloadFixtureHandler.count("POST /post-attachment")
    body = api(
        api_url,
        {
            "cmd": "request.post",
            "url": f"{download_fixture}/post-attachment",
            "postData": "alpha=beta",
            "download": True,
            "maxTimeout": 15000,
        },
    )
    assert_download(body, "post.bin", POST_PAYLOAD)
    assert DownloadFixtureHandler.count("POST /post-attachment") == before + 1
    assert DownloadFixtureHandler.post_bodies[-1] == b"alpha=beta"


def test_request_get_action_click_download(api_url, download_fixture):
    body = api(
        api_url,
        {
            "cmd": "request.get",
            "url": f"{download_fixture}/page",
            "download": True,
            "actions": [{"type": "click", "selector": "//a[@id='direct']"}],
            "maxTimeout": 15000,
        },
    )
    assert_download(body, "click.bin", BINARY_PAYLOAD)


def test_request_get_delayed_javascript_download(api_url, download_fixture):
    body = api(
        api_url,
        {
            "cmd": "request.get",
            "url": f"{download_fixture}/page",
            "download": True,
            "actions": [
                {"type": "click", "selector": "//button[@id='delayed']"},
                {"type": "wait", "seconds": 2},
            ],
            "maxTimeout": 15000,
        },
    )
    assert_download(body, "delayed.bin", BINARY_PAYLOAD)


def test_request_get_blob_download(api_url, download_fixture):
    body = api(
        api_url,
        {
            "cmd": "request.get",
            "url": f"{download_fixture}/page",
            "download": True,
            "actions": [{"type": "click", "selector": "//button[@id='blob']"}],
            "maxTimeout": 15000,
        },
    )
    assert_download(body, "blob.bin", BLOB_PAYLOAD)


def test_paused_stream_is_not_read_partially(api_url, download_fixture):
    started = time.monotonic()
    body = api(
        api_url,
        {
            "cmd": "request.get",
            "url": f"{download_fixture}/paused",
            "download": True,
            "maxTimeout": 15000,
        },
        timeout=30,
    )
    assert_download(body, "paused.bin", PAUSED_PAYLOAD)
    assert time.monotonic() - started >= 1.0


def test_inline_binary_url_uses_legacy_download_path(api_url, download_fixture):
    body = api(
        api_url,
        {
            "cmd": "request.get",
            "url": f"{download_fixture}/inline-image",
            "download": True,
            "maxTimeout": 15000,
        },
    )
    solution = body["solution"]
    assert "downloadFilename" not in solution
    assert solution["isBinary"] is True
    assert base64.b64decode(solution["response"]) == PNG_PAYLOAD


def test_sessions_click_download_and_network_queue(api_url, download_fixture, download_session):
    navigate_session_page(api_url, download_session, f"{download_fixture}/page")
    body = api(
        api_url,
        {
            "cmd": "sessions.click",
            "session": download_session,
            "selector": "//a[@id='direct']",
            "download": True,
            "maxTimeout": 10000,
        },
    )
    assert_download(body, "click.bin", BINARY_PAYLOAD)
    assert body["solution"]["url"].startswith(f"{download_fixture}/page")

    network = api(api_url, {"cmd": "sessions.network", "session": download_session})
    assert isinstance(network["solution"].get("networkLogs"), list)


def test_sessions_action_delayed_download(api_url, download_fixture, download_session):
    navigate_session_page(api_url, download_session, f"{download_fixture}/page")
    body = api(
        api_url,
        {
            "cmd": "sessions.action",
            "session": download_session,
            "download": True,
            "maxTimeout": 10000,
            "actions": [
                {"type": "click", "selector": "//button[@id='delayed']"},
                {"type": "wait", "seconds": 2},
            ],
        },
    )
    assert_download(body, "delayed.bin", BINARY_PAYLOAD)


def test_consecutive_session_commands_do_not_return_stale_file(api_url, download_fixture, download_session):
    navigate_session_page(api_url, download_session, f"{download_fixture}/page")
    first = api(
        api_url,
        {
            "cmd": "sessions.action",
            "session": download_session,
            "download": True,
            "maxTimeout": 10000,
            "actions": [{"type": "click", "selector": "//a[@id='direct']"}],
        },
    )
    assert_download(first, "click.bin", BINARY_PAYLOAD)

    navigate_session_page(api_url, download_session, f"{download_fixture}/page")
    second = api(
        api_url,
        {
            "cmd": "sessions.action",
            "session": download_session,
            "download": True,
            "maxTimeout": 10000,
            "actions": [{"type": "click", "selector": "//button[@id='blob']"}],
        },
    )
    assert_download(second, "blob.bin", BLOB_PAYLOAD)
    assert second["solution"]["downloadFilename"] != first["solution"]["downloadFilename"]
