"""Tests for the MCP server that exposes the read-only commands as tools."""

import asyncio
import json
import subprocess
import sys
import unittest
from unittest import mock

import pytest

pytest.importorskip('mcp')

from mcp import Client  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from sp_cli import mcp_server  # noqa: E402
from sp_cli.main import cli  # noqa: E402

#: Every command a tool may run. A tool that reached for anything else -- a
#: write such as `run create` or `admin pause` -- would fail this test.
_READ_COMMANDS = {
    ('investigate',), ('run', 'report'), ('run', 'compare'), ('run', 'show'), ('run', 'summary'),
    ('run', 'failures'), ('run', 'results'), ('run', 'result'), ('run', 'diff'), ('run', 'errors'),
    ('run', 'error-summary'), ('run', 'infra-errors'), ('run', 'logs'), ('run', 'artifacts'),
    ('run', 'progress'), ('run', 'config'), ('run', 'ls'), ('queue',), ('sample', 'show'),
    ('sample', 'history'), ('sample', 'ls'), ('regression', 'show'), ('regression', 'ls'),
    ('health',), ('auth', 'whoami'),
}


def _completed(stdout='', stderr='', returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class TestFlags(unittest.TestCase):
    """Keyword options become the flags the commands expect."""

    def test_skips_unset_and_false(self):
        """None and False produce nothing; True is a bare flag."""
        self.assertEqual(mcp_server._flags(a=None, b=False, with_history=True), ['--with-history'])

    def test_underscores_become_dashes_and_lists_repeat(self):
        """`created_after` is `--created-after`; a list repeats its flag."""
        self.assertEqual(mcp_server._flags(created_after='2026-01-01', against=[1, 2]),
                         ['--created-after', '2026-01-01', '--against', '1', '--against', '2'])


class TestRunSp(unittest.TestCase):
    """The child process is run as JSON and its failures reach the agent."""

    @mock.patch('sp_cli.mcp_server.subprocess.run')
    def test_returns_parsed_json_and_forces_json_output(self, mock_run):
        """Stdout is decoded, and `-o json` is always passed."""
        mock_run.return_value = _completed(stdout='{"run_id": 9418}')
        self.assertEqual(mcp_server.run_sp(['run', 'show', '9418'], env={'X': '1'}), {'run_id': 9418})

        argv = mock_run.call_args.args[0]
        self.assertEqual(argv[:3], [sys.executable, '-m', 'sp_cli'])
        self.assertEqual(argv[3:6], ['--output', 'json', '--no-color'])
        self.assertEqual(argv[-3:], ['run', 'show', '9418'])
        self.assertEqual(mock_run.call_args.kwargs['env'], {'X': '1'})

    @mock.patch('sp_cli.mcp_server.subprocess.run')
    def test_nonzero_exit_carries_the_error_envelope(self, mock_run):
        """A 404 reaches the agent as its exit code and the API's message."""
        mock_run.return_value = _completed(stderr='{"code": "not_found"}', returncode=4)
        with self.assertRaises(ToolError) as caught:
            mcp_server.run_sp(['run', 'show', '1'])
        self.assertIn('exited 4', str(caught.exception))
        self.assertIn('not_found', str(caught.exception))

    @mock.patch('sp_cli.mcp_server.subprocess.run')
    def test_timeout_is_reported(self, mock_run):
        """A hung command is stopped and said so."""
        mock_run.side_effect = subprocess.TimeoutExpired(cmd='sp', timeout=1)
        with self.assertRaises(ToolError):
            mcp_server.run_sp(['investigate', '1'])

    @mock.patch('sp_cli.mcp_server.subprocess.run')
    def test_non_json_output_is_an_error(self, mock_run):
        """Text where JSON was expected is not passed off as a result."""
        mock_run.return_value = _completed(stdout='not json')
        with self.assertRaises(ToolError):
            mcp_server.run_sp(['health'])


class TestServer(unittest.TestCase):
    """The server, driven by a real MCP client in-process."""

    def _session(self, coroutine):
        return asyncio.run(coroutine)

    def test_every_tool_is_read_only(self):
        """All tools are annotated read-only, so clients need not confirm each call."""
        async def go():
            async with Client(mcp_server.build_server()) as client:
                return (await client.list_tools()).tools

        tools = self._session(go())
        self.assertGreaterEqual(len(tools), 20)
        for tool in tools:
            self.assertTrue(tool.annotations.read_only_hint, tool.name)

    @mock.patch('sp_cli.mcp_server.subprocess.run')
    def test_every_tool_runs_only_a_read_command(self, mock_run):
        """Calling each tool with its required arguments runs a read command, never a write."""
        mock_run.return_value = _completed(stdout='{}')

        async def go():
            async with Client(mcp_server.build_server()) as client:
                for tool in (await client.list_tools()).tools:
                    required = tool.input_schema.get('required', [])
                    result = await client.call_tool(tool.name, {name: 1 for name in required})
                    self.assertFalse(result.is_error, (tool.name, result.content))

        self._session(go())
        self.assertEqual(mock_run.call_count, len(_READ_COMMANDS))
        for call in mock_run.call_args_list:
            args = call.args[0][6:]
            self.assertTrue(tuple(args[:1]) in _READ_COMMANDS or tuple(args[:2]) in _READ_COMMANDS, args)

    @mock.patch('sp_cli.mcp_server.subprocess.run')
    def test_tool_call_maps_arguments_to_flags(self, mock_run):
        """`run_report` passes its references and branch through as flags."""
        mock_run.return_value = _completed(stdout=json.dumps({'verdict': {'failing': 0}}))

        async def go():
            async with Client(mcp_server.build_server()) as client:
                return await client.call_tool('run_report', {'run_id': 9418, 'against': [9400]})

        result = self._session(go())
        self.assertFalse(result.is_error)
        self.assertIn('"failing": 0', result.content[0].text)
        argv = mock_run.call_args.args[0]
        self.assertEqual(argv[6:], ['run', 'report', '9418', '--against', '9400',
                                    '--branch', 'master', '--scan', '25'])

    @mock.patch('sp_cli.mcp_server.subprocess.run')
    def test_command_failure_is_a_tool_error(self, mock_run):
        """A failing command comes back as an error result, not a crash."""
        mock_run.return_value = _completed(stderr='{"code": "unauthorized"}', returncode=6)

        async def go():
            async with Client(mcp_server.build_server()) as client:
                return await client.call_tool('run_show', {'run_id': 1})

        result = self._session(go())
        self.assertTrue(result.is_error)
        self.assertIn('unauthorized', result.content[0].text)


class TestMcpCommand(unittest.TestCase):
    """`sp mcp` hands the resolved host and token to the tools' commands."""

    @mock.patch('sp_cli.mcp_server.serve_stdio')
    def test_passes_base_url_and_token_through_the_environment(self, mock_serve):
        """`sp --base-url X --token T mcp` serves with X and T in the environment, not argv."""
        from click.testing import CliRunner
        result = CliRunner().invoke(cli, ['--base-url', 'http://x/api/v1', '--token', 'spci_t', 'mcp'])

        self.assertEqual(result.exit_code, 0, result.output)
        env = mock_serve.call_args.args[0]
        self.assertEqual(env['SP_BASE_URL'], 'http://x/api/v1')
        self.assertEqual(env['SP_API_TOKEN'], 'spci_t')


class TestBearerToken(unittest.TestCase):
    """The token is read from the request's Authorization header, and only a bearer token."""

    def test_reads_bearer_token_case_insensitively(self):
        """Header name and scheme are matched without regard to case."""
        self.assertEqual(mcp_server.bearer_token({'authorization': 'bearer spci_abcdefgh'}), 'spci_abcdefgh')
        self.assertEqual(mcp_server.bearer_token({'Authorization': 'Bearer spci_abcdefgh'}), 'spci_abcdefgh')

    def test_missing_header_is_no_token(self):
        """No header, or no headers at all (stdio), means no token."""
        self.assertIsNone(mcp_server.bearer_token({}))
        self.assertIsNone(mcp_server.bearer_token(None))

    def test_rejects_other_schemes_and_odd_tokens(self):
        """Basic auth, or a token with spaces or control characters, is refused."""
        for value in ('Basic dXNlcjpwYXNz', 'Bearer', 'Bearer a b c d e f g h', 'Bearer spci_\nabcdefgh'):
            with self.assertRaises(ToolError, msg=value):
                mcp_server.bearer_token({'authorization': value})


class TestHostedEnv(unittest.TestCase):
    """A hosted server never acts with a credential of its own."""

    def test_drops_the_host_token_and_hides_the_saved_session(self):
        """SP_API_TOKEN is removed and the saved-session lookup points at an empty directory."""
        env = mcp_server.hosted_env({'SP_API_TOKEN': 'spci_host', 'SP_BASE_URL': 'http://x', 'HOME': '/home/me'})
        self.assertNotIn('SP_API_TOKEN', env)
        self.assertEqual(env['SP_BASE_URL'], 'http://x')
        self.assertEqual(env['HOME'], mcp_server._NO_SAVED_SESSION)
        self.assertEqual(env['XDG_CONFIG_HOME'], mcp_server._NO_SAVED_SESSION)


class TestHttpServer(unittest.TestCase):
    """The HTTP app, driven over real HTTP requests in-process."""

    def _post(self, client, method, params, token=None, request_id=1):
        headers = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json',
                   'MCP-Protocol-Version': '2025-06-18'}
        if token:
            headers['Authorization'] = f'Bearer {token}'
        body = {'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params}
        return client.post('/mcp', json=body, headers=headers)

    def _call(self, mock_run, token):
        from starlette.testclient import TestClient
        mock_run.return_value = _completed(stdout='{"run_id": 1}')
        app = mcp_server.http_app(env={'SP_API_TOKEN': 'spci_host', 'SP_BASE_URL': 'http://x'})
        with TestClient(app, base_url='http://127.0.0.1:8000') as client:
            init = {'protocolVersion': '2025-06-18', 'capabilities': {},
                    'clientInfo': {'name': 'test', 'version': '0'}}
            self.assertEqual(self._post(client, 'initialize', init).status_code, 200)
            return self._post(client, 'tools/call', {'name': 'run_show', 'arguments': {'run_id': 1}},
                              token=token, request_id=2)

    @mock.patch('sp_cli.mcp_server.subprocess.run')
    def test_each_request_uses_its_own_token(self, mock_run):
        """The command runs with the caller's token, not the host's."""
        response = self._call(mock_run, 'spci_caller1')

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('"isError":true', response.text.replace(' ', ''))
        env = mock_run.call_args.kwargs['env']
        self.assertEqual(env['SP_API_TOKEN'], 'spci_caller1')
        self.assertEqual(env['SP_BASE_URL'], 'http://x')

    @mock.patch('sp_cli.mcp_server.subprocess.run')
    def test_no_token_never_falls_back_to_the_host(self, mock_run):
        """Without a header the command runs with no token at all."""
        self._call(mock_run, None)

        env = mock_run.call_args.kwargs['env']
        self.assertNotIn('SP_API_TOKEN', env)
        self.assertEqual(env['HOME'], mcp_server._NO_SAVED_SESSION)
