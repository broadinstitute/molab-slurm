"""Remote against a local stand-in for the notebook server: which session header each marimo gets."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from molab_slurm.remote import MARK, Remote, RemoteError

# What /api/sessions lists: newer marimo adds `session_id`, the id that survives browser reconnects.
NEW = {"s-tab1": {"filename": "nb.py", "path": "/marimo/nb.py", "session_id": "nb-stable"}}
OLD = {"s-tab1": {"filename": "nb.py", "path": "/marimo/nb.py"}}


class Marimo:
    """GET /api/sessions answers `sessions`; POST /api/kernel/execute replies {"ok": 1} over SSE, or
    `fail` = (status, body) instead. Keeps the headers of each execute request."""

    def __init__(self, sessions, fail=None):
        self.sessions, self.fail, self.executes = sessions, fail, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status, data, kind="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.answer(200, json.dumps(outer.sessions).encode())

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                outer.executes.append(dict(self.headers))
                if outer.fail:
                    return self.answer(outer.fail[0], json.dumps(outer.fail[1]).encode())
                out = json.dumps({"data": MARK + json.dumps({"ok": 1}) + "\n"})
                sse = f"event: stdout\ndata: {out}\n\nevent: done\ndata: {{\"success\": true}}\n\n"
                self.answer(200, sse.encode(), "text/event-stream")

            def log_message(self, *_):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_new_marimo_gets_the_stable_session_id():
    with Marimo(NEW) as srv:
        assert Remote(srv.url, "tok").call("x") == {"ok": 1}
    (headers,) = srv.executes
    assert headers["Marimo-Stable-Session-Id"] == "nb-stable"
    assert "Marimo-Session-Id" not in headers


def test_older_marimo_gets_the_connection_session_id():
    with Marimo(OLD) as srv:
        assert Remote(srv.url, "tok").call("x") == {"ok": 1}
    (headers,) = srv.executes
    assert headers["Marimo-Session-Id"] == "s-tab1"
    assert "Marimo-Stable-Session-Id" not in headers


TWO = {**NEW, "s-tab2": {"filename": "other.py", "path": "/marimo/other.py", "session_id": "other-stable"}}


@pytest.mark.parametrize("chosen", ["s-tab2", "other-stable"])
def test_a_chosen_session_by_either_id_gets_its_stable_id(chosen):
    with Marimo(TWO) as srv:
        Remote(srv.url, "tok", session=chosen).call("x")
    (headers,) = srv.executes
    assert headers["Marimo-Stable-Session-Id"] == "other-stable"
    assert "Marimo-Session-Id" not in headers


def test_a_chosen_session_that_is_not_listed_is_refused_with_the_choices():
    with Marimo(TWO) as srv, pytest.raises(RemoteError, match="nb-stable.*other-stable"):
        Remote(srv.url, "tok", session="gone")
    assert srv.executes == []


def test_a_refused_execute_says_why():
    fail = (404, {"detail": "Invalid stable session id: nb-stable"})  # the notebook was reopened meanwhile
    with Marimo(NEW, fail=fail) as srv, pytest.raises(RemoteError, match="404.*Invalid stable session id"):
        Remote(srv.url, "tok").call("x")


def test_a_structured_refusal_is_shown_as_json():
    fail = (422, {"detail": [{"loc": ["body", "code"], "msg": "field required"}]})
    with Marimo(NEW, fail=fail) as srv, pytest.raises(RemoteError) as err:
        Remote(srv.url, "tok").call("x")
    assert str(err.value) == 'HTTP 422 from the kernel API: [{"loc": ["body", "code"], "msg": "field required"}]'
