import json
import os
import stat
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import deploy_common
import deploy_rsync
import deploy_sftp


HOST_KEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEB'


def entry(data):
    import hashlib

    return {"hash": hashlib.md5(data).hexdigest(), "size": len(data)}


def make_builds(root):
    for name in ("server", "client"):
        base = root / "build" / name
        (base / "mods").mkdir(parents=True)
        (base / "mods/common.jar").write_bytes(b"common")
        (base / "config").mkdir()
        (base / "config/example.cfg").write_bytes(b"config")
    (root / "build/client/mods/client-only.jar").write_bytes(b"client-only")
    (root / "build/client/mods/automodpack-5.0.0-rc.4.jar").write_bytes(b"bootstrap")
    (root / "build/client/automodpack/client.conf").parent.mkdir()
    (root / "build/client/automodpack/client.conf").write_text("bootstrap", encoding="utf-8")


class MemoryFile:
    def __init__(self, sftp, path, mode):
        self.sftp, self.path, self.mode = sftp, path, mode
        self.buffer = bytearray()
        self.offset = 0

    def __enter__(self):
        if "r" in self.mode:
            if self.path not in self.sftp.files:
                raise FileNotFoundError(self.path)
            return self
        return self

    def __exit__(self, *_):
        if "w" in self.mode:
            self.sftp.files[self.path] = bytes(self.buffer)

    def read(self, size=-1):
        data = self.sftp.files[self.path][self.offset:]
        if size >= 0:
            data = data[:size]
        self.offset += len(data)
        return data

    def prefetch(self, size, max_concurrent_requests):
        pass

    def set_pipelined(self, value):
        self.sftp.operations.append(("pipelined", value))

    def write(self, data):
        self.buffer.extend(data)


class MemorySftp:
    def __init__(self, files=None, fail_upload=False):
        self.files = dict(files or {})
        self.dirs = {"/"}
        self.fail_upload = fail_upload
        self.operations = []
        self.get_channel = MagicMock()

    def open(self, path, mode):
        return MemoryFile(self, path, mode)

    def stat(self, path):
        if path not in self.dirs and path not in self.files:
            raise FileNotFoundError(path)
        return SimpleNamespace(
            st_mode=stat.S_IFDIR if path in self.dirs else stat.S_IFREG,
            st_size=len(self.files.get(path, b"")),
            st_mtime=0,
        )

    def lstat(self, path):
        return self.stat(path)

    def mkdir(self, path):
        self.dirs.add(path)
        self.operations.append(("mkdir", path))

    def remove(self, path):
        self.operations.append(("delete", path))
        if path not in self.files:
            raise FileNotFoundError(path)
        del self.files[path]

    def posix_rename(self, source, destination):
        if source not in self.files:
            raise FileNotFoundError(source)
        self.operations.append(("rename", source, destination))
        self.files[destination] = self.files.pop(source)


