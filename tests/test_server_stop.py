import os
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import urlsplit
from urllib.request import urlopen


@unittest.skipUnless(os.name == "posix", "Проверка сигналов POSIX")
class ServerStopTests(unittest.TestCase):
    def test_signals_stop_server_and_release_port(self):
        for stop_signal in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=stop_signal), tempfile.TemporaryDirectory() as directory:
                with subprocess.Popen(
                    [sys.executable, "-I", "-m", "industry_web", "--project-dir", directory,
                     "--port", "0", "--no-browser"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as process:
                    try:
                        with selectors.DefaultSelector() as ready:
                            ready.register(process.stdout, selectors.EVENT_READ)
                            self.assertTrue(ready.select(10), "Сервер не напечатал адрес")
                        url = process.stdout.readline().strip()
                        port = urlsplit(url).port
                        self.assertIsNotNone(port)
                        with urlopen(url, timeout=5) as response:
                            self.assertEqual(response.status, 200)
                        process.send_signal(stop_signal)
                        _, report = process.communicate(timeout=10)
                        self.assertEqual(process.returncode, 0, report)
                        self.assertIn("Сервер остановлен.", report)
                        with socket.socket() as listener:
                            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                            listener.bind(("127.0.0.1", port))
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.communicate()
