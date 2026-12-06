#!/usr/bin/env python3
"""The Assistant's MCP server process inside its container: relays the CLI's
stdio JSON-RPC lines to the bot's per-run tools socket (assistant_tools.py)
and the answers back. Standard library only — the sandbox image installs it
as `archbot-tools`; on the host this file runs with `python -I`.
No credential: the socket, mounted for that one run, is the whole grant.

Usage: archbot-tools <socket path>"""

import socket
import sys
import threading


def main(path: str) -> None:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(path)

    def up() -> None:
        for line in sys.stdin.buffer:
            sock.sendall(line)
        sock.shutdown(socket.SHUT_WR)

    threading.Thread(target=up, daemon=True).start()
    for line in sock.makefile("rb"):
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    main(sys.argv[1])
