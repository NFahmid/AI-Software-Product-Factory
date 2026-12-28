"""The preview gateway: forwards TCP from 0.0.0.0:8080 to TARGET_HOST:TARGET_PORT, nothing else.

It runs in the factory's own container (see the Dockerfile next to it): no mounts, read-only,
no capabilities. The host publishes its port on 127.0.0.1 only. It knows no protocol, keeps no
state and never connects anywhere but the one target given at start.

Every ``STAT_INTERVAL`` seconds it prints ``STAT <epoch> <connections so far> <open now>``, which
the factory reads from the container log to tell whether anybody is still using the page.
"""

import os
import socket
import socketserver
import threading
import time

LISTEN_PORT = 8080
STAT_INTERVAL = 10
CONNECT_TIMEOUT = 10

TARGET = (os.environ["TARGET_HOST"], int(os.environ["TARGET_PORT"]))
_lock = threading.Lock()
_total = 0
_open = 0


def _pipe(source, sink):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            sink.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (source, sink):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Forward(socketserver.BaseRequestHandler):
    def handle(self):
        global _total, _open
        client = self.request
        with _lock:
            _total += 1
            _open += 1
        try:
            try:
                upstream = socket.create_connection(TARGET, timeout=CONNECT_TIMEOUT)
            except OSError:
                return
            upstream.settimeout(None)
            threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
            _pipe(upstream, client)
            upstream.close()
        finally:
            with _lock:
                _open -= 1


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


def _stats():
    while True:
        with _lock:
            line = f"STAT {int(time.time())} {_total} {_open}"
        print(line, flush=True)
        time.sleep(STAT_INTERVAL)


def main():
    threading.Thread(target=_stats, daemon=True).start()
    with Server(("0.0.0.0", LISTEN_PORT), Forward) as server:
        server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
