"""``sp sample`` — list, inspect and download media samples."""

import os
from typing import Any, Dict, Optional, Tuple

import click

from sp_cli.client import ApiError
from sp_cli.constants import (EXIT_CHECKSUM_MISMATCH, MAX_OFFSET,
                              MAX_PAGE_LIMIT, PLATFORMS,
                              SAMPLE_CATALOG_STATUSES, SAMPLE_STATUSES)
from sp_cli.download import ChecksumMismatch, download_to
from sp_cli.output import render, render_error
from sp_cli.runner import clean_params, fetch_and_render


@click.group()
def sample() -> None:
    """List, inspect and download media samples."""


@sample.command('ls')
@click.option('--name', default=None, help='Substring match on the original sample name.')
@click.option('--tag', default=None, help='Filter by tag.')
@click.option('--extension', default=None, help='Filter by file extension.')
@click.option('--sha256', default=None, help='Filter by exact SHA-256 hash.')
@click.option('--status', type=click.Choice(SAMPLE_CATALOG_STATUSES), default=None,
              help='Catalog visibility, not a test outcome.')
@click.option('--limit', type=click.IntRange(1, MAX_PAGE_LIMIT), default=None,
              help=f'Page size (1-{MAX_PAGE_LIMIT}).')
@click.option('--offset', type=click.IntRange(0, MAX_OFFSET), default=None,
              help='Pagination offset.')
@click.pass_context
def sample_ls(ctx: click.Context, name: Optional[str], tag: Optional[str], extension: Optional[str],
              sha256: Optional[str], status: Optional[str],
              limit: Optional[int], offset: Optional[int]) -> None:
    """List known media samples."""
    params = clean_params({'name': name, 'tag': tag, 'extension': extension, 'sha256': sha256,
                           'status': status, 'limit': limit, 'offset': offset})
    fetch_and_render(ctx, '/samples', params)


@sample.command('show')
@click.argument('sample_id', type=int)
@click.pass_context
def sample_show(ctx: click.Context, sample_id: int) -> None:
    """Show metadata for a single sample."""
    fetch_and_render(ctx, f'/samples/{sample_id}')


@sample.command('details')
@click.argument('sample_id', type=int)
@click.pass_context
def sample_details(ctx: click.Context, sample_id: int) -> None:
    """Show everything known about a sample: upload record, extra files, media info.

    Media info is best-effort -- missing or unparseable XML reports null rather
    than failing the whole response. Unlike the web page this never regenerates
    that XML, because a GET should not write to the sample repository.
    """
    fetch_and_render(ctx, f'/samples/{sample_id}/details')


@sample.command('history')
@click.argument('sample_id', type=int)
@click.option('--platform', type=click.Choice(PLATFORMS), default=None, help='Test platform.')
@click.option('--branch', default=None, help='Filter by branch name.')
@click.option('--status', type=click.Choice(SAMPLE_STATUSES), default=None,
              help='Filter by this sample\'s outcome in each run.')
@click.option('--created-after', 'created_after', default=None,
              help='Only runs first seen at/after this time (ISO 8601).')
@click.option('--created-before', 'created_before', default=None,
              help='Only runs first seen at/before this time (ISO 8601).')
@click.option('--limit', type=click.IntRange(1, MAX_PAGE_LIMIT), default=None,
              help=f'Page size (1-{MAX_PAGE_LIMIT}).')
@click.option('--offset', type=click.IntRange(0, MAX_OFFSET), default=None,
              help='Pagination offset.')
@click.pass_context
def sample_history(ctx: click.Context, sample_id: int, platform: Optional[str],
                   branch: Optional[str], status: Optional[str], created_after: Optional[str],
                   created_before: Optional[str], limit: Optional[int],
                   offset: Optional[int]) -> None:
    """Show this sample's result history across runs.

    Each entry carries a ``failure_signature``, which is what separates a real
    regression from an infra flake that happens to fail the same test.
    """
    params = clean_params({'platform': platform, 'branch': branch, 'status': status,
                           'created_after': created_after, 'created_before': created_before,
                           'limit': limit, 'offset': offset})
    fetch_and_render(ctx, f'/samples/{sample_id}/history', params)


@sample.command('download')
@click.argument('sample_id', type=int)
@click.option('--dest', '-d', 'dest', type=click.Path(file_okay=True, dir_okay=True), default=None,
              help='Directory to save into, or a file path. Default: the current directory, '
                   'under the name the platform stores it as.')
@click.option('--media-info', 'media_info', is_flag=True, default=False,
              help='Download the MediaInfo XML instead of the sample itself.')
@click.option('--extra-file', 'extra_file_id', type=click.IntRange(1), default=None,
              help='Download this accompanying file (an id from `sp sample details`) instead.')