class DeployCommonTests(unittest.TestCase):
    def test_root_default_is_sftp_only_and_credentials_stay_required(self):
        env = {"SFTP_HOST": "host", "SFTP_USER": "user", "SFTP_PASS": "secret", "SFTP_HOST_KEY": HOST_KEY}
        for target in (None, "", "/", "///"):
            values = env if target is None else dict(env, TARGET_DIR=target)
            with self.subTest(target=target), patch.dict(os.environ, values, clear=True):
                self.assertEqual(deploy_common.read_settings(allow_root=True).target, target or "/")
                with self.assertRaises(ValueError):
                    deploy_common.read_settings()
        for key in env:
            with self.subTest(missing=key), patch.dict(os.environ, dict(env, **{key: ""}), clear=True):
                with self.assertRaises(ValueError):
                    deploy_common.read_settings(allow_root=True)
        with patch.dict(os.environ, dict(env, TARGET_DIR="relative"), clear=True):
            with self.assertRaises(ValueError):
                deploy_common.read_settings(allow_root=True)

    def test_settings_defaults_full_and_invalid_values(self):
        env = {"SFTP_HOST": "host", "SFTP_USER": "user", "SFTP_PASS": "secret", "SFTP_HOST_KEY": HOST_KEY, "TARGET_DIR": "/srv/minecraft"}
        with patch.dict(os.environ, env, clear=True):
            settings = deploy_common.read_settings()
            self.assertEqual((settings.host, settings.user, settings.password, settings.target),
                             ("host", "user", "secret", "/srv/minecraft"))
            self.assertEqual(settings.port, 22)
            self.assertFalse(settings.full)
            with patch.dict(os.environ, {"SFTP_PORT": "2222", "FORCE_FULL": "TRUE"}):
                settings = deploy_common.read_settings()
                self.assertEqual(settings.port, 2222)
                self.assertTrue(settings.full)
            for key, value in (("SFTP_HOST", ""), ("TARGET_DIR", "/"), ("TARGET_DIR", "relative"),
                               ("SFTP_PORT", "0"), ("SFTP_PORT", "65536"), ("SFTP_PORT", "bad")):
                with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                    with self.assertRaises(ValueError):
                        deploy_common.read_settings()

    def test_known_hosts_uses_only_the_configured_key_and_port(self):
        with tempfile.TemporaryDirectory() as temp:
            known_hosts = Path(temp) / "known_hosts"
            options = deploy_common.pinned_ssh_options(known_hosts, "SFTP.Example", 2222, HOST_KEY + " comment")
            self.assertEqual(known_hosts.read_text(encoding="ascii"), f"[sftp.example]:2222 {HOST_KEY}\n")
            self.assertIn("StrictHostKeyChecking=yes", options)
            self.assertIn("GlobalKnownHostsFile=none", options)
            for invalid in ("", "SHA256:example", "ssh-ed25519 not-base64", HOST_KEY + "\n" + HOST_KEY):
                with self.subTest(key=invalid), self.assertRaisesRegex(ValueError, "SFTP_HOST_KEY"):
                    deploy_common.parse_host_key(invalid)

    def test_remote_paths_and_smart_full_planning(self):
        current = {scope.name: {"mods/new.jar": entry(b"new"), "same.cfg": entry(b"same")}
                   for scope in deploy_common.SCOPES}
        previous = {scope.name: {"old.cfg": entry(b"old"), "same.cfg": entry(b"same")}
                    for scope in deploy_common.SCOPES}
        for full in (False, True):
            plans = deploy_common.plan_deployment(current, previous, full)
            for scope in deploy_common.SCOPES:
                self.assertEqual(plans[scope.name],
                                 (["mods/new.jar", "same.cfg"] if full else ["mods/new.jar"], ["old.cfg"]))
        server, client = deploy_common.SCOPES
        self.assertEqual(deploy_common.remote_root("/srv/minecraft/", server), "/srv/minecraft")
        self.assertEqual(deploy_common.remote_root("/srv/minecraft/", client),
                         "/srv/minecraft/automodpack/host-modpack/main")
        self.assertEqual(deploy_common.remote_path("/srv/minecraft/", server.manifest_name),
                         "/srv/minecraft/deploy_server_manifest.json")
        self.assertEqual(deploy_common.remote_root("/", server), "/")
        self.assertEqual(deploy_common.remote_root("/", client), "/automodpack/host-modpack/main")
        self.assertEqual(deploy_common.remote_path("/", server.manifest_name), "/deploy_server_manifest.json")

    def test_both_entrypoints_scan_once_before_remote_operations(self):
        env = {"SFTP_HOST": "host", "SFTP_USER": "user", "SFTP_PASS": "secret", "SFTP_HOST_KEY": HOST_KEY, "TARGET_DIR": "/srv/minecraft"}
        with tempfile.TemporaryDirectory() as temp:
            make_builds(Path(temp))
            with chdir(temp), patch.dict(os.environ, env, clear=True):
                for module in (deploy_sftp, deploy_rsync):
                    with self.subTest(transport=module.__name__):
                        sftp = MemorySftp()
                        sftp.close = lambda: None
                        paramiko = MagicMock()
                        paramiko.SFTPClient.from_transport.return_value = sftp

                        def remote_call(*args, **kwargs):
                            self.assertEqual(scan.call_count, 1)
                            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

                        paramiko.Transport.side_effect = lambda *args: (remote_call(), MagicMock())[1]
                        with patch.object(module, "scan_builds", wraps=deploy_common.scan_builds) as scan, \
                                patch.dict("sys.modules", {"paramiko": paramiko}), \
                                patch.object(deploy_sftp.socket, "create_connection"), \
                                patch.object(deploy_rsync, "_run", side_effect=remote_call):
                            self.assertEqual(module.main(), 0)
                            self.assertEqual(scan.call_count, 1)

    def test_scans_both_trees_and_filters_bootstrap_and_server_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_builds(root)
            (root / "build/server/mods/automodpack-5.0.0-rc.4.jar").write_bytes(b"bootstrap")
            (root / "build/client/deploy_client_manifest.json").write_text("protected", encoding="utf-8")
            (root / "build/server/automodpack/server.conf").parent.mkdir()
            (root / "build/server/automodpack/server.conf").write_bytes(b"manual")
            states = deploy_common.scan_builds(root)
            self.assertIn("mods/common.jar", states["server"])
            self.assertIn("mods/automodpack-5.0.0-rc.4.jar", states["server"])
            self.assertNotIn("automodpack/server.conf", states["server"])
            self.assertIn("mods/client-only.jar", states["client"])
            self.assertIn("mods/automodpack-5.0.0-rc.4.jar", states["client"])
            self.assertNotIn("automodpack/client.conf", states["client"])
            self.assertNotIn("deploy_client_manifest.json", states["client"])

    def test_rejects_empty_build_and_malformed_or_unsafe_manifest(self):
        scope = deploy_common.SCOPES[0]
        with self.assertRaises(ValueError):
            deploy_common.validate_manifest({"../outside": entry(b"x")}, scope)
        with self.assertRaises(ValueError):
            deploy_common.validate_manifest({"ok": {"hash": "bad", "size": 1}}, scope)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                deploy_common.scan_builds(temp)


