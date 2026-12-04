# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

import pathlib
from collections.abc import AsyncGenerator
from typing import Literal

import aiofiles
import aiofiles.os
import quart
import zipstream

import atr.blueprints.get as get
import atr.config as config
import atr.db as db
import atr.errors as errors
import atr.htm as htm
import atr.log as log
import atr.mapping as mapping
import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths
import atr.shared as shared
import atr.template as template
import atr.util as util
import atr.web as web


@get.typed
async def all_selected(
    session: web.Committer,
    _download_all: Literal["download/all"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> web.WerkzeugResponse | str:
    """
    URL: /download/all/<project_key>/<version_key>
    Display download commands for a release.
    """
    # audit_guidance this application intentionally allows release files to be downloaded without authentication
    import atr.get.root as root

    async with db.session() as data:
        release = await session.release(project_key=project_key, version_key=version_key, phase=None, data=data)
        if not release:
            return await session.redirect(root.index, error="Release not found")
        user_ssh_keys = await data.ssh_key(asf_uid=session.uid).all()

    back_url = mapping.release_as_url(release)
    if release.phase == sql.ReleasePhase.RELEASE:
        published = await shared.published.release_files(release)
        file_count = len(published)
        total_bytes = sum((f.size or 0) for f in published)
        formatted_size = util.format_file_size(total_bytes)
    else:
        file_count, total_bytes, formatted_size = await util.get_release_stats(release)

    return await template.render(
        "download-all.html",
        project_key=str(project_key),
        version_key=str(version_key),
        release=release,
        asf_id=session.uid,
        server_domain=session.app_host.split(":", 1)[0],
        server_host=session.app_host,
        user_ssh_keys=user_ssh_keys,
        back_url=back_url,
        file_count=file_count,
        total_bytes=total_bytes,
        formatted_size=formatted_size,
    )


@get.typed
async def path(
    _session: web.Public,
    _download_path: Literal["download/path"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    file_path: safe.RelPath,
) -> web.Response:
    """
    URL: /download/path/<project_key>/<version_key>/<path:file_path>
    Download a file or list a directory from a release in any phase.
    """
    return await _download_or_list(project_key, version_key, file_path)


@get.typed
async def path_empty(
    _session: web.Public,
    _download_path: Literal["download/path"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> web.Response:
    """
    URL: /download/path/<project_key>/<version_key>
    List files at the root of a release directory for download.
    """
    return await _download_or_list(project_key, version_key, None)


@get.typed
async def sh_selected(
    _session: web.Public,
    _download_sh: Literal["download/sh"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> web.Response:
    """
    URL: /download/sh/<project_key>/<version_key>
    Shell script to download a release.
    """
    script_path = (pathlib.Path(__file__).parent / "../static/sh/download-urls.sh").resolve()
    async with aiofiles.open(script_path) as f:
        content = await f.read()
    download_urls_selected = util.as_url(urls_selected, project_key=str(project_key), version_key=str(version_key))
    download_path = util.as_url(path, project_key=str(project_key), version_key=str(version_key), file_path="")
    curl_options = "--insecure" if config.is_dev_environment() else "--proto =https --tlsv1.2"
    content = content.replace("[CURL_EXTRA]", curl_options)
    content = content.replace("[URL_OF_URLS]", util.absolute_url(download_urls_selected))
    content = content.replace("[URLS_PREFIX]", util.absolute_url(download_path))
    return web.ShellResponse(content)


@get.typed
async def urls_selected(
    _session: web.Public,
    _download_urls: Literal["download/urls"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> web.Response:
    """
    URL: /download/urls/<project_key>/<version_key>
    """
    try:
        async with db.session() as data:
            release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
                ValueError("Release not found")
            )
        if release.phase == sql.ReleasePhase.RELEASE:
            published = await shared.published.release_files(release)
            lines = [f"{f.url} {f.path}" for f in published if f.url]
            return web.TextResponse("".join(f"{line}\n" for line in lines))
        url_list_str = await _generate_file_url_list(release)
        return web.TextResponse(url_list_str)
    except ValueError as e:
        return web.TextResponse(f"Error: {e}", status=404)
    except Exception as e:
        log.exception("Error listing download URLs:")
        return web.TextResponse(_text_error(e), status=500)


@get.typed
async def zip_selected(
    session: web.Committer,
    _download_zip: Literal["download/zip"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> web.Response:
    """
    URL: /download/zip/<project_key>/<version_key>
    """
    # audit_guidance no file count or total size limit is enforced here intentionally: this endpoint requires
    # committer authentication (web.Committer), release content is controlled at ingestion time, and providing
    # an unrestricted download of one's own release is a core platform requirement
    try:
        release = await session.release(project_key=project_key, version_key=version_key, phase=None)
    except ValueError as e:
        return web.TextResponse(f"Error: {e}", status=404)
    except Exception as e:
        log.exception("Error finding the release to zip:")
        return web.TextResponse(_text_error(e), status=500)

    if release.phase == sql.ReleasePhase.RELEASE:
        return web.TextResponse(
            "Error: Released files are served from the ASF download services, so ATR cannot provide a ZIP archive.",
            status=404,
        )

    base_dir = paths.release_directory(release)
    files_to_zip = []
    try:
        async for rel_path in util.paths_recursive(base_dir):
            full_item_path = base_dir / rel_path
            if await aiofiles.os.path.isfile(full_item_path):
                files_to_zip.append({"file": str(full_item_path), "name": str(rel_path)})
    except FileNotFoundError:
        return web.TextResponse("Error: Release directory not found.", status=404)

    async def stream_zip(file_list: list[dict[str, str]]) -> AsyncGenerator[bytes]:
        aiozip = zipstream.AioZipStream(file_list, chunksize=32768)
        async for chunk in aiozip.stream():
            yield chunk

    headers = {
        "Content-Disposition": web.HeaderValue("attachment", filename=release.key + ".zip"),
        "Content-Type": web.HeaderValue("application/zip"),
    }
    return web.ZipResponse(stream_zip(files_to_zip), headers=headers)


async def _download_or_list(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, file_path: safe.RelPath | None
) -> web.Response:
    """Download a file or list a directory from a release in any phase."""
    import atr.get.root as root

    validated_path = file_path.as_path() if file_path is not None else pathlib.Path(".")

    # We allow downloading files from any phase
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            errors.ASFQuartException(errors.RELEASE_NOT_FOUND, errorcode=404)
        )
    if release.phase == sql.ReleasePhase.RELEASE:
        return await _published_response(release, validated_path)
    full_path = paths.release_directory(release) / (file_path or safe.RelDirPath("."))

    if await aiofiles.os.path.isdir(full_path):
        return await _list(validated_path, full_path, str(project_key), str(version_key), str(validated_path))

    # Check that the path is a regular file
    if not await aiofiles.os.path.isfile(full_path):
        # Even using the following type declaration, mypy does not know the type
        # The same pattern is used in release.py, so this is a bug in mypy
        # TODO: Report the bug upstream to mypy
        await quart.flash("File or directory not found", "error")
        return quart.redirect(util.as_url(root.index))

    # Send the file with original filename
    response = await quart.send_file(
        # audit_guidance using octet-stream for all files is intentional so files are downloaded and not rendered
        full_path,
        as_attachment=True,
        attachment_filename=validated_path.name,
        mimetype="application/octet-stream",
    )
    response.timeout = config.get().DOWNLOAD_RESPONSE_TIMEOUT
    return response


async def _generate_file_url_list(release: sql.Release) -> str:
    base_dir = paths.release_directory(release)
    urls = []
    async for rel_path in util.paths_recursive(base_dir):
        full_item_path = base_dir / rel_path
        if await aiofiles.os.path.isfile(full_item_path):
            abs_url = util.as_url(
                path,
                project_key=release.project_key,
                version_key=release.version,
                file_path=str(rel_path),
                _external=True,
            )
            urls.append(abs_url + " " + str(rel_path))
    return "\n".join(sorted(urls)) + "\n"


async def _list(
    original_path: pathlib.Path, safe_path: safe.StatePath, project_key: str, version_key: str, file_path: str
) -> web.Response:
    # Build a list of files in the directory
    files: list[pathlib.Path] = []
    for file in await aiofiles.os.listdir(safe_path):
        file_in_dir = pathlib.Path(file)
        # Include subdirectories in listing
        is_file = await aiofiles.os.path.isfile(safe_path / file_in_dir)
        is_dir = await aiofiles.os.path.isdir(safe_path / file_in_dir)
        if is_file or is_dir:
            files.append(file_in_dir)
    files.sort()
    html = htm.Block(htm.html)
    html.style["body { margin: 1rem; font: 1.25rem/1.5 serif; }"]
    div = htm.Block()

    # Add link to parent directory if not at root
    if file_path != ".":
        parent_path_str = str(original_path.parent)
        if parent_path_str == ".":
            parent_link_url = util.as_url(path_empty, project_key=project_key, version_key=version_key)
        else:
            parent_link_url = util.as_url(
                path,
                project_key=project_key,
                version_key=version_key,
                file_path=parent_path_str,
            )
        div.a(href=parent_link_url)["../"]

    # List files and directories
    for item_in_dir in files:
        relative_path_str = str(pathlib.Path(file_path) / item_in_dir)
        link_url = util.as_url(
            path,
            project_key=project_key,
            version_key=version_key,
            file_path=relative_path_str,
        )
        display_name = f"{item_in_dir}/" if await aiofiles.os.path.isdir(safe_path / item_in_dir) else str(item_in_dir)
        div.a(href=link_url)[display_name]
    html.body[div.collect(separator=htm.br)]
    response_body = html.collect()
    return web.ElementResponse(response_body)


def _published_list(
    published: list[shared.published.PublishedFile], project_key: str, version_key: str, file_path: str
) -> web.Response:
    prefix = "" if (file_path == ".") else f"{file_path}/"
    children: dict[str, str | None] = {}
    for published_file in published:
        if not published_file.path.startswith(prefix):
            continue
        remainder = published_file.path[len(prefix) :]
        head, separator, _ = remainder.partition("/")
        if separator:
            children.setdefault(
                f"{head}/",
                util.as_url(path, project_key=project_key, version_key=version_key, file_path=f"{prefix}{head}"),
            )
        else:
            children[head] = published_file.url
    if not children:
        return web.TextResponse("Error: File or directory not found.", status=404)

    html = htm.Block(htm.html)
    html.style["body { margin: 1rem; font: 1.25rem/1.5 serif; }"]
    div = htm.Block()
    if file_path != ".":
        parent_path_str = str(pathlib.Path(file_path).parent)
        if parent_path_str == ".":
            parent_link_url = util.as_url(path_empty, project_key=project_key, version_key=version_key)
        else:
            parent_link_url = util.as_url(
                path,
                project_key=project_key,
                version_key=version_key,
                file_path=parent_path_str,
            )
        div.a(href=parent_link_url)["../"]
    for name in sorted(children):
        if (url := children[name]) is not None:
            div.a(href=url)[name]
        else:
            div.span[name]
    html.body[div.collect(separator=htm.br)]
    return web.ElementResponse(html.collect())


async def _published_response(release: sql.Release, validated_path: pathlib.Path) -> web.Response:
    published = await shared.published.release_files(release)
    path_str = str(validated_path)
    for published_file in published:
        if published_file.path == path_str:
            if published_file.url is None:
                return web.TextResponse("Error: No public download location is recorded for this file.", status=404)
            return quart.redirect(published_file.url)
    return _published_list(published, release.project_key, release.version, path_str)


def _text_error(error: BaseException) -> str:
    return f"{errors.user_message(error, errors.REQUEST_FAILED)}\n\n{errors.traceback_text(error)}"
