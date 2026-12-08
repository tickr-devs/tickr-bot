"""One request over the apps' live socket (GET /live), for tests of routes the remote port serves
only there: answered as `remote` answers plain HTTP, a response with its status and the body."""

from __future__ import annotations

import json
import socket
from dataclasses import dataclass

from websockets.sync.client import connect

from .test_remote import REMOTE

WAIT = 5.0  # seconds a request waits for its reply before the test fails


@dataclass(frozen=True)
class Reply:
    """The status of a request frame's reply, as `http.client` names it."""

    status: int


def over_live(server, method, path, token, body=None, key=None):
    """(the reply's status, its body as JSON bytes) of `method` `path` sent over a new socket."""
    sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=WAIT)
    with connect(f"ws://{REMOTE}/live", sock=sock,
                 additional_headers={"Authorization": f"Bearer {token}"},
                 open_timeout=WAIT, close_timeout=1) as ws:
        ws.send(json.dumps({"type": "request", "id": "r1", "method": method, "path": path,
                            "key": key, "body": body}))
        while True:
            frame = json.loads(ws.recv(timeout=WAIT))
            if frame["type"] == "reply" and frame["id"] == "r1":
                return Reply(frame["status"]), json.dumps(frame["body"]).encode()