class SftpDeploymentTests(unittest.TestCase):
    def test_wrong_host_key_never_opens_sftp(self):
        settings = deploy_common.DeploymentSettings("host", "user", "secret", 22, HOST_KEY, "/", False)
        paramiko = MagicMock()
        transport = paramiko.Transport.return_value
        transport.connect.side_effect = RuntimeError("Bad host key from server")
        with patch.dict("sys.modules", {"paramiko": paramiko}), patch.object(deploy_sftp.socket, "create_connection"):
            with self.assertRaisesRegex(RuntimeError, "Bad host key"):
                deploy_sftp.connect_sftp(settings)
        transport.connect.assert_called_once_with(
            hostkey=paramiko.PKey.from_type_string.return_value, username="user", password="secret",
        )
        transport.close.assert_called_once()
        paramiko.SFTPClient.from_transport.assert_not_called()

    def test_pipeline_drains_before_replacing_and_checks_size(self):
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "payload"
            payload = b"x" * (32 * 1024 + 1)
            local.write_bytes(payload)
            sftp = MemorySftp({"/probe": b"previous"})

            deploy_sftp._upload_with_replace(sftp, local, "/probe")

            self.assertEqual(sftp.files["/probe"], payload)
            self.assertEqual(sftp.operations[:2], [("pipelined", True), ("pipelined", False)])

            real_stat = sftp.stat

            def truncated_stat(path):
                attributes = real_stat(path)
                if path.startswith("/probe.tmp-"):
                    attributes.st_size -= 1
                return attributes

            local.write_bytes(payload + b"new")
            with patch.object(sftp, "stat", side_effect=truncated_stat):
                with self.assertRaisesRegex(OSError, "Incomplete SFTP upload"):
                    deploy_sftp._upload_with_replace(sftp, local, "/probe")
            self.assertEqual(sftp.files, {"/probe": payload})

    def test_write_timeout_closes_transport_before_file_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / 'payload'
            local.write_bytes(b'payload')
            sftp = MagicMock()
            remote = sftp.open.return_value
            remote.__enter__.return_value.write.side_effect = TimeoutError()
            close = sftp.get_channel.return_value.get_transport.return_value.close

            def file_cleanup(*args):
                close.assert_called_once()
                return False

            remote.__exit__.side_effect = file_cleanup
            with self.assertRaisesRegex(TimeoutError, 'SFTP write timed out: /probe'):
                deploy_sftp._upload(sftp, local, '/probe')
            close.assert_called_once()

    def test_unchanged_deploy_does_not_write_but_migrates_legacy_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_builds(root)
            current = deploy_common.scan_builds(root)
            sftp = MemorySftp({
                '/' + scope.manifest_name: deploy_common.manifest_bytes(current[scope.name])
                for scope in deploy_common.SCOPES
            })
            before = dict(sftp.files)
            deploy_sftp.deploy(sftp, '/', project_root=root, current=current)
            self.assertEqual(sftp.operations, [])
            self.assertEqual(sftp.files, before)
            sftp.files['/deploy_manifest.json'] = sftp.files.pop('/deploy_server_manifest.json')
            deploy_sftp.deploy(sftp, '/', project_root=root, current=current)
            self.assertEqual(sftp.files['/deploy_server_manifest.json'], before['/deploy_server_manifest.json'])
            self.assertFalse(any('deploy_client_manifest' in str(operation) for operation in sftp.operations))

    def test_rename_does_not_move_a_destination_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "file"
            local.write_bytes(b"new")
            sftp = MemorySftp()
            sftp.dirs.add("/file")
            with patch.object(sftp, "posix_rename") as rename:
                with self.assertRaisesRegex(OSError, "non-regular destination"):
                    deploy_sftp._upload_with_replace(sftp, local, "/file")
                rename.assert_not_called()
            self.assertIn("/file", sftp.dirs)
            self.assertFalse(sftp.files)

    def test_posix_rename_handles_new_and_existing_files_and_manifests(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_builds(root)
            previous = {"mods/common.jar": entry(b"old"), "stale.cfg": entry(b"stale")}
            sftp = MemorySftp({
                "/mods/common.jar": b"old",
                "/stale.cfg": b"stale",
                "/deploy_server_manifest.json": json.dumps(previous).encode(),
                "/world/level.dat": b"world",
            })
            deploy_sftp.deploy(sftp, "/", project_root=root)
            self.assertEqual(sftp.files["/mods/common.jar"], b"common")
            self.assertEqual(sftp.files["/automodpack/host-modpack/main/mods/client-only.jar"], b"client-only")
            self.assertEqual(sftp.files["/world/level.dat"], b"world")
            self.assertNotIn("/stale.cfg", sftp.files)
            for scope in deploy_common.SCOPES:
                manifest = json.loads(sftp.files["/" + scope.manifest_name])
                self.assertEqual(manifest, deploy_common.scan_build(scope, root))
            self.assertFalse(any(".bak-" in path or ".tmp-" in path for path in sftp.files))
            # The next incremental deployment must also replace existing manifests.
            deploy_sftp.deploy(sftp, "/", project_root=root)

    def test_posix_rename_failure_preserves_old_payload_or_manifest(self):
        class FailingRenameSftp(MemorySftp):
            def posix_rename(self, source, destination):
                if ".tmp-" in source and destination == failing_path:
                    raise OSError("replacement failed")
                super().posix_rename(source, destination)

        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "new.cfg"
            local.write_bytes(b"new")
            for failing_path in ("/config/example.cfg", "/deploy_server_manifest.json"):
                with self.subTest(path=failing_path):
                    sftp = FailingRenameSftp({failing_path: b"previous"})
                    with self.assertRaisesRegex(OSError, "replacement failed"):
                        if failing_path.endswith(".json"):
                            deploy_sftp._publish_manifest(sftp, "/", deploy_common.SCOPES[0], {})
                        else:
                            deploy_sftp._upload_with_replace(sftp, local, failing_path)
                    self.assertEqual(sftp.files, {failing_path: b"previous"})

    def test_temporary_readback_checks_sha256_before_rename(self):
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "new.cfg"
            local.write_bytes(b"new")
            sftp = MemorySftp({"/old.cfg": b"previous"})
            with patch.object(deploy_sftp, "_remote_sha256", return_value=b"invalid hash"), \
                    patch.object(sftp, "posix_rename") as rename:
                with self.assertRaisesRegex(OSError, "SHA256 mismatch"):
                    deploy_sftp._upload_with_replace(sftp, local, "/old.cfg")
                rename.assert_not_called()
            self.assertEqual(sftp.files, {"/old.cfg": b"previous"})

    def test_world_config_merge_keeps_unmanaged_values_when_destination_is_stable(self):
        remote = "/world/serverconfig/settings.json"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "build/server/defaultconfigs/settings.json"
            template.parent.mkdir(parents=True)
            template.write_bytes(b'{"managed":true}')
            sftp = MemorySftp({remote: b'{"managed":false,"unrelated":7}'})

            deploy_sftp.update_world_configs(sftp, "/", project_root=root)

            self.assertEqual(json.loads(sftp.files[remote]), {"managed": True, "unrelated": 7})

    def test_world_config_change_after_planning_is_not_overwritten(self):
        remote = "/world/serverconfig/settings.json"
        initial = b'{"managed":false,"unrelated":7}'
        concurrent = b'{"managed":false,"unrelated":9}'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / "build/server/defaultconfigs/settings.json"
            template.parent.mkdir(parents=True)
            template.write_bytes(b'{"managed":true}')

            for original in (initial, None):
                for phase in ("before", "during"):
                    with self.subTest(existed=original is not None, phase=phase):
                        sftp = MemorySftp({remote: original} if original is not None else {})
                        upload = deploy_sftp._upload
                        publish = deploy_sftp._upload_with_replace

                        def change_before_publish(sftp, local, destination, **kwargs):
                            sftp.files[remote] = concurrent
                            return publish(sftp, local, destination, **kwargs)

                        def change_during_upload(sftp, local, destination, **kwargs):
                            upload(sftp, local, destination, **kwargs)
                            sftp.files[remote] = concurrent

                        name, replacement = (
                            ("_upload_with_replace", change_before_publish) if phase == "before"
                            else ("_upload", change_during_upload)
                        )
                        with patch.object(deploy_sftp, name, side_effect=replacement):
                            with self.assertRaisesRegex(OSError, "Destination (changed|appeared)"):
                                deploy_sftp.update_world_configs(sftp, "/", project_root=root)
                        self.assertEqual(sftp.files, {remote: concurrent})
                        self.assertFalse(any(operation[0] == "rename" for operation in sftp.operations))

    def test_entrypoint_deploys_to_root_with_empty_unset_or_explicit_target(self):
        env = {"SFTP_HOST": "host", "SFTP_USER": "user", "SFTP_PASS": "secret", "SFTP_HOST_KEY": HOST_KEY}
        with tempfile.TemporaryDirectory() as temp:
            make_builds(Path(temp))
            with chdir(temp):
                for target in (None, "", "/"):
                    for full in ("false", "true"):
                        values = dict(env, FORCE_FULL=full)
                        if target is not None:
                            values["TARGET_DIR"] = target
                        with self.subTest(target=target, full=full), patch.dict(os.environ, values, clear=True):
                            sftp = MemorySftp({
                                "/deploy_manifest.json": json.dumps({"old.cfg": entry(b"old")}).encode(),
                                "/old.cfg": b"old",
                                "/world/level.dat": b"world",
                                "/automodpack/server.conf": b"runtime",
                            })
                            sftp.close = lambda: None
                            paramiko = MagicMock()
                            paramiko.SFTPClient.from_transport.return_value = sftp
                            with patch.dict("sys.modules", {"paramiko": paramiko}), patch.object(deploy_sftp.socket, "create_connection"):
                                self.assertEqual(deploy_sftp.main(), 0)
                            sftp.get_channel.return_value.settimeout.assert_called_once_with(60)
                            self.assertEqual(sftp.files["/mods/common.jar"], b"common")
                            self.assertEqual(sftp.files["/automodpack/host-modpack/main/mods/client-only.jar"], b"client-only")
                            self.assertIn("/deploy_server_manifest.json", sftp.files)
                            self.assertIn("/deploy_client_manifest.json", sftp.files)
                            self.assertNotIn("/old.cfg", sftp.files)
                            self.assertEqual(sftp.files["/world/level.dat"], b"world")
                            self.assertEqual(sftp.files["/automodpack/server.conf"], b"runtime")
                            self.assertTrue(all(path.startswith("/") for path in sftp.files))

    def test_manifest_timeout_fails_without_remote_changes(self):
        env = {"SFTP_HOST": "host", "SFTP_USER": "user", "SFTP_PASS": "secret", "SFTP_HOST_KEY": HOST_KEY}
        paramiko = MagicMock()
        sftp = paramiko.SFTPClient.from_transport.return_value

        def stalled_open(*args, **kwargs):
            sftp.get_channel.return_value.settimeout.assert_called_once_with(60)
            raise TimeoutError("SFTP read timed out")

        sftp.open.side_effect = stalled_open
        with patch.dict(os.environ, env, clear=True), \
                patch.dict("sys.modules", {"paramiko": paramiko}), \
                patch.object(deploy_sftp.socket, "create_connection"), \
                patch.object(deploy_sftp, "scan_builds", return_value={}), \
                self.assertLogs(deploy_sftp.logger, level="ERROR") as logs:
            self.assertEqual(deploy_sftp.main(), 1)
        self.assertIn("Could not read server manifest /deploy_server_manifest.json", logs.output[0])
        sftp.open.assert_called_once_with("/deploy_server_manifest.json", "rb")
        sftp.remove.assert_not_called()
        sftp.posix_rename.assert_not_called()
        paramiko.Transport.return_value.close.assert_called_once()

    def test_scopes_migrate_server_manifest_and_protect_manual_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_builds(root)
            target = "/srv/minecraft"
            old_server = {"automodpack/server.conf": entry(b"manual"), "old.txt": entry(b"old")}
            old_client = {
                "mods/automodpack-old.jar": entry(b"old jar"),
                "removed.cfg": entry(b"gone"),
            }
            sftp = MemorySftp({
                target + "/deploy_manifest.json": json.dumps(old_server).encode(),
                target + "/deploy_client_manifest.json": json.dumps(old_client).encode(),
                target + "/automodpack/server.conf": b"user-owned",
                target + "/automodpack/runtime/timeline.json": b"runtime",
                target + "/world/region.mca": b"unmanaged world",
                target + "/old.txt": b"old",
            })
            deploy_sftp.deploy(sftp, target, project_root=root)
            self.assertEqual(sftp.files[target + "/automodpack/server.conf"], b"user-owned")
            self.assertEqual(sftp.files[target + "/automodpack/runtime/timeline.json"], b"runtime")
            self.assertEqual(sftp.files[target + "/world/region.mca"], b"unmanaged world")
            self.assertNotIn(target + "/old.txt", sftp.files)
            self.assertNotIn(target + "/automodpack/host-modpack/main/removed.cfg", sftp.files)
            self.assertIn(target + "/automodpack/host-modpack/main/config/example.cfg", sftp.files)
            client_jar = target + "/automodpack/host-modpack/main/mods/automodpack-5.0.0-rc.4.jar"
            self.assertEqual(sftp.files[client_jar], b"bootstrap")
            self.assertNotIn(target + "/automodpack/host-modpack/main/mods/automodpack-old.jar", sftp.files)
            self.assertIn("mods/automodpack-5.0.0-rc.4.jar", json.loads(sftp.files[target + "/deploy_client_manifest.json"]))
            self.assertIn(target + "/deploy_server_manifest.json", sftp.files)
            self.assertNotIn(target + "/automodpack/server.conf", json.loads(sftp.files[target + "/deploy_server_manifest.json"]))
            stale_paths = {target + "/old.txt", target + "/automodpack/host-modpack/main/removed.cfg"}
            last_delete = max(
                i for i, operation in enumerate(sftp.operations)
                if operation[0] == "delete" and operation[1] in stale_paths
            )
            first_manifest_publish = min(
                i for i, operation in enumerate(sftp.operations)
                if operation[0] == "rename" and operation[2].endswith("deploy_server_manifest.json")
                or operation[0] == "rename" and operation[2].endswith("deploy_client_manifest.json")
            )
            self.assertLess(last_delete, first_manifest_publish)

    def test_failed_payload_write_does_not_publish_success_manifests(self):
        class FailingSftp(MemorySftp):
            def open(self, path, mode):
                if "w" in mode and "/deploy_" not in path:
                    raise OSError("upload failed")
                return super().open(path, mode)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_builds(root)
            sftp = FailingSftp()
            with self.assertRaises(OSError):
                deploy_sftp.deploy(sftp, "/srv/minecraft", project_root=root)
            self.assertNotIn("/srv/minecraft/deploy_server_manifest.json", sftp.files)
            self.assertNotIn("/srv/minecraft/deploy_client_manifest.json", sftp.files)

    def test_invalid_canonical_manifest_does_not_fall_back_to_legacy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_builds(root)
            target = "/srv/minecraft"
            sftp = MemorySftp({
                target + "/deploy_server_manifest.json": b"{broken",
                target + "/deploy_manifest.json": json.dumps({"old.txt": entry(b"old")}).encode(),
            })
            with self.assertRaises(ValueError):
                deploy_sftp.deploy(sftp, target, project_root=root)
            self.assertEqual(sftp.operations, [])
            self.assertNotIn(target + "/deploy_client_manifest.json", sftp.files)


class RsyncDeploymentTests(unittest.TestCase):
    def test_file_lists_are_scoped_and_manifests_publish_after_deletions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_builds(root)
            calls = []
            server_previous = {
                "config/example.cfg": entry(b"config"),
                "mods/common.jar": entry(b"common"),
                "old-server.txt": entry(b"old"),
                "automodpack/server.conf": entry(b"manual"),
            }
            client_previous = {
                "config/example.cfg": entry(b"previous config"),
                "mods/common.jar": entry(b"common"),
                "mods/client-only.jar": entry(b"client-only"),
                "mods/automodpack-old.jar": entry(b"bootstrap"),
                "removed-client.txt": entry(b"old"),
            }

            def fake_run(args, env, *, capture=False, check=True):
                calls.append((args, capture, check))
                if capture:
                    command = args[-1]
                    if "deploy_server_manifest.json" in command:
                        return type("Result", (), {"returncode": 0, "stdout": json.dumps(server_previous), "stderr": ""})()
                    if "deploy_client_manifest.json" in command:
                        return type("Result", (), {"returncode": 0, "stdout": json.dumps(client_previous), "stderr": ""})()
                if args[0:3] == ["sshpass", "-e", "rsync"] and "--files-from=" in " ".join(args):
                    list_path = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--files-from="))
                    calls[-1] = (args, capture, check, Path(list_path).read_bytes())
                return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

            with patch.object(deploy_rsync, "_run", side_effect=fake_run):
                deploy_rsync.deploy("host", "user", "22", "/srv/minecraft", "secret", host_key=HOST_KEY, project_root=root)

            for args, *_ in calls:
                self.assertIn("StrictHostKeyChecking=yes", " ".join(args))
                self.assertIn("UserKnownHostsFile=", " ".join(args))

            upload_calls = [call for call in calls if len(call) == 4]
            self.assertEqual(len(upload_calls), 1)
            self.assertIn("config/example.cfg\0", upload_calls[0][3].decode())
            self.assertIn("mods/automodpack-5.0.0-rc.4.jar\0", upload_calls[0][3].decode())
            self.assertTrue(any(call[0][-1].endswith("mods/automodpack-old.jar") for call in calls if call[0][0] == "sshpass" and "rm -f" in call[0][-1]))
            self.assertIn("automodpack/host-modpack/main", " ".join(upload_calls[0][0]))
            self.assertTrue(any("automodpack/host-modpack/main" in " ".join(call[0]) for call in calls if call[0][0] == "sshpass"))
            self.assertFalse(any("--delete" in " ".join(call[0]) for call in calls))
            delete_positions = [i for i, call in enumerate(calls) if call[0][-1].startswith("rm -f")]
            manifest_positions = [i for i, call in enumerate(calls) if "deploy_server_manifest.json.tmp-" in call[0][-1] or "deploy_client_manifest.json.tmp-" in call[0][-1]]
            self.assertEqual(len(delete_positions), 3)
            self.assertLess(max(delete_positions), min(manifest_positions))

            current = deploy_common.scan_builds(root)
            server_previous, client_previous = current["server"], current["client"]
            calls.clear()
            with patch.object(deploy_rsync, "_run", side_effect=fake_run):
                deploy_rsync.deploy("host", "user", "22", "/srv/minecraft", "secret", host_key=HOST_KEY, project_root=root)
            self.assertFalse(any("--files-from=" in " ".join(call[0]) for call in calls))
            self.assertFalse(any(call[0][-1].startswith("rm -f") for call in calls))

            calls.clear()
            with patch.object(deploy_rsync, "_run", side_effect=fake_run):
                deploy_rsync.deploy("host", "user", "22", "/srv/minecraft", "secret", full=True, host_key=HOST_KEY, project_root=root)
            full_lists = [call[3].decode().split("\0") for call in calls if len(call) == 4]
            self.assertEqual(len(full_lists), 2)
            self.assertIn("mods/automodpack-5.0.0-rc.4.jar", full_lists[1])

    def test_delete_failure_prevents_manifest_publication(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_builds(root)
            commands = []
            previous = {"removed.txt": entry(b"old")}

            def fake_run(args, env, *, capture=False, check=True):
                commands.append(args)
                if capture:
                    command = args[-1]
                    if "deploy_server_manifest.json" in command:
                        return type("Result", (), {"returncode": 0, "stdout": json.dumps(previous), "stderr": ""})()
                    if "deploy_client_manifest.json" in command:
                        return type("Result", (), {"returncode": 0, "stdout": "{}", "stderr": ""})()
                if args[-1].startswith("rm -f"):
                    raise RuntimeError("delete failed")
                return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

            with patch.object(deploy_rsync, "_run", side_effect=fake_run):
                with self.assertRaisesRegex(RuntimeError, "delete failed"):
                    deploy_rsync.deploy("host", "user", "22", "/srv/minecraft", "secret", host_key=HOST_KEY, project_root=root)
            self.assertFalse(any(command[-1].startswith("mv -f") for command in commands))


if __name__ == "__main__":
    unittest.main()
