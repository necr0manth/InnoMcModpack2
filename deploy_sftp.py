"""Manifest-based SFTP deployment for server and AutoModpack client packs."""

from __future__ import annotations

import argparse
import errno
import hashlib
import logging
import os
import posixpath
import socket
import stat
import sys
import tempfile
import uuid
from pathlib import Path

from deploy_common import (
    SCOPES, DeploymentSettings, Scope, manifest_bytes, parse_host_key, parse_manifest, plan_deployment,
    read_settings, remote_path, remote_root, scan_builds,
)


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("DeploySFTP")


def _is_missing(error: BaseException) -> bool:
    return isinstance(error, FileNotFoundError) or getattr(error, "errno", None) == errno.ENOENT or (
        bool(getattr(error, "args", ())) and getattr(error, "args")[0] == errno.ENOENT
    )


def read_previous(sftp, target: str, scope: Scope) -> dict:
    path = remote_path(target, scope.manifest_name)
    logger.info("Reading %s manifest %s", scope.name, path)
    try:
        with sftp.open(path, "rb") as remote:
            data = remote.read()
    except Exception as error:
        if not _is_missing(error):
            raise RuntimeError(f"Could not read {scope.name} manifest {path}: {error}") from error
        if scope.legacy_manifest_name is None:
            return {}
        legacy = remote_path(target, scope.legacy_manifest_name)
        logger.info("Reading legacy server manifest %s", legacy)
        try:
            with sftp.open(legacy, "rb") as remote:
                data = remote.read()
        except Exception as legacy_error:
            if _is_missing(legacy_error):
                return {}
            raise RuntimeError(f"Could not read legacy server manifest {legacy}: {legacy_error}") from legacy_error
    return parse_manifest(data, scope)


def _ensure_remote_dir(sftp, path: str) -> None:
    current = ""
    for part in path.split("/"):
        if not part:
            continue
        current += "/" + part
        try:
            sftp.stat(current)
        except Exception as error:
            if not _is_missing(error):
                raise
            sftp.mkdir(current)


def _upload(sftp, local: Path, remote: str, *, pipelined: bool = True) -> None:
    _ensure_remote_dir(sftp, posixpath.dirname(remote))
    size = local.stat().st_size
    chunk_size = 16 * 1024
    pipeline_active = pipelined and size > chunk_size
    closed_for_timeout = False
    try:
        with local.open("rb") as source, sftp.open(remote, "wb") as destination:
            if pipeline_active:
                destination.set_pipelined(True)
            try:
                while chunk := source.read(chunk_size):
                    if pipeline_active and source.tell() >= size:
                        # A synchronous final write drains pending acknowledgements.
                        destination.set_pipelined(False)
                        pipeline_active = False
                    destination.write(chunk)
            except TimeoutError:
                # Close before file cleanup, which could otherwise wait again.
                sftp.get_channel().get_transport().close()
                closed_for_timeout = True
                raise
        if sftp.stat(remote).st_size != size:
            raise OSError(f"Incomplete SFTP upload: {remote}")
    except TimeoutError as error:
        if not closed_for_timeout:
            sftp.get_channel().get_transport().close()
        raise TimeoutError(f"SFTP write timed out: {remote}") from error


def _remote_signature(sftp, path: str):
    try:
        attributes = sftp.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(attributes.st_mode):
        raise OSError(f"Refusing to replace non-regular destination: {path}")
    return attributes.st_size, attributes.st_mtime, attributes.st_mode


def _remote_sha256(sftp, path: str, size: int) -> bytes:
    digest = hashlib.sha256()
    with sftp.open(path, "rb") as source:
        if size > 16 * 1024:
            source.prefetch(size, max_concurrent_requests=64)
        while chunk := source.read(128 * 1024):
            digest.update(chunk)
    return digest.digest()


def _upload_with_replace(
    sftp, local: Path, remote: str, *, pipelined: bool = True,
    planned_digest: bytes | None = None, planned_absent: bool = False,
) -> None:
    previous = _remote_signature(sftp, remote)
    if planned_absent and previous is not None:
        raise OSError(f"Destination appeared after planning: {remote}")
    if planned_digest is not None and (
        previous is None or _remote_sha256(sftp, remote, previous[0]) != planned_digest
    ):
        raise OSError(f"Destination changed after planning: {remote}")

    temporary = remote + ".tmp-" + uuid.uuid4().hex
    try:
        if pipelined:
            _upload(sftp, local, temporary)
        else:
            _upload(sftp, local, temporary, pipelined=False)
        with local.open("rb") as source:
            expected = hashlib.file_digest(source, "sha256").digest()
        if _remote_sha256(sftp, temporary, local.stat().st_size) != expected:
            raise OSError(f"SFTP readback SHA256 mismatch: {remote}")
        if _remote_signature(sftp, remote) != previous or (
            planned_digest is not None and _remote_sha256(sftp, remote, previous[0]) != planned_digest
        ):
            raise OSError(f"Destination changed during upload: {remote}")
        sftp.posix_rename(temporary, remote)
    except Exception:
        try:
            sftp.remove(temporary)
        except Exception:
            pass
        raise


