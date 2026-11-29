"""Exercise the real Python 3.9 process/loop, not only an in-loop app fixture."""
import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path


class CliTests(unittest.TestCase):
    def test_public_cloud_starts_without_viewer_token_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token = root / "publisher.token"
            token.write_text("publisher-" + "p" * 30)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen(
                [sys.executable, "-m", "ktv_sync", "--cloud", "--public-view", "--port", str(port),
                 "--base-path", "/ktv", "--public-origin", "https://ktv.test", "--publish-token-file", str(token),
                 "--data-dir", str(root / "data")],
                cwd=str(Path(__file__).resolve().parent.parent), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                info = None
                request = urllib.request.Request("http://127.0.0.1:%d/ktv/api/info" % port, headers={"Host": "ktv.test"})
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(request, timeout=1) as response:
                            info = json.load(response)
                        break
                    except urllib.error.URLError:
                        time.sleep(0.05)
                self.assertIsNotNone(info, "public cloud CLI failed to start")
                self.assertFalse(info["authRequired"])
                self.assertTrue(info["authenticated"])
                request = urllib.request.Request("http://127.0.0.1:%d/ktv/api/state" % port, headers={"Host": "ktv.test"})
                with urllib.request.urlopen(request, timeout=1) as response:
                    self.assertTrue(json.load(response)["songControl"]["autoNext"]["enabled"])
            finally:
                process.terminate()
                try:
                    process.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()

    def test_google_required_without_client_id_is_closed_for_controls_but_keeps_viewing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token = root / "publisher.token"
            token.write_text("publisher-" + "p" * 30)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen(
                [sys.executable, "-m", "ktv_sync", "--cloud", "--public-view", "--require-google-login",
                 "--port", str(port), "--base-path", "/ktv", "--public-origin", "https://ktv.test",
                 "--publish-token-file", str(token), "--data-dir", str(root / "data")],
                cwd=str(Path(__file__).resolve().parent.parent), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                def call(path, data=None):
                    request = urllib.request.Request("http://127.0.0.1:%d/ktv" % port + path,
                                                     headers={"Host": "ktv.test"}, data=data)
                    return urllib.request.urlopen(request, timeout=1)
                deadline = time.monotonic() + 5
                account = None
                while time.monotonic() < deadline:
                    try:
                        with call("/api/account") as response:
                            account = json.load(response)
                        break
                    except urllib.error.URLError:
                        time.sleep(.05)
                self.assertIsNotNone(account)
                self.assertTrue(account["required"])
                self.assertFalse(account["configured"])
                self.assertIsNone(account["user"])
                with call("/api/state") as response:
                    self.assertEqual(response.status, 200)
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    call("/api/songs/search", b'{"query":"test"}')
                self.assertEqual(caught.exception.code, 401)
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    call("/api/auth/google/challenge", b'{}')
                self.assertEqual(caught.exception.code, 503)
            finally:
                process.terminate()
                try:
                    process.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()

    def test_cli_keeps_polling_after_startup_on_python39(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_adb = root / "adb"
            fake_adb.write_text("#!/bin/sh\nprintf 'List of devices attached\\n'\n", encoding="utf-8")
            fake_adb.chmod(0o755)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen(
                [sys.executable, "-m", "ktv_sync", "--adb", str(fake_adb), "--port", str(port), "--data-dir", str(root / "data")],
                cwd=str(Path(__file__).resolve().parent.parent), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                url = "http://127.0.0.1:%d/api/state" % port
                def get_state():
                    with urllib.request.urlopen(url, timeout=1) as response:
                        return json.load(response)
                deadline = time.monotonic() + 5
                first = None
                while time.monotonic() < deadline:
                    try:
                        first = get_state()
                        if first["seq"]:
                            break
                    except urllib.error.URLError:
                        pass
                    time.sleep(0.05)
                self.assertIsNotNone(first, "CLI failed to start")
                time.sleep(1.3)
                second = get_state()
                self.assertGreater(second["seq"], first["seq"], second)
                self.assertNotIn("采样任务异常", second["connection"]["message"])
                self.assertFalse(second["songControl"]["autoNext"]["enabled"])
            finally:
                process.terminate()
                try:
                    process.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()


if __name__ == "__main__":
    unittest.main()
