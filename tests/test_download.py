"""Tests for ``sp sample download``, mocking the API client and storage."""

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from click.testing import CliRunner

from sp_cli.client import ApiError
from sp_cli.constants import EXIT_CHECKSUM_MISMATCH
from sp_cli.main import cli
from tests import SESSION_SANDBOX  # noqa: F401

CONTENT = b'\x47\x40\x11\x10' * 50000
SHA = hashlib.sha256(CONTENT).hexdigest()
FILENAME = f'{SHA}.ts'
SIGNED_URL = 'https://storage.googleapis.com/bucket/TestFiles/x.ts?X-Goog-Signature=abc'


class _FakeResponse:
    """Just enough of ``requests.Response`` for a streamed download."""

    def __init__(self, body=CONTENT, status_code=200):
        self.status_code = status_code
        self.headers = {'Content-Length': str(len(body))}
        self._body = body

    def iter_content(self, chunk_size=1):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start:start + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _api(located=None, sha=SHA):
    """Build a fake ``ApiClient.get`` answering the sample and download paths."""
    envelope = located if located is not None else {
        'sample_id': 188, 'filename': FILENAME, 'download_url': SIGNED_URL, 'storage_status': 'ok'}

    def get(path, params=None):
        if path == '/samples/188':
            return {'sample_id': 188, 'sha': sha, 'filename': FILENAME}
        if path.endswith('/download'):
            return envelope
        raise AssertionError(f'unexpected path {path}')
    return get


