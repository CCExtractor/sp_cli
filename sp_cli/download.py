"""Stream a file from a signed storage URL to disk, hashing it on the way.

The API never serves sample bytes itself: it hands out a short-lived signed URL
to the storage bucket (see ``/samples/{id}/download``). This module fetches that
URL. It deliberately does **not** go through :class:`sp_cli.client.ApiClient`:
that client attaches the bearer token to every request, and a signed URL points
at a third-party host that has no business seeing the platform credential.
"""

import hashlib
import os
import tempfile
from typing import Any, Dict, Optional

import requests  # type: ignore[import-untyped]

from sp_cli.client import ApiError
from sp_cli.progress import Spinner

#: Bytes read per chunk. Large enough that hashing, not syscalls, dominates.
_CHUNK_SIZE = 1024 * 1024


class ChecksumMismatch(Exception):
    """Raised when a downloaded file does not hash to the value the API reported."""

    def __init__(self, expected: str, actual: str) -> None:
        """
        Record both digests so the caller can report them.

        :param expected: The SHA-256 the platform has on record.
        :type expected: str
        :param actual: The SHA-256 of the bytes actually received.
        :type actual: str
        """
        super().__init__(f'SHA-256 mismatch: expected {expected}, got {actual}')
        self.expected = expected
        self.actual = actual


def download_to(url: str, destination: str, expected_sha256: Optional[str] = None,
                timeout: int = 30, show_progress: bool = True) -> Dict[str, Any]:
    """
    Download ``url`` into ``destination``, verifying it when a digest is known.

    The bytes go to a temporary file beside the destination and are moved into
    place only once complete and verified, so an interrupted or corrupt transfer
    never leaves a file that looks like a finished sample.

    :param url: Signed storage URL, fetched without any platform credential.
    :type url: str
    :param destination: Final file path.
    :type destination: str
    :param expected_sha256: Hex digest the file must match, or ``None`` to skip.
    :type expected_sha256: Optional[str]
    :param timeout: Connect/read timeout in seconds (per read, not total).
    :type timeout: int
    :param show_progress: Whether to draw a byte counter on stderr.
    :type show_progress: bool
    :raises ApiError: when storage cannot be reached or refuses the request.
    :raises ChecksumMismatch: when the received bytes do not match.
    :return: ``{bytes, sha256}`` for the file written.
    :rtype: Dict[str, Any]
    """
    directory = os.path.dirname(os.path.abspath(destination))
    digest = hashlib.sha256()
    received = 0
    fd, partial = tempfile.mkstemp(prefix='.sp-download-', suffix='.part', dir=directory)
    try:
        with os.fdopen(fd, 'wb') as handle:
            try:
                response = requests.get(url, stream=True, timeout=timeout)
            except requests.RequestException as exc:
                raise ApiError('connection_error', f'Could not reach storage: {exc}')
            with response:
                if response.status_code >= 400:
                    # Not the API's error envelope: storage answers in its own
                    # format. An expired signature is a 400 or 403 here.
                    raise ApiError(
                        'download_failed',
                        f'Storage refused the download with HTTP {response.status_code}; '
                        'the signed URL may have expired, so run the command again.',
                        None, {'http_status': response.status_code})
                total = _content_length(response)
                label = os.path.basename(destination)
                with Spinner(_progress_label(label, 0, total), enabled=show_progress) as spinner:
                    try:
                        for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
                            if not chunk:
                                continue
                            handle.write(chunk)
                            digest.update(chunk)
                            received += len(chunk)
                            spinner.label = _progress_label(label, received, total)
                    except requests.RequestException as exc:
                        raise ApiError('connection_error',
                                       f'Download interrupted after {received} bytes: {exc}')

        actual = digest.hexdigest()
        if expected_sha256 is not None and actual != expected_sha256.lower():
            raise ChecksumMismatch(expected_sha256, actual)
        # mkstemp creates the file 0600; give it the mode any other new file gets.
        os.chmod(partial, 0o666 & ~_umask())
        os.replace(partial, destination)
    except BaseException:
        if os.path.exists(partial):
            os.remove(partial)
        raise

    return {'bytes': received, 'sha256': actual}


def _umask() -> int:
    """
    Read the process umask, which can only be done by setting it.

    :return: The current umask.
    :rtype: int
    """
    current = os.umask(0)
    os.umask(current)
    return current


def _content_length(response: Any) -> Optional[int]:
    """
    Read the advertised size, if the server sent a usable one.

    :param response: The streaming response.
    :type response: Any
    :return: The size in bytes, or ``None`` when absent or malformed.
    :rtype: Optional[int]
    """
    headers = getattr(response, 'headers', None) or {}
    value = headers.get('Content-Length')
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _progress_label(name: str, received: int, total: Optional[int]) -> str:
    """
    Format the progress line shown beside the spinner.

    :param name: File being written.
    :type name: str
    :param received: Bytes written so far.
    :type received: int
    :param total: Expected size, when known.
    :type total: Optional[int]
    :return: e.g. ``abc.ts 12.0/340.5 MiB``.
    :rtype: str
    """
    mib = 1024 * 1024
    if total:
        return f'{name} {received / mib:.1f}/{total / mib:.1f} MiB'
    return f'{name} {received / mib:.1f} MiB'
