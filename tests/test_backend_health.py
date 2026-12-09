import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

from run_project import ProjectRequestHandler


class BackendHealthTests(unittest.TestCase):
    def test_health_endpoint_reports_ready_service(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ProjectRequestHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with urlopen(
                f"http://127.0.0.1:{server.server_port}/api/health",
                timeout=2,
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(
                    response.read(),
                    b'{"status": "ok", "service": "pick-and-place-api"}',
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