class SampleDownloadTests(unittest.TestCase):
    """Exercise ``sp sample download`` end to end with storage mocked."""

    def setUp(self):
        """Create a runner and a scratch destination directory."""
        self.runner = CliRunner()
        self.dir = tempfile.mkdtemp(prefix='sp-download-')
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _leftovers(self):
        return [name for name in os.listdir(self.dir) if name.endswith('.part')]

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_downloads_and_verifies(self, mock_get, mock_storage):
        """The file lands under its platform name and is reported as verified."""
        mock_get.side_effect = _api()
        mock_storage.return_value = _FakeResponse()

        result = self.runner.invoke(cli, ['--token', 't', 'sample', 'download', '188', '--dest', self.dir])

        self.assertEqual(result.exit_code, 0, result.output)
        path = os.path.join(self.dir, FILENAME)
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), CONTENT)
        payload = json.loads(result.output)
        self.assertEqual(payload['path'], os.path.abspath(path))
        self.assertEqual(payload['sha256'], SHA)
        self.assertEqual(payload['bytes'], len(CONTENT))
        self.assertTrue(payload['verified'])
        self.assertEqual(payload['file'], 'sample')
        self.assertEqual(self._leftovers(), [])

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions')
    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_file_gets_ordinary_permissions(self, mock_get, mock_storage):
        """The temporary file's 0600 does not survive onto the finished sample."""
        mock_get.side_effect = _api()
        mock_storage.return_value = _FakeResponse()
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)

        self.runner.invoke(cli, ['sample', 'download', '188', '--dest', self.dir])

        mode = os.stat(os.path.join(self.dir, FILENAME)).st_mode & 0o777
        self.assertEqual(mode, 0o644)

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_storage_never_sees_the_token(self, mock_get, mock_storage):
        """The signed URL is fetched bare: the bearer token stays with the API."""
        mock_get.side_effect = _api()
        mock_storage.return_value = _FakeResponse()

        self.runner.invoke(cli, ['--token', 'secret', 'sample', 'download', '188', '--dest', self.dir])

        args, kwargs = mock_storage.call_args
        self.assertEqual(args, (SIGNED_URL,))
        self.assertNotIn('headers', kwargs)
        self.assertTrue(kwargs['stream'])

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_checksum_mismatch_fails_and_leaves_nothing(self, mock_get, mock_storage):
        """Corrupt bytes exit 11 with both digests and no file on disk."""
        mock_get.side_effect = _api()
        mock_storage.return_value = _FakeResponse(body=CONTENT[:-1] + b'\x00')

        result = self.runner.invoke(cli, ['sample', 'download', '188', '--dest', self.dir])

        self.assertEqual(result.exit_code, EXIT_CHECKSUM_MISMATCH)
        error = json.loads(result.stderr)['error']
        self.assertEqual(error['code'], 'checksum_mismatch')
        self.assertEqual(error['details']['expected'], SHA)
        self.assertEqual(os.listdir(self.dir), [])

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_expired_url_is_reported_and_cleaned_up(self, mock_get, mock_storage):
        """A storage refusal is a download_failed error, not a traceback."""
        mock_get.side_effect = _api()
        mock_storage.return_value = _FakeResponse(body=b'<Error/>', status_code=403)

        result = self.runner.invoke(cli, ['sample', 'download', '188', '--dest', self.dir])

        self.assertEqual(result.exit_code, 1)
        error = json.loads(result.stderr)['error']
        self.assertEqual(error['code'], 'download_failed')
        self.assertEqual(error['details'], {'http_status': 403})
        self.assertEqual(os.listdir(self.dir), [])

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_local_only_copy_is_not_downloadable(self, mock_get, mock_storage):
        """A null download_url exits 4 without touching storage."""
        mock_get.side_effect = _api(located={
            'sample_id': 188, 'filename': FILENAME, 'download_url': None,
            'storage_status': 'degraded'})

        result = self.runner.invoke(cli, ['sample', 'download', '188', '--dest', self.dir])

        self.assertEqual(result.exit_code, 4)
        self.assertEqual(json.loads(result.stderr)['error']['code'], 'not_downloadable')
        mock_storage.assert_not_called()

    @mock.patch('sp_cli.client.ApiClient.get')
    def test_api_error_propagates_exit_code(self, mock_get):
        """A missing sample exits 4 like every other not-found."""
        mock_get.side_effect = ApiError('not_found', 'Sample 188 not found.', 404)

        result = self.runner.invoke(cli, ['sample', 'download', '188', '--dest', self.dir])

        self.assertEqual(result.exit_code, 4)

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_refuses_to_overwrite_without_force(self, mock_get, mock_storage):
        """An existing file is a conflict (exit 8) unless --force is given."""
        mock_get.side_effect = _api()
        mock_storage.return_value = _FakeResponse()
        path = os.path.join(self.dir, FILENAME)
        with open(path, 'wb') as handle:
            handle.write(b'old')

        refused = self.runner.invoke(cli, ['sample', 'download', '188', '--dest', self.dir])
        self.assertEqual(refused.exit_code, 8)
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), b'old')

        forced = self.runner.invoke(cli, ['sample', 'download', '188', '--dest', self.dir, '--force'])
        self.assertEqual(forced.exit_code, 0, forced.output)
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), CONTENT)

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_dest_may_name_the_file(self, mock_get, mock_storage):
        """A --dest that is not a directory is the file path to write."""
        mock_get.side_effect = _api()
        mock_storage.return_value = _FakeResponse()
        target = os.path.join(self.dir, 'mine.ts')

        result = self.runner.invoke(cli, ['sample', 'download', '188', '--dest', target])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(os.path.isfile(target))

    @mock.patch('sp_cli.client.ApiClient.get')
    def test_missing_dest_directory_is_a_usage_error(self, mock_get):
        """A --dest inside a directory that does not exist exits 2."""
        mock_get.side_effect = _api()
        missing = os.path.join(self.dir, 'nope', 'file.ts')

        result = self.runner.invoke(cli, ['sample', 'download', '188', '--dest', missing])

        self.assertEqual(result.exit_code, 2)

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_server_filename_cannot_escape_dest(self, mock_get, mock_storage):
        """A filename with path components is reduced to its basename."""
        mock_get.side_effect = _api(located={
            'sample_id': 188, 'filename': '../../evil.ts', 'download_url': SIGNED_URL,
            'storage_status': 'ok'})
        mock_storage.return_value = _FakeResponse()

        result = self.runner.invoke(cli, ['sample', 'download', '188', '--dest', self.dir])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(os.listdir(self.dir), ['evil.ts'])

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_media_info_is_unverified(self, mock_get, mock_storage):
        """--media-info hits its own route and reports verified=false."""
        mock_get.return_value = {'sample_id': 188, 'filename': f'{SHA}.xml',
                                 'download_url': SIGNED_URL, 'storage_status': 'ok'}
        mock_storage.return_value = _FakeResponse(body=b'<MediaInfo/>')

        result = self.runner.invoke(cli, ['sample', 'download', '188', '--media-info', '--dest', self.dir])

        self.assertEqual(result.exit_code, 0, result.output)
        mock_get.assert_called_once_with('/samples/188/media-info/download')
        payload = json.loads(result.output)
        self.assertEqual(payload['file'], 'media_info')
        self.assertFalse(payload['verified'])

    @mock.patch('sp_cli.download.requests.get')
    @mock.patch('sp_cli.client.ApiClient.get')
    def test_extra_file(self, mock_get, mock_storage):
        """--extra-file targets the accompanying file's download route."""
        mock_get.return_value = {'sample_id': 188, 'filename': 'extra.srt',
                                 'download_url': SIGNED_URL, 'storage_status': 'ok'}
        mock_storage.return_value = _FakeResponse(body=b'1\n')

        result = self.runner.invoke(cli, ['sample', 'download', '188', '--extra-file', '7',
                                          '--dest', self.dir])

        self.assertEqual(result.exit_code, 0, result.output)
        mock_get.assert_called_once_with('/samples/188/extra-files/7/download')
        self.assertEqual(json.loads(result.output)['extra_file_id'], 7)

    def test_media_info_and_extra_file_are_exclusive(self):
        """Asking for both is a usage error."""
        result = self.runner.invoke(cli, ['sample', 'download', '188', '--media-info',
                                          '--extra-file', '7'])

        self.assertEqual(result.exit_code, 2)


if __name__ == '__main__':
    unittest.main()
