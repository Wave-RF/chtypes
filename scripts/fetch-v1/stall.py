#!/usr/bin/env python3
"""A loopback registry that never finishes an answer, in every way the time limit
of the installed-build revocation check has to hold against
(docs/guides/fetch-v1.md, "Build-level revocation"). One process serves the unit
tests of all four bindings, so each of them is asked the same thing.

It prints one line, `LISTENING <json>`, and serves until it is stopped or its
standard input closes. The JSON maps each way to the bases a check is given:

- `two-bases`: both take the request and answer nothing;
- `two-addresses`: one base, `localhost`, whose IPv6 and IPv4 addresses both leave
  a connection attempt unanswered. Left out where that cannot be made (a host
  without `::1`, or a system that answers past a full accept queue);
- `redirects`: every answer is a redirect to the next, each just inside the limit;
- `slow-head`, `slow-body`: an answer sent a byte at a time, never complete.
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time

REPOSITORY = "/chtypes/v2"
# How long one redirect takes, and the pause between two bytes. The tests set a
# limit of one second for the whole check.
HOP_S = 0.9
BYTE_S = 0.1
# Long enough that a check that waits for the end is far past its limit.
ANSWER_FOR_S = 6.0


def serve(way: str) -> str:
    listener = socket.create_server(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{listener.getsockname()[1]}"

    def answer(conn: socket.socket) -> None:
        with conn:
            request = conn.recv(65536)
            if not request:
                return  # a connection opened and closed unused
            until = time.monotonic() + ANSWER_FOR_S
            if way == "redirects":
                time.sleep(HOP_S)
                path = request.split(b" ")[1].decode("ascii", "replace").split("?")[0]
                conn.sendall(
                    f"HTTP/1.1 307 Temporary Redirect\r\nLocation: {origin}{path}x\r\n"
                    "Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
                )
                return
            if way == "slow-head":
                conn.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            if way == "slow-body":
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/vnd.oci.image.index.v1+json\r\n"
                    b"Content-Length: 1000\r\n\r\n"
                )
            while time.monotonic() < until:
                time.sleep(BYTE_S)
                if way.startswith("slow-"):
                    conn.sendall(b" " if way == "slow-body" else b"x")

    def quietly(conn: socket.socket) -> None:
        try:
            answer(conn)
        except OSError:
            pass  # the client went away, which is what the tests want of it

    def accept() -> None:
        while True:
            conn, _ = listener.accept()
            threading.Thread(target=quietly, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return origin + REPOSITORY


def unanswered(family: int, host: str, port: int, held: list[socket.socket]) -> int | None:
    """A listener on `host` whose accept queue is full, so that the next connection
    attempt gets no answer: its port, or None where that cannot be made."""
    try:
        listener = socket.socket(family, socket.SOCK_STREAM)
        held.append(listener)
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        listener.bind((host, port))
        listener.listen(0)
    except OSError:
        return None
    port = listener.getsockname()[1]
    for _ in range(16):
        client = socket.socket(family, socket.SOCK_STREAM)
        held.append(client)
        client.settimeout(0.3)
        try:
            client.connect((host, port))
        except TimeoutError:
            return port
        except OSError:
            return None
    return None


def two_addresses(held: list[socket.socket]) -> str | None:
    try:
        found = {a[4][0] for a in socket.getaddrinfo("localhost", 80, type=socket.SOCK_STREAM)}
    except OSError:
        return None
    if not {"::1", "127.0.0.1"} <= found:
        return None
    port = unanswered(socket.AF_INET, "127.0.0.1", 0, held)
    if port is None or unanswered(socket.AF_INET6, "::1", port, held) is None:
        return None
    return f"http://localhost:{port}{REPOSITORY}"


def main() -> None:
    ways = {"two-bases": [serve("nothing"), serve("nothing")]}
    for way in ("redirects", "slow-head", "slow-body"):
        ways[way] = [serve(way)]
    held: list[socket.socket] = []
    both = two_addresses(held)
    if both is not None:
        ways["two-addresses"] = [both]
    print("LISTENING " + json.dumps(ways), flush=True)
    sys.stdin.read()


if __name__ == "__main__":
    main()
