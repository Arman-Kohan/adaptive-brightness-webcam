"""Release discovery and safe, in-place updates for the packaged app."""
from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request
import urllib.request

from release_version import APP_VERSION

REPOSITORY = "Arman-Kohan/adaptive-brightness-webcam"
RELEASES_API_URL = (
    f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
)
LATEST_RELEASE_PAGE_URL = f"https://github.com/{REPOSITORY}/releases/latest"
EXECUTABLE_ASSET_NAME = "AdaptiveBrightnessWebcam.exe"
CHECKSUM_ASSET_NAME = "SHA256SUMS.txt"
MAX_DOWNLOAD_BYTES = 250 * 1024 * 1024
DOWNLOAD_CHUNK_SIZE = 64 * 1024
SINGLE_INSTANCE_MUTEX = r"Local\ArmanKohan.AdaptiveBrightnessWebcam"
SINGLE_INSTANCE_WINDOW_EVENT = (
    r"Local\ArmanKohan.AdaptiveBrightnessWebcam.ShowWindow"
)
ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258


class UpdateError(RuntimeError):
    """An update could not be checked, verified, or started safely."""


@dataclass(frozen=True)
class ReleaseUpdate:
    version: str
    release_url: str
    executable_url: str
    executable_size: int | None
    sha256: str | None
    checksum_url: str | None


_SINGLE_INSTANCE_HANDLE = None


def _version_tuple(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(value).strip())
    if not match:
        raise UpdateError(f"Unsupported version format: {value!r}")
    return tuple(int(part) for part in match.groups())


def _trusted_release_url(value: object) -> str:
    if not isinstance(value, str):
        raise UpdateError("The release is missing a download URL.")
    parsed = urlparse(value)
    trusted_hosts = {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
    if parsed.scheme != "https" or parsed.hostname not in trusted_hosts:
        raise UpdateError("The release contains an untrusted download URL.")
    return value


def _request(url: str, timeout: float) -> Request:
    return Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"AdaptiveBrightnessWebcam/{APP_VERSION}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )


def _release_from_latest_page(current: tuple[int, int, int], opener=None):
    open_url = opener or urllib.request.urlopen
    request = Request(
        LATEST_RELEASE_PAGE_URL,
        headers={
            "Accept": "text/html",
            "User-Agent": f"AdaptiveBrightnessWebcam/{APP_VERSION}",
        },
    )
    try:
        with open_url(request, timeout=8) as response:
            latest_url = response.geturl()
    except Exception as exc:
        raise UpdateError(f"Could not open the GitHub releases page: {exc}") from exc

    parsed = urlparse(latest_url)
    tag_prefix = f"/{REPOSITORY}/releases/tag/"
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or not parsed.path.startswith(tag_prefix)
    ):
        raise UpdateError("GitHub did not redirect to a recognized release tag.")

    tag = parsed.path[len(tag_prefix):]
    if not re.fullmatch(r"v?\d+\.\d+\.\d+", tag):
        raise UpdateError("The latest GitHub release has an unsupported version.")
    version = tag.removeprefix("v")
    if _version_tuple(version) <= current:
        return None

    release_path = f"https://github.com/{REPOSITORY}/releases/download/{tag}"
    return ReleaseUpdate(
        version=version,
        release_url=_trusted_release_url(
            f"https://github.com/{REPOSITORY}/releases/tag/{tag}"
        ),
        executable_url=_trusted_release_url(
            f"{release_path}/{EXECUTABLE_ASSET_NAME}"
        ),
        executable_size=None,
        sha256=None,
        checksum_url=_trusted_release_url(
            f"{release_path}/{CHECKSUM_ASSET_NAME}"
        ),
    )


def _read_url(
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    opener=None,
) -> bytes:
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(_request(url, timeout), timeout=timeout) as response:
            content = response.read(max_bytes + 1)
    except Exception as exc:
        raise UpdateError(f"Could not download update data: {exc}") from exc
    if len(content) > max_bytes:
        raise UpdateError("The update response is larger than expected.")
    return content


