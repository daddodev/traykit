"""A stand-in for `traykit._macos_helper` that a test drives over TCP.

Run as `python fake_macos_helper.py <port>`. It connects to 127.0.0.1:<port>
and forwards each line it reads on stdin there. It runs the commands it
receives, one JSON object per line: `{"stdout": line}`, `{"stderr": line}`,
`{"exit": code}` and `{"ignore_eof": true}`. EOF on stdin ends it, as it ends
the real helper, unless it got `ignore_eof`.
"""

import json
import os
import socket
import sys
import threading


def main() -> None:
    connection = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
    ignore_eof = threading.Event()

    def forward_stdin() -> None:
        for line in sys.stdin.buffer:
            connection.sendall(line)
        connection.shutdown(socket.SHUT_WR)
        if not ignore_eof.is_set():
            os._exit(0)

    threading.Thread(target=forward_stdin, daemon=True).start()
    for line in connection.makefile("rb"):
        command: dict[str, object] = json.loads(line)
        if isinstance(text := command.get("stdout"), str):
            sys.stdout.buffer.write(text.encode() + b"\n")
            sys.stdout.buffer.flush()
        elif isinstance(text := command.get("stderr"), str):
            sys.stderr.buffer.write(text.encode() + b"\n")
            sys.stderr.buffer.flush()
        elif isinstance(code := command.get("exit"), int):
            os._exit(code)
        elif command.get("ignore_eof"):
            ignore_eof.set()
    # The test hung up. Wait for EOF on stdin, or to be killed.
    threading.Event().wait()


if __name__ == "__main__":
    main()
