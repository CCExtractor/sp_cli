"""
MCP server exposing the read-only ``sp`` commands as tools.

An agent that cannot open a shell -- Claude Desktop, claude.ai, an IDE chat --
can still investigate a CI failure through these tools. Each tool runs the
matching ``sp`` command in a child process with ``-o json`` and returns what it
printed, so the server holds no logic of its own: triage, classification and
the report verdict stay in the commands, and a fix there reaches both.

Only read commands are exposed. Anything that queues a run, approves a
baseline, pauses CI or edits configuration is left out on purpose, so a client
connected here cannot change the platform whatever scopes its token carries.

Requires the optional ``mcp`` extra: ``pip install 'sp-cli[mcp]'``.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Mapping, Optional

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

#: Ceiling on one command, in seconds. ``investigate --with-history`` and
#: ``run report`` make many requests; this only stops a hung call from holding
#: the client forever.
COMMAND_TIMEOUT = 300

#: Every tool only reads, so clients may run them without asking each time.
_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                             idempotent_hint=True, open_world_hint=True)

_INSTRUCTIONS = """\
Tools for investigating CI runs on the CCExtractor Sample Platform.

Start with `investigate` for a run: it returns every failure classified with a
stable code (SEGFAULT, ABORT, TIMEOUT, EXIT_CODE_MISMATCH, MISSING_OUTPUT,
OUTPUT_DIFF) and a reason. To decide whether a pull request caused its
failures, use `run_report`. Drill into one test with `run_result` and
`run_diff`. All tools are read-only.
"""

#: What a Sample Platform token can look like. Anything else in the header is
#: refused before it reaches a child process's environment.
_TOKEN_PATTERN = re.compile(r'^[A-Za-z0-9_\-.~+/=]{8,512}$')

#: Where a hosted server's child processes look for a saved login: an empty
#: directory, so a command never falls back to a session saved on the host.
_NO_SAVED_SESSION = os.path.join(tempfile.gettempdir(), 'sp-mcp-no-session')


def _flags(**options: Any) -> List[str]:
    """
    Turn keyword options into command-line flags, skipping unset ones.

    ``created_after='x'`` becomes ``--created-after x``; ``True`` becomes a bare
    flag; ``None`` and ``False`` are dropped; a list repeats the flag.

    :param options: Option names (underscored) mapped to their values.
    :type options: Any
    :return: The flags, in the order given.
    :rtype: List[str]
    """
    argv: List[str] = []
    for name, value in options.items():
        if value is None or value is False:
            continue
        flag = '--' + name.replace('_', '-')
        if value is True:
            argv.append(flag)
        elif isinstance(value, (list, tuple)):
            for item in value:
                argv += [flag, str(item)]
        else:
            argv += [flag, str(value)]
    return argv


def run_sp(args: List[str], env: Optional[Dict[str, str]] = None) -> Any:
    """
    Run one ``sp`` command as JSON and return the decoded output.

    :param args: The command and its arguments, after the global options.
    :type args: List[str]
    :param env: Environment for the child; defaults to this process's.
    :type env: Optional[Dict[str, str]]
    :raises ToolError: when the command exits non-zero or prints no JSON. The
        message carries the exit code and the API's error envelope, so the
        agent sees ``not_found`` or ``unauthorized`` rather than a bare failure.
    :return: The parsed JSON the command printed.
    :rtype: Any
    """
    argv = [sys.executable, '-m', 'sp_cli', '--output', 'json', '--no-color', *args]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT,
                              env=env if env is not None else os.environ.copy(),
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ToolError(f'`sp {" ".join(args)}` took longer than {COMMAND_TIMEOUT}s and was stopped.')

    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip() or 'no output'
        raise ToolError(f'`sp {" ".join(args)}` exited {done.returncode}: {detail}')
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise ToolError(f'`sp {" ".join(args)}` did not print JSON: {done.stdout[:500]}')


def bearer_token(headers: Optional[Mapping[str, str]]) -> Optional[str]:
    """
    Read the token from an ``Authorization: Bearer <token>`` header.

    :param headers: The HTTP request's headers, or ``None`` on stdio.
    :type headers: Optional[Mapping[str, str]]
    :raises ToolError: when the header is present but is not a usable bearer token.
    :return: The token, or ``None`` when no Authorization header was sent.
    :rtype: Optional[str]
    """
    if not headers:
        return None
    value = next((v for k, v in headers.items() if k.lower() == 'authorization'), None)
    if value is None:
        return None
    scheme, _, token = value.strip().partition(' ')
    token = token.strip()
    if scheme.lower() != 'bearer' or not _TOKEN_PATTERN.match(token):
        raise ToolError('The Authorization header must be "Bearer <your Sample Platform token>".')
    return token


def hosted_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """
    Build the environment a hosted server runs commands with: the host's, minus any credential.

    A hosted server answers many people, so it must never act with a token of
    its own. ``SP_API_TOKEN`` is dropped and the saved-session lookup is pointed
    at an empty directory; the only token a command can then use is the one the
    caller sent with that request.

    :param base: Environment to start from; defaults to this process's.
    :type base: Optional[Mapping[str, str]]
    :return: The environment, without a token.
    :rtype: Dict[str, str]
    """
    env = dict(base if base is not None else os.environ)
    env.pop('SP_API_TOKEN', None)
    os.makedirs(_NO_SAVED_SESSION, exist_ok=True)
    env['XDG_CONFIG_HOME'] = _NO_SAVED_SESSION
    env['HOME'] = _NO_SAVED_SESSION
    return env


def build_server(env: Optional[Dict[str, str]] = None, hosted: bool = False) -> MCPServer:
    """
    Build the server with every read-only tool registered.

    :param env: Environment each command runs with -- where the base URL and
        token are passed, so neither ever appears in a process listing.
    :type env: Optional[Dict[str, str]]
    :param hosted: Serve callers other than the local user. Each command then
        runs with the token from that request's Authorization header and no
        other; a request without one reaches the API unauthenticated.
    :type hosted: bool
    :return: The configured server, not yet running.
    :rtype: MCPServer
    """
    from sp_cli import __version__

    server: MCPServer = MCPServer(name='sp', title='CCExtractor Sample Platform',
                                  instructions=_INSTRUCTIONS, version=__version__)
    base_env = hosted_env(env) if hosted else env

    def sp(ctx: Context, *args: Any) -> Any:
        run_env = base_env
        if hosted:
            token = bearer_token(ctx.headers)
            run_env = dict(base_env or {})
            if token:
                run_env['SP_API_TOKEN'] = token
        return run_sp([str(arg) for arg in args], run_env)

    def tool(fn: Any) -> Any:
        return server.tool(annotations=_READ_ONLY, structured_output=False)(fn)

    # -- Start here -----------------------------------------------------------

    @tool
    def investigate(ctx: Context, run_id: int, with_history: bool = False,
                    history_depth: Optional[int] = None) -> Any:
        """
        Investigate a CI run: header, pass/fail counts, and every failure classified.

        Each failure carries a stable code (SEGFAULT, ABORT, TIMEOUT,
        EXIT_CODE_MISMATCH, MISSING_OUTPUT, OUTPUT_DIFF), a confidence and a
        plain-English reason. The best first call for any question about a run.

        :param run_id: The run (test) id.
        :param with_history: Also look up each failing sample's past results and
            label it NEW_REGRESSION, STILL_FAILING, FLAKY or NEVER_PASSED. One
            request per failure, so slower.
        :param history_depth: How many past results to consider per sample.
        """
        return sp(ctx, 'investigate', run_id, *_flags(with_history=with_history,
                                                      history_depth=history_depth))

    @tool
    def run_report(ctx: Context, run_id: int, against: Optional[List[int]] = None, branch: str = 'master',
                   scan: int = 25) -> Any:
        """
        Answer "did this change cause these failures?" for a run.

        Gives the verdict, then each failure's standing against the nearest
        earlier runs on the branch: new, changed, still failing or fixed.

        :param run_id: The run to judge, usually a pull-request run.
        :param against: Reference run ids to compare with, instead of finding them.
        :param branch: Branch whose runs serve as references.
        :param scan: How many recent runs to search for references.
        """
        return sp(ctx, 'run', 'report', run_id, *_flags(against=against, branch=branch, scan=scan))

    @tool
    def run_compare(ctx: Context, run_id: int, baseline_run_id: int, show: Optional[List[str]] = None) -> Any:
        """
        Compare a run's failures with a baseline run's: which are new, which were already failing.

        :param run_id: The run under question.
        :param baseline_run_id: The run to compare against.
        :param show: Only these buckets (e.g. new, fixed, still_failing, changed).
        """
        return sp(ctx, 'run', 'compare', run_id, baseline_run_id, *_flags(show=show))

    # -- One run ----------------------------------------------------------------

    @tool
    def run_show(ctx: Context, run_id: int) -> Any:
        """
        Show a run's header: commit, branch, repository, platform, status, timestamps.

        :param run_id: The run id.
        """
        return sp(ctx, 'run', 'show', run_id)

    @tool
    def run_summary(ctx: Context, run_id: int) -> Any:
        """
        Pass/fail counts for a run. The cheapest call.

        :param run_id: The run id.
        """
        return sp(ctx, 'run', 'summary', run_id)

    @tool
    def run_failures(ctx: Context, run_id: int) -> Any:
        """
        List a run's failing samples, unclassified.

        :param run_id: The run id.
        """
        return sp(ctx, 'run', 'failures', run_id)

    @tool
    def run_results(ctx: Context, run_id: int, status: Optional[str] = None, name: Optional[str] = None,
                    tag: Optional[str] = None, category: Optional[str] = None,
                    limit: Optional[int] = None, offset: Optional[int] = None) -> Any:
        """
        List per-sample results for a run, optionally filtered.

        :param run_id: The run id.
        :param status: pass, fail, missing_output or not_started.
        :param name: Substring of the sample name.
        :param tag: Sample tag.
        :param category: Regression-test category.
        :param limit: Page size.
        :param offset: Page offset.
        """
        return sp(ctx, 'run', 'results', run_id, *_flags(status=status, name=name, tag=tag,
                                                         category=category, limit=limit, offset=offset))

    @tool
    def run_result(ctx: Context, run_id: int, sample_id: int) -> Any:
        """
        One sample's result in a run: exit code, command, and each output.

        :param run_id: The run id.
        :param sample_id: The sample id.
        """
        return sp(ctx, 'run', 'result', run_id, sample_id)

    @tool
    def run_diff(ctx: Context, run_id: int, sample_id: int, regression_id: Optional[int] = None,
                 output_id: Optional[int] = None, context: Optional[int] = None) -> Any:
        """
        Show expected vs actual output for one sample in a run, as structured hunks.

        :param run_id: The run id.
        :param sample_id: The sample id.
        :param regression_id: Which regression test, when the sample has several.
        :param output_id: Which output file, when the test has several.
        :param context: Lines of context around each change.
        """
        return sp(ctx, 'run', 'diff', run_id, sample_id,
                  *_flags(regression=regression_id, output=output_id, context=context))

    @tool
    def run_errors(ctx: Context, run_id: int, error_type: Optional[str] = None, severity: Optional[str] = None,
                   sample_id: Optional[int] = None, limit: Optional[int] = None,
                   offset: Optional[int] = None) -> Any:
        """
        Test errors recorded for a run.

        :param run_id: The run id.
        :param error_type: exit_code_mismatch, missing_output or diff_mismatch.
        :param severity: info, warning, error or critical.
        :param sample_id: Only this sample.
        :param limit: Page size.
        :param offset: Page offset.
        """
        return sp(ctx, 'run', 'errors', run_id, *_flags(type=error_type, severity=severity,
                                                        sample=sample_id, limit=limit, offset=offset))

    @tool
    def run_error_summary(ctx: Context, run_id: int, group_by: Optional[str] = None,
                          severity: Optional[str] = None) -> Any:
        """
        Error counts for a run, grouped on the server.

        :param run_id: The run id.
        :param group_by: type, severity, sample_id or regression_id.
        :param severity: Only this severity.
        """
        return sp(ctx, 'run', 'error-summary', run_id, *_flags(group_by=group_by, severity=severity))

    @tool
    def run_infra_errors(ctx: Context, run_id: int, error_type: Optional[str] = None,
                         severity: Optional[str] = None, include_stack: bool = False) -> Any:
        """
        Infrastructure problems in a run: VM provisioning, checkout, merge, build, worker, storage.

        Use when a run failed without any test failing. Needs the system:read scope.

        :param run_id: The run id.
        :param error_type: vm_provisioning, checkout, merge, build, worker or storage.
        :param severity: Only this severity.
        :param include_stack: Include stack traces.
        """
        return sp(ctx, 'run', 'infra-errors', run_id, *_flags(type=error_type, severity=severity,
                                                              include_stack=include_stack))

    @tool
    def run_logs(ctx: Context, run_id: int, level: Optional[str] = None, source: Optional[str] = None,
                 contains: Optional[str] = None, limit: Optional[int] = None,
                 cursor: Optional[str] = None) -> Any:
        """
        One page of a run's logs. Needs the system:read scope.

        Narrow with `contains` (e.g. "error", "Git commit") rather than paging
        through everything; pass the response's next_cursor to continue.

        :param run_id: The run id.
        :param level: critical, error, warning, info or debug.
        :param source: orchestrator, worker, build, test_runner or web.
        :param contains: Only lines containing this text.
        :param limit: Page size.
        :param cursor: next_cursor from a previous page.
        """
        return sp(ctx, 'run', 'logs', run_id, *_flags(level=level, source=source, contains=contains,
                                                      limit=limit, cursor=cursor))

    @tool
    def run_artifacts(ctx: Context, run_id: int, artifact_type: Optional[str] = None) -> Any:
        """
        Files a run produced -- binary, coredump, stdout, build log, outputs -- with where each lives.

        :param run_id: The run id.
        :param artifact_type: Only this type.
        """
        return sp(ctx, 'run', 'artifacts', run_id, *_flags(type=artifact_type))

    @tool
    def run_progress(ctx: Context, run_id: int) -> Any:
        """
        Live status of a queued or running run.

        :param run_id: The run id.
        """
        return sp(ctx, 'run', 'progress', run_id)

    @tool
    def run_config(ctx: Context, run_id: int) -> Any:
        """
        Show the configuration a run was started with.

        :param run_id: The run id.
        """
        return sp(ctx, 'run', 'config', run_id)

    # -- Finding runs -------------------------------------------------------------

    @tool
    def run_ls(ctx: Context, status: Optional[str] = None, platform: Optional[str] = None,
               branch: Optional[str] = None, commit: Optional[str] = None,
               repository: Optional[str] = None, pr: Optional[int] = None,
               created_after: Optional[str] = None, created_before: Optional[str] = None,
               limit: Optional[int] = 20, offset: Optional[int] = None) -> Any:
        """
        List runs, newest first.

        :param status: queued, running or canceled.
        :param platform: linux or windows.
        :param branch: Branch name.
        :param commit: Full 40-character commit SHA.
        :param repository: Fork as owner/repo.
        :param pr: Pull request number (filtered client-side over recent runs).
        :param created_after: ISO-8601 timestamp.
        :param created_before: ISO-8601 timestamp.
        :param limit: Page size.
        :param offset: Page offset.
        """
        return sp(ctx, 'run', 'ls', *_flags(status=status, platform=platform, branch=branch,
                                            commit=commit, repository=repository, pr=pr,
                                            created_after=created_after, created_before=created_before,
                                            limit=limit, offset=offset))

    @tool
    def queue(ctx: Context, platform: Optional[str] = None, status: Optional[str] = None) -> Any:
        """
        Show what is queued or running on the platform right now.

        :param platform: linux or windows.
        :param status: queued or running.
        """
        return sp(ctx, 'queue', *_flags(platform=platform, status=status))

    # -- Samples and tests ----------------------------------------------------------

    @tool
    def sample_show(ctx: Context, sample_id: int) -> Any:
        """
        Show a media sample's record.

        :param sample_id: The sample id.
        """
        return sp(ctx, 'sample', 'show', sample_id)

    @tool
    def sample_history(ctx: Context, sample_id: int, platform: Optional[str] = None,
                       branch: Optional[str] = None, status: Optional[str] = None,
                       limit: Optional[int] = None) -> Any:
        """
        Show a sample's results across past runs -- whether it was passing before.

        :param sample_id: The sample id.
        :param platform: linux or windows.
        :param branch: Branch name.
        :param status: pass, fail, missing_output or not_started.
        :param limit: Page size.
        """
        return sp(ctx, 'sample', 'history', sample_id, *_flags(platform=platform, branch=branch,
                                                               status=status, limit=limit))

    @tool
    def sample_ls(ctx: Context, name: Optional[str] = None, tag: Optional[str] = None,
                  extension: Optional[str] = None, limit: Optional[int] = 20) -> Any:
        """
        Search the sample catalog.

        :param name: Substring of the original file name.
        :param tag: Tag.
        :param extension: File extension.
        :param limit: Page size.
        """
        return sp(ctx, 'sample', 'ls', *_flags(name=name, tag=tag, extension=extension, limit=limit))

    @tool
    def regression_show(ctx: Context, regression_test_id: int) -> Any:
        """
        Show a regression test: its sample, command, expected exit code and categories.

        :param regression_test_id: The regression test id.
        """
        return sp(ctx, 'regression', 'show', regression_test_id)

    @tool
    def regression_ls(ctx: Context, category: Optional[str] = None, tag: Optional[str] = None,
                      sample_id: Optional[int] = None, limit: Optional[int] = 20) -> Any:
        """
        List regression tests.

        :param category: Category name.
        :param tag: Tag.
        :param sample_id: Only tests on this sample.
        :param limit: Page size.
        """
        return sp(ctx, 'regression', 'ls', *_flags(category=category, tag=tag, sample_id=sample_id,
                                                   limit=limit))

    @tool
    def health(ctx: Context) -> Any:
        """Whether the platform API is up. Needs no token."""
        return sp(ctx, 'health')

    @tool
    def whoami(ctx: Context) -> Any:
        """Which account and scopes the configured token has."""
        return sp(ctx, 'auth', 'whoami')

    return server


def serve_stdio(env: Optional[Dict[str, str]] = None) -> None:
    """
    Serve over stdio until the client disconnects.

    :param env: Environment for the commands each tool runs.
    :type env: Optional[Dict[str, str]]
    """
    build_server(env).run('stdio')


def _allowed_hosts() -> Optional[List[str]]:
    """
    Read the hosts a deployment answers to from ``SP_MCP_ALLOWED_HOSTS``.

    :return: Comma-separated entries as a list, or ``None`` when unset.
    :rtype: Optional[List[str]]
    """
    raw = os.environ.get('SP_MCP_ALLOWED_HOSTS', '').strip()
    return [host.strip() for host in raw.split(',') if host.strip()] or None


def http_app(env: Optional[Dict[str, str]] = None, host: str = '127.0.0.1') -> Any:
    """
    Build the ASGI app for serving over Streamable HTTP at ``/mcp``.

    Stateless and JSON-only, so any instance can answer any request -- what a
    serverless host needs. Every request must carry its own token.

    :param env: Environment for the commands each tool runs.
    :type env: Optional[Dict[str, str]]
    :param host: Interface being served. Loopback keeps the SDK's DNS-rebinding
        guard; elsewhere ``SP_MCP_ALLOWED_HOSTS`` lists the public host names.
    :type host: str
    :return: A Starlette application.
    :rtype: Any
    """
    from mcp.server.transport_security import TransportSecuritySettings

    security = None
    allowed = _allowed_hosts()
    if allowed:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed,
                                             allowed_origins=[f'https://{h}' for h in allowed])
    return build_server(env, hosted=True).streamable_http_app(
        stateless_http=True, json_response=True, host=host, transport_security=security)


def serve_http(env: Optional[Dict[str, str]] = None, host: str = '127.0.0.1', port: int = 8000) -> None:
    """
    Serve over Streamable HTTP until interrupted.

    :param env: Environment for the commands each tool runs.
    :type env: Optional[Dict[str, str]]
    :param host: Interface to listen on.
    :type host: str
    :param port: Port to listen on.
    :type port: int
    """
    import uvicorn
    uvicorn.run(http_app(env, host), host=host, port=port, log_level='warning')