def _remove_if_present(sftp, remote: str) -> None:
    try:
        sftp.remove(remote)
    except Exception as error:
        if not _is_missing(error):
            raise


def _publish_manifest(sftp, target: str, scope: Scope, state: dict) -> None:
    final_path = remote_path(target, scope.manifest_name)
    logger.info("Publishing %s manifest %s", scope.name, final_path)
    with tempfile.TemporaryDirectory(prefix="deploy-manifest-") as directory:
        local = Path(directory) / scope.manifest_name
        local.write_bytes(manifest_bytes(state))
        _upload_with_replace(sftp, local, final_path)


def deploy(sftp, target: str, full: bool = False, project_root: Path | str = ".", *, current: dict | None = None) -> None:
    if current is None:
        current = scan_builds(project_root)
    previous = {scope.name: read_previous(sftp, target, scope) for scope in SCOPES}
    plans = plan_deployment(current, previous, full)

    remote_roots = {scope.name: remote_root(target, scope) for scope in SCOPES}
    for scope in SCOPES:
        uploads, _ = plans[scope.name]
        local_root = Path(project_root) / scope.local_dir
        for relative in uploads:
            destination = remote_path(remote_roots[scope.name], relative)
            logger.info("Uploading %s/%s", scope.name, relative)
            _upload_with_replace(sftp, local_root / Path(*relative.split("/")), destination)

    for scope in SCOPES:
        _, deletes = plans[scope.name]
        for relative in deletes:
            destination = remote_path(remote_roots[scope.name], relative)
            logger.info("Deleting stale %s/%s", scope.name, relative)
            _remove_if_present(sftp, destination)

    # Publish only after every upload and stale deletion in both scopes succeeds.
    for scope in SCOPES:
        if current[scope.name] == previous[scope.name]:
            try:
                sftp.stat(remote_path(target, scope.manifest_name))
            except Exception as error:
                if not _is_missing(error):
                    raise
            else:
                logger.info("%s manifest unchanged; skipping publication", scope.name)
                continue
        _publish_manifest(sftp, target, scope, current[scope.name])


def connect_sftp(settings: DeploymentSettings, *, channel_timeout: int = 60, defaults: bool = False):
    import paramiko

    key_type, data = parse_host_key(settings.host_key)
    host_key = paramiko.PKey.from_type_string(key_type, data)
    sock = socket.create_connection((settings.host, settings.port), timeout=15)
    transport = None
    try:
        transport = paramiko.Transport(sock)
        transport.set_keepalive(15)
        if not defaults:
            transport.default_window_size = 8192
            transport.default_max_packet_size = 1024
        transport.connect(hostkey=host_key, username=settings.user, password=settings.password)
        sftp = paramiko.SFTPClient.from_transport(transport)
        sftp.get_channel().settimeout(channel_timeout)
        return transport, sftp
    except Exception:
        if transport is None:
            sock.close()
        else:
            transport.close()
        raise


def verify(sftp, target: str, current: dict) -> None:
    previous = {scope.name: read_previous(sftp, target, scope) for scope in SCOPES}
    for scope, (uploads, deletes) in plan_deployment(current, previous, full=False).items():
        logger.info("%s: %d managed files, %d uploads and %d stale deletions pending",
                    scope, len(previous[scope]), len(uploads), len(deletes))


def _overlay_defaults(current, desired) -> None:
    from collections.abc import Mapping, MutableMapping

    for key, value in desired.items():
        if isinstance(value, Mapping) and key in current:
            if not isinstance(current[key], MutableMapping):
                raise ValueError("A world config section has an incompatible type")
            _overlay_defaults(current[key], value)
        else:
            current[key] = value


