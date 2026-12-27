import hashlib
import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from urllib.error import HTTPError

import app_updates


class FakeResponse:
    def __init__(self, content, final_url=None):
        self.content = content
        self.offset = 0
        self.final_url = final_url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, size=-1):
        if size < 0:
            size = len(self.content) - self.offset
        content = self.content[self.offset:self.offset + size]
        self.offset += len(content)
        return content

    def geturl(self):
        return self.final_url


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.exe_url = (
            "https://github.com/Arman-Kohan/adaptive-brightness-webcam/"
            "releases/download/v1.2.0/AdaptiveBrightnessWebcam.exe"
        )
        self.release_url = (
            "https://github.com/Arman-Kohan/adaptive-brightness-webcam/releases/tag/v1.2.0"
        )
        self.exe = b"verified executable"
        self.digest = hashlib.sha256(self.exe).hexdigest()

    def fake_opener(self, responses):
        def open_url(request, timeout):
            self.assertGreater(timeout, 0)
            response = responses[request.full_url]
            if isinstance(response, Exception):
                raise response
            if hasattr(response, "__enter__"):
                return response
            return FakeResponse(response)

        return open_url

    def release_payload(self, *, version="v1.2.0", digest=None, assets=None):
        if assets is None:
            assets = [
                {
                    "name": app_updates.EXECUTABLE_ASSET_NAME,
                    "size": len(self.exe),
                    "digest": digest or f"sha256:{self.digest}",
                    "browser_download_url": self.exe_url,
                }
            ]
        return {
            "tag_name": version,
            "html_url": self.release_url,
            "draft": False,
            "prerelease": False,
            "assets": assets,
        }

    def test_release_check_finds_newer_verified_release(self):
        payload = self.release_payload()
        release = app_updates.fetch_latest_release(
            "1.1.0",
            opener=self.fake_opener(
                {app_updates.RELEASES_API_URL: json.dumps(payload).encode()}
            ),
        )
        self.assertEqual(release.version, "1.2.0")
        self.assertEqual(release.sha256, self.digest)

    def test_release_check_ignores_current_or_older_release(self):
        payload = self.release_payload(version="v1.1.0")
        release = app_updates.fetch_latest_release(
            "1.1.0",
            opener=self.fake_opener(
                {app_updates.RELEASES_API_URL: json.dumps(payload).encode()}
            ),
        )
        self.assertIsNone(release)

    def test_release_page_fallback_handles_github_api_rate_limit(self):
        tag = "v1.2.0"
        release_page = (
            f"https://github.com/{app_updates.REPOSITORY}/releases/tag/{tag}"
        )
        manifest_url = (
            f"https://github.com/{app_updates.REPOSITORY}/releases/download/"
            f"{tag}/{app_updates.CHECKSUM_ASSET_NAME}"
        )
        responses = {
            app_updates.RELEASES_API_URL: HTTPError(
                app_updates.RELEASES_API_URL,
                403,
                "rate limit exceeded",
                {},
                None,
            ),
            app_updates.LATEST_RELEASE_PAGE_URL: FakeResponse(
                b"", final_url=release_page
            ),
            manifest_url: (
                f"{self.digest}  {app_updates.EXECUTABLE_ASSET_NAME}\n"
            ).encode(),
            self.exe_url: self.exe,
        }
        opener = self.fake_opener(responses)

        release = app_updates.fetch_latest_release("1.1.0", opener=opener)
        self.assertEqual(release.version, "1.2.0")
        self.assertIsNone(release.executable_size)
        self.assertEqual(release.checksum_url, manifest_url)
        with tempfile.TemporaryDirectory() as directory:
            downloaded = app_updates.download_verified_update(
                release,
                Path(directory) / app_updates.EXECUTABLE_ASSET_NAME,
                opener=opener,
            )
            self.assertEqual(downloaded.read_bytes(), self.exe)
            downloaded.unlink()

    def test_release_without_digest_uses_checksum_manifest(self):
        manifest_url = (
            "https://github.com/Arman-Kohan/adaptive-brightness-webcam/"
            "releases/download/v1.2.0/SHA256SUMS.txt"
        )
        payload = self.release_payload(
            assets=[
                {
                    "name": app_updates.EXECUTABLE_ASSET_NAME,
                    "size": len(self.exe),
                    "browser_download_url": self.exe_url,
                },
                {
                    "name": app_updates.CHECKSUM_ASSET_NAME,
                    "browser_download_url": manifest_url,
                },
            ]
        )
        release = app_updates.fetch_latest_release(
            "1.1.0",
            opener=self.fake_opener(
                {app_updates.RELEASES_API_URL: json.dumps(payload).encode()}
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / app_updates.EXECUTABLE_ASSET_NAME
            downloaded = app_updates.download_verified_update(
                release,
                target,
                opener=self.fake_opener(
                    {
                        manifest_url: (
                            f"{self.digest}  {app_updates.EXECUTABLE_ASSET_NAME}\n"
                        ).encode(),
                        self.exe_url: self.exe,
                    }
                ),
            )
            self.assertEqual(downloaded.read_bytes(), self.exe)
            self.assertEqual(downloaded.parent, target.parent)
            downloaded.unlink()

    def test_download_rejects_checksum_mismatch_and_removes_partial_file(self):
        release = app_updates.ReleaseUpdate(
            version="1.2.0",
            release_url=self.release_url,
            executable_url=self.exe_url,
            executable_size=len(self.exe),
            sha256="0" * 64,
            checksum_url=None,
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / app_updates.EXECUTABLE_ASSET_NAME
            with self.assertRaises(app_updates.UpdateError):
                app_updates.download_verified_update(
                    release,
                    target,
                    opener=self.fake_opener({self.exe_url: self.exe}),
                )
            self.assertEqual(list(Path(directory).glob(".adaptive-brightness-update-*")), [])

    def test_release_rejects_non_github_download_urls(self):
        payload = self.release_payload()
        payload["assets"][0]["browser_download_url"] = "https://example.com/app.exe"
        with self.assertRaises(app_updates.UpdateError):
            app_updates.fetch_latest_release(
                "1.1.0",
                opener=self.fake_opener(
                    {app_updates.RELEASES_API_URL: json.dumps(payload).encode()}
                ),
            )

    def test_single_instance_mutex_detects_an_existing_process(self):
        class FakeKernel:
            closed = []

            @staticmethod
            def CreateMutexW(_security, _initial_owner, _name):
                return 123

            @staticmethod
            def GetLastError():
                return app_updates.ERROR_ALREADY_EXISTS

            @classmethod
            def CloseHandle(cls, handle):
                cls.closed.append(handle)

        with mock.patch.object(app_updates, "_SINGLE_INSTANCE_HANDLE", None):
            self.assertFalse(app_updates.acquire_single_instance(FakeKernel))
        self.assertEqual(FakeKernel.closed, [123])

    def test_second_launch_signals_the_existing_instance_and_closes_its_handle(self):
        class FakeKernel:
            calls = []

            @staticmethod
            def OpenEventW(access, inherit, name):
                FakeKernel.calls.append(("open", access, inherit, name))
                return 123

            @staticmethod
            def SetEvent(handle):
                FakeKernel.calls.append(("signal", handle))
                return True

            @staticmethod
            def CloseHandle(handle):
                FakeKernel.calls.append(("close", handle))
                return True

        self.assertTrue(app_updates.request_existing_instance_window(FakeKernel))
        self.assertEqual(
            FakeKernel.calls,
            [
                (
                    "open",
                    app_updates.EVENT_MODIFY_STATE,
                    False,
                    app_updates.SINGLE_INSTANCE_WINDOW_EVENT,
                ),
                ("signal", 123),
                ("close", 123),
            ],
        )

    def test_existing_instance_window_event_is_polled_without_blocking(self):
        class FakeKernel:
            calls = []

            @staticmethod
            def WaitForSingleObject(handle, timeout):
                FakeKernel.calls.append((handle, timeout))
                return app_updates.WAIT_OBJECT_0

        self.assertTrue(
            app_updates.single_instance_window_requested(456, FakeKernel)
        )
        self.assertEqual(FakeKernel.calls, [(456, 0)])
        self.assertFalse(app_updates.single_instance_window_requested(None))

    @unittest.skipUnless(os.name == "nt", "PowerShell update helper is Windows-only")
    def test_update_helper_waits_for_app_and_onefile_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / app_updates.EXECUTABLE_ASSET_NAME
            downloaded = Path(directory) / ".verified-update.exe"
            target.write_bytes(b"old executable")
            downloaded.write_bytes(b"verified executable")
            popen = mock.Mock()

            with mock.patch.object(
                app_updates.shutil, "which", return_value="powershell.exe"
            ):
                app_updates.launch_update_helper(
                    target,
                    downloaded,
                    123,
                    parent_process_id=456,
                    popen=popen,
                )

            command = popen.call_args.args[0]
            self.assertEqual(
                command[-5:],
                [
                    "123",
                    "456",
                    str(target.resolve()),
                    str(downloaded.resolve()),
                    "0",
                ],
            )
            helper_path = Path(command[command.index("-File") + 1])
            try:
                helper = helper_path.read_text(encoding="utf-8")
            finally:
                helper_path.unlink(missing_ok=True)
            self.assertIn("Get-Process -Id $WaitForPid", helper)
            self.assertIn("Get-Process -Id $WaitForParentPid", helper)


if __name__ == "__main__":
    unittest.main()
