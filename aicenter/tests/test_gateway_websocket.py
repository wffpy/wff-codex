import socket
import tempfile
import threading
import unittest
from pathlib import Path

from aicenter.gateway import Gateway
from aicenter.remote import RemoteManager
from aicenter.storage import Registry
from aicenter.supervisor import Supervisor


class GatewayWebSocketTests(unittest.TestCase):
    def test_upgrade_responds_with_http_11(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = Registry(root / "registry.db")
            gateway = Gateway(root, registry, Supervisor(registry, root, "unused"), RemoteManager(registry, {}), root)
            server = gateway.serve("127.0.0.1", 0)
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            connection = socket.create_connection(("127.0.0.1", server.server_port), timeout=2)
            connection.settimeout(2)

            try:
                host = f"127.0.0.1:{server.server_port}"
                request = (
                    "GET /api/v1/events/ws HTTP/1.1\r\n"
                    f"Host: {host}\r\n"
                    "Connection: Upgrade\r\n"
                    "Upgrade: websocket\r\n"
                    "Sec-WebSocket-Version: 13\r\n"
                    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
                )
                connection.sendall(request.encode("ascii"))
                response = b""
                while b"\r\n\r\n" not in response:
                    response += connection.recv(4096)
                status_line = response.split(b"\r\n", 1)[0]
                self.assertIn(status_line, {b"HTTP/1.1 101 Switching Protocols", b"HTTP/1.1 401 Unauthorized"})
            finally:
                connection.close()
                server.shutdown()
                server.server_close()
                worker.join()
                registry.db.close()


if __name__ == "__main__":
    unittest.main()