@click.option('--force', is_flag=True, default=False, help='Overwrite an existing file.')
@click.pass_context
def sample_download(ctx: click.Context, sample_id: int, dest: Optional[str], media_info: bool,
                    extra_file_id: Optional[int], force: bool) -> None:
    """Download a sample's media file, verifying it against its SHA-256.

    Samples are stored under their SHA-256, so the file is checked against the
    platform's record before it is moved into place. A mismatch leaves nothing
    behind and exits 11. The MediaInfo XML and extra files have no recorded
    digest and are written unverified (`verified: false`).

    The API hands out a short-lived signed storage URL; the bytes come straight
    from storage and the platform token is never sent there. A byte counter is
    drawn on stderr when it is a terminal, in either output mode.
    """
    if media_info and extra_file_id is not None:
        raise click.UsageError('--media-info and --extra-file are mutually exclusive.')

    client = ctx.obj['client']
    output = ctx.obj['output']
    try:
        kind, located, expected_sha = _locate(client, sample_id, media_info, extra_file_id)
        url = located.get('download_url')
        if not url:
            raise ApiError(
                'not_downloadable',
                'The platform has this file only on its own disk (storage_status='
                f"{located.get('storage_status')}), so there is no URL to fetch it from.",
                404, {'storage_status': located.get('storage_status')})
        # basename: the name comes from the server and must not pick the directory.
        name = os.path.basename(str(located.get('filename') or f'sample-{sample_id}'))
        path = _resolve_destination(dest, name)
        if os.path.exists(path) and not force:
            raise ApiError('file_exists', f'{path} already exists; pass --force to overwrite it.',
                           409, {'path': path})
        written = download_to(url, path, expected_sha256=expected_sha, timeout=client.timeout)
    except ChecksumMismatch as mismatch:
        render_error(ApiError(
            'checksum_mismatch',
            'The downloaded file does not match the SHA-256 the platform has on record; '
            'nothing was written. Retry once; a repeat means the stored copy is damaged.',
            None, {'expected': mismatch.expected, 'actual': mismatch.actual}), output)
        raise SystemExit(EXIT_CHECKSUM_MISMATCH)
    except ApiError as error:
        render_error(error, output)
        raise SystemExit(error.exit_code)
    except OSError as exc:
        render_error(ApiError('write_failed', f'Could not write the file: {exc}'), output)
        raise SystemExit(1)

    payload: Dict[str, Any] = {
        'sample_id': sample_id,
        'file': kind,
        'path': os.path.abspath(path),
        'bytes': written['bytes'],
        'sha256': written['sha256'],
        'verified': expected_sha is not None,
        'storage_status': located.get('storage_status'),
    }
    if extra_file_id is not None:
        payload['extra_file_id'] = extra_file_id
    render(payload, output, ctx.obj.get('color', False))


def _locate(client: Any, sample_id: int, media_info: bool,
            extra_file_id: Optional[int]) -> Tuple[str, Dict[str, Any], Optional[str]]:
    """
    Ask the API where the requested file is, and what it should hash to.

    :param client: The configured API client.
    :type client: Any
    :param sample_id: Sample the file belongs to.
    :type sample_id: int
    :param media_info: Whether the MediaInfo XML was asked for.
    :type media_info: bool
    :param extra_file_id: Accompanying file asked for, if any.
    :type extra_file_id: Optional[int]
    :return: ``(kind, download envelope, expected sha256 or None)``.
    :rtype: Tuple[str, Dict[str, Any], Optional[str]]
    """
    if media_info:
        return 'media_info', client.get(f'/samples/{sample_id}/media-info/download'), None
    if extra_file_id is not None:
        located = client.get(f'/samples/{sample_id}/extra-files/{extra_file_id}/download')
        return 'extra_file', located, None
    # The digest comes from the sample record, not the download envelope, so a
    # wrong URL cannot vouch for itself.
    expected = client.get(f'/samples/{sample_id}').get('sha')
    return 'sample', client.get(f'/samples/{sample_id}/download'), expected


def _resolve_destination(dest: Optional[str], name: str) -> str:
    """
    Turn ``--dest`` into the file path to write.

    :param dest: The option as given: a directory, a file path, or ``None``.
    :type dest: Optional[str]
    :param name: The platform's name for the file.
    :type name: str
    :raises click.BadParameter: when the parent directory does not exist.
    :return: The file path to write.
    :rtype: str
    """
    if dest is None:
        return name
    if os.path.isdir(dest):
        return os.path.join(dest, name)
    if dest.endswith(os.sep) or (os.altsep and dest.endswith(os.altsep)):
        raise click.BadParameter(f'directory {dest} does not exist.', param_hint='--dest')
    parent = os.path.dirname(os.path.abspath(dest))
    if not os.path.isdir(parent):
        raise click.BadParameter(f'directory {parent} does not exist.', param_hint='--dest')
    return dest