def fetch_latest_release(
    current_version: str = APP_VERSION,
    *,
    opener=None,
) -> ReleaseUpdate | None:
    """Return the latest stable release if it is newer than this app."""
    current = _version_tuple(current_version)
    try:
        payload = json.loads(
            _read_url(
                RELEASES_API_URL,
                timeout=8,
                max_bytes=1024 * 1024,
                opener=opener,
            )
        )
    except (UpdateError, UnicodeDecodeError, json.JSONDecodeError) as api_error:
        try:
            return _release_from_latest_page(current, opener)
        except UpdateError as page_error:
            raise UpdateError(
                f"GitHub's API check failed ({api_error}); its releases page "
                f"could not provide a fallback ({page_error})."
            ) from page_error
    if not isinstance(payload, dict):
        raise UpdateError("GitHub returned an invalid release record.")
    if payload.get("draft") or payload.get("prerelease"):
        return None

    tag = payload.get("tag_name")
    version = str(tag or "").removeprefix("v")
    if _version_tuple(version) <= current:
        return None

    assets = payload.get("assets")
    if not isinstance(assets, list):
        raise UpdateError("The release does not contain downloadable assets.")
    executable = next(
        (
            asset for asset in assets
            if isinstance(asset, dict)
            and asset.get("name") == EXECUTABLE_ASSET_NAME
        ),
        None,
    )
    if executable is None:
        raise UpdateError("The release does not include the Windows executable.")

    executable_url = _trusted_release_url(
        executable.get("browser_download_url")
    )
    try:
        executable_size = int(executable.get("size"))
    except (TypeError, ValueError) as exc:
        raise UpdateError("The release executable has no valid size.") from exc
    if not 0 < executable_size <= MAX_DOWNLOAD_BYTES:
        raise UpdateError("The release executable has an unsafe file size.")

    digest = executable.get("digest")
    sha256 = None
    if isinstance(digest, str):
        match = re.fullmatch(r"sha256:([0-9a-fA-F]{64})", digest)
        if match:
            sha256 = match.group(1).lower()

    checksum = next(
        (
            asset for asset in assets
            if isinstance(asset, dict)
            and asset.get("name") == CHECKSUM_ASSET_NAME
        ),
        None,
    )
    checksum_url = None
    if checksum is not None:
        checksum_url = _trusted_release_url(
            checksum.get("browser_download_url")
        )
    if sha256 is None and checksum_url is None:
        raise UpdateError("The release has no SHA-256 checksum to verify.")

    return ReleaseUpdate(
        version=version,
        release_url=_trusted_release_url(payload.get("html_url")),
        executable_url=executable_url,
        executable_size=executable_size,
        sha256=sha256,
        checksum_url=checksum_url,
    )


def _checksum_from_manifest(release: ReleaseUpdate, opener=None) -> str:
    if release.sha256 is not None:
        return release.sha256
    if release.checksum_url is None:
        raise UpdateError("The release has no SHA-256 checksum to verify.")

    try:
        manifest = _read_url(
            release.checksum_url,
            timeout=15,
            max_bytes=64 * 1024,
            opener=opener,
        ).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UpdateError("The release checksum file is not valid UTF-8.") from exc

    for line in manifest.splitlines():
        match = re.fullmatch(r"\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*", line)
        if match and Path(match.group(2)).name == EXECUTABLE_ASSET_NAME:
            return match.group(1).lower()
    raise UpdateError("The release checksum file does not cover the executable.")