def update_world_configs(sftp, target: str, project_root: Path | str = ".") -> None:
    import json

    import tomlkit

    source = Path(project_root) / "build/server/defaultconfigs"
    files = sorted(path for path in source.rglob("*") if path.is_file())
    if not files:
        raise ValueError("Built defaultconfigs has no files")
    destination = remote_path(target, "world/serverconfig")
    with tempfile.TemporaryDirectory(prefix="world-configs-") as temporary:
        uploads = []
        for index, template in enumerate(files):
            relative = template.relative_to(source).as_posix()
            if template.is_symlink() or template.suffix not in {".toml", ".json"}:
                raise ValueError(f"Unsupported world config {relative!r}")
            final = remote_path(destination, relative)
            desired = template.read_bytes()
            planned_digest = None
            try:
                with sftp.open(final, "rb") as config:
                    existing = config.read()
            except FileNotFoundError:
                existing = b""
            else:
                planned_digest = hashlib.sha256(existing).digest()
                if template.suffix == ".toml":
                    current = tomlkit.parse(existing.decode("utf-8"))
                    _overlay_defaults(current, tomlkit.parse(desired.decode("utf-8")))
                    desired = tomlkit.dumps(current).encode("utf-8")
                else:
                    current = json.loads(existing)
                    overlay = json.loads(desired)
                    if not isinstance(current, dict) or not isinstance(overlay, dict):
                        raise ValueError(f"Expected JSON objects for {relative!r}")
                    _overlay_defaults(current, overlay)
                    desired = (json.dumps(current, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            if desired != existing:
                staged = Path(temporary) / str(index)
                staged.write_bytes(desired)
                uploads.append((staged, final, planned_digest))

        for staged, final, planned_digest in uploads:
            _upload_with_replace(
                sftp, staged, final, planned_digest=planned_digest, planned_absent=planned_digest is None,
            )
            logger.info("Updated %s", final)


def diagnostics(settings: DeploymentSettings) -> None:
    import time

    transport, sftp = connect_sftp(settings, channel_timeout=10)
    try:
        for scope in SCOPES:
            state = read_previous(sftp, settings.target, scope)
            logger.info("Read %d %s manifest entries", len(state), scope.name)
    finally:
        transport.close()

    profiles = [("pipelined", False, True), ("serial", False, False), ("pipelined-default-channel", True, True)]
    failures = []
    with tempfile.TemporaryDirectory(prefix="sftp-diagnostics-") as temporary:
        local = Path(temporary) / "probe.bin"
        local.write_bytes(os.urandom(2 * 1024 * 1024))
        for label, defaults, pipelined in profiles:
            probe_name = ".sftp-probe-" + uuid.uuid4().hex
            probe = remote_path(settings.target, probe_name)
            try:
                transport, sftp = connect_sftp(settings, channel_timeout=10, defaults=defaults)
                try:
                    for attempt in (1, 2):
                        started = time.monotonic()
                        _upload_with_replace(sftp, local, probe, pipelined=pipelined)
                        if _remote_sha256(sftp, probe, local.stat().st_size) != hashlib.sha256(local.read_bytes()).digest():
                            raise OSError("Probe readback checksum mismatch")
                        logger.info("%s attempt %d in %.2fs, SHA256 OK", label, attempt, time.monotonic() - started)
                finally:
                    transport.close()
            except Exception as error:
                logger.error("%s failed (%s)", label, type(error).__name__)
                failures.append(label)
            finally:
                transport, cleanup = connect_sftp(settings, channel_timeout=10, defaults=True)
                try:
                    for name in cleanup.listdir(settings.target):
                        if name == probe_name or name.startswith(probe_name + ".tmp-"):
                            cleanup.remove(remote_path(settings.target, name))
                finally:
                    transport.close()
    if failures:
        raise RuntimeError("SFTP diagnostic profiles failed: " + ", ".join(failures))



def main(mode: str | None = None) -> int:
    try:
        settings = read_settings(allow_root=True)
        if mode not in {"diagnostics", "world-configs"}:
            current = scan_builds()
    except Exception as error:
        logger.error("Preflight failed: %s", error)
        return 1

    transport = None
    try:
        if mode == "diagnostics":
            diagnostics(settings)
        else:
            transport, sftp = connect_sftp(settings)
            logger.info("SFTP operation timeout: 60 seconds")
            if mode == "verify":
                verify(sftp, settings.target, current)
            elif mode == "world-configs":
                update_world_configs(sftp, settings.target)
            else:
                full = mode == "full" or (mode is None and settings.full)
                deploy(sftp, settings.target, full, current=current)
            sftp.close()
        logger.info("Deployment complete.")
        return 0
    except Exception as error:
        logger.exception("Deployment failed: %s", error)
        return 1
    finally:
        if transport:
            transport.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=("verify", "smart", "full", "diagnostics", "world-configs"))
    sys.exit(main(parser.parse_args().mode))