def download_verified_update(
    release: ReleaseUpdate,
    target_executable: str | Path,
    *,
    opener=None,
) -> Path:
    """Download to the app directory and verify size and SHA-256 before use."""
    expected_digest = _checksum_from_manifest(release, opener)
    target = Path(target_executable)
    if not target.parent.is_dir():
        raise UpdateError("The application folder is unavailable for updating.")
    if (
        release.executable_size is not None
        and not 0 < release.executable_size <= MAX_DOWNLOAD_BYTES
    ):
        raise UpdateError("The release executable has an unsafe file size.")
    url = _trusted_release_url(release.executable_url)

    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=".adaptive-brightness-update-",
            suffix=".exe",
            dir=target.parent,
        )
    except OSError as exc:
        raise UpdateError(f"Could not create a temporary update file: {exc}") from exc

    temp_path = Path(temp_name)
    digest = hashlib.sha256()
    size = 0
    open_url = opener or urllib.request.urlopen
    try:
        with os.fdopen(fd, "wb") as destination:
            with open_url(_request(url, 30), timeout=30) as response:
                while True:
                    chunk = response.read(DOWNLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    size += len(chunk)
                    if (
                        size > MAX_DOWNLOAD_BYTES
                        or (
                            release.executable_size is not None
                            and size > release.executable_size
                        )
                    ):
                        raise UpdateError("The downloaded executable is larger than expected.")
                    digest.update(chunk)
                    destination.write(chunk)
        if size == 0 or (
            release.executable_size is not None
            and size != release.executable_size
        ):
            raise UpdateError("The downloaded executable has an unexpected size.")
        if not hmac.compare_digest(digest.hexdigest(), expected_digest):
            raise UpdateError("The downloaded executable failed SHA-256 verification.")
        return temp_path
    except UpdateError:
        temp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        temp_path.unlink(missing_ok=True)
        raise UpdateError(f"Could not download the update: {exc}") from exc


def launch_update_helper(
    target_executable: str | Path,
    downloaded_executable: str | Path,
    process_id: int,
    *,
    parent_process_id: int = 0,
    autostart: bool = False,
    popen=None,
) -> None:
    """Start PowerShell to replace the running executable after it exits."""
    if os.name != "nt":
        raise UpdateError("In-place updates are supported only on Windows.")
    target = Path(target_executable).resolve()
    downloaded = Path(downloaded_executable).resolve()
    if not target.is_file() or not downloaded.is_file():
        raise UpdateError("The application or downloaded update file is missing.")
    if target.parent != downloaded.parent:
        raise UpdateError("The update must be downloaded to the application folder.")

    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if not powershell:
        raise UpdateError("Windows PowerShell could not be found.")

    script = r"""
param([int]$WaitForPid, [int]$WaitForParentPid, [string]$TargetPath, [string]$UpdatePath, [string]$AutoStart)
$ErrorActionPreference = 'Stop'
$backupPath = "$TargetPath.previous"
try {
    $deadline = (Get-Date).AddSeconds(120)
while (
    (Get-Process -Id $WaitForPid -ErrorAction SilentlyContinue) -or
    ($WaitForParentPid -gt 0 -and (Get-Process -Id $WaitForParentPid -ErrorAction SilentlyContinue))
) {
        if ((Get-Date) -ge $deadline) { throw 'The app did not close in time.' }
        Start-Sleep -Milliseconds 250
    }
    if (-not (Test-Path -LiteralPath $UpdatePath)) { throw 'The downloaded update is missing.' }
    if (Test-Path -LiteralPath $backupPath) { Remove-Item -LiteralPath $backupPath -Force }
    Move-Item -LiteralPath $TargetPath -Destination $backupPath
    try {
        Move-Item -LiteralPath $UpdatePath -Destination $TargetPath
        if ($AutoStart -eq '1') {
            Start-Process -FilePath $TargetPath -ArgumentList '--autostart'
        } else {
            Start-Process -FilePath $TargetPath
        }
    } catch {
        if (Test-Path -LiteralPath $TargetPath) {
            $failedPath = "$TargetPath.failed-$([guid]::NewGuid().ToString('N'))"
            Move-Item -LiteralPath $TargetPath -Destination $failedPath
        }
        if (Test-Path -LiteralPath $backupPath) {
            Move-Item -LiteralPath $backupPath -Destination $TargetPath -Force
        }
        throw
    }
} catch {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show(
            "The update could not be installed: $($_.Exception.Message)",
            'Adaptive Brightness Webcam',
            'OK',
            'Error'
        ) | Out-Null
    } catch {}
} finally {
    Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue
}
"""
    try:
        fd, script_name = tempfile.mkstemp(
            prefix="adaptive-brightness-update-",
            suffix=".ps1",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as script_file:
            script_file.write(script)
    except OSError as exc:
        raise UpdateError(f"Could not create the update helper: {exc}") from exc

    command = [
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        script_name,
        str(process_id),
        str(parent_process_id),
        str(target),
        str(downloaded),
        "1" if autostart else "0",
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        (popen or subprocess.Popen)(
            command,
            close_fds=True,
            creationflags=flags,
        )
    except OSError as exc:
        Path(script_name).unlink(missing_ok=True)
        raise UpdateError(f"Could not start the update helper: {exc}") from exc


def acquire_single_instance(kernel32=None) -> bool:
    """Acquire a Windows mutex so only one app process can run per session."""
    global _SINGLE_INSTANCE_HANDLE
    if os.name != "nt" and kernel32 is None:
        return True

    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_bool,
            ctypes.c_wchar_p,
        ]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool

    handle = kernel32.CreateMutexW(None, True, SINGLE_INSTANCE_MUTEX)
    if not handle:
        raise OSError(ctypes.get_last_error(), "Could not create application mutex.")
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False

    _SINGLE_INSTANCE_HANDLE = handle
    return True


def create_single_instance_window_event(kernel32=None):
    """Create the event used to reveal an existing background instance."""
    if os.name != "nt" and kernel32 is None:
        return None
    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_bool,
        ctypes.c_bool,
        ctypes.c_wchar_p,
    ]
    kernel32.CreateEventW.restype = ctypes.c_void_p
    handle = kernel32.CreateEventW(
        None,
        False,
        False,
        SINGLE_INSTANCE_WINDOW_EVENT,
    )
    if not handle:
        raise OSError(ctypes.get_last_error(), "Could not create window request event.")
    return handle


def request_existing_instance_window(kernel32=None) -> bool:
    """Ask the running instance to show its window, if it supports the request."""
    if os.name != "nt" and kernel32 is None:
        return False
    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.OpenEventW.argtypes = [
        ctypes.c_ulong,
        ctypes.c_bool,
        ctypes.c_wchar_p,
    ]
    kernel32.OpenEventW.restype = ctypes.c_void_p
    kernel32.SetEvent.argtypes = [ctypes.c_void_p]
    kernel32.SetEvent.restype = ctypes.c_bool
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool

    handle = kernel32.OpenEventW(
        EVENT_MODIFY_STATE,
        False,
        SINGLE_INSTANCE_WINDOW_EVENT,
    )
    if not handle:
        return False
    try:
        return bool(kernel32.SetEvent(handle))
    finally:
        kernel32.CloseHandle(handle)


def single_instance_window_requested(handle, kernel32=None) -> bool:
    """Check the event without blocking the UI thread."""
    if handle is None:
        return False
    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.WaitForSingleObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
    ]
    kernel32.WaitForSingleObject.restype = ctypes.c_ulong
    result = kernel32.WaitForSingleObject(handle, 0)
    if result == WAIT_OBJECT_0:
        return True
    if result == WAIT_TIMEOUT:
        return False
    raise OSError(ctypes.get_last_error(), "Could not check window request event.")
