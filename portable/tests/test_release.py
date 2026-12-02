import io
import json
import base64
from hashlib import sha256
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from manager import Installation, LEGACY_RUNTIME_SHA256, atomic_json, latest_release, read_json, safe_unpack, verify_manifest, version_tuple
from download import download


class ReleaseTests(unittest.TestCase):
    def test_public_release_page_when_api_rate_limited(self):
        api = "https://api.github.com/repos/owner/project/releases/latest"
        response = Mock()
        response.geturl.return_value = "https://github.com/Owner/project/releases/tag/v0.2.1"
        with patch("manager.fetch", side_effect=HTTPError(api, 403, "rate limit exceeded", {}, None)), \
             patch("manager.urlopen") as open_release_page:
            open_release_page.return_value.__enter__.return_value = response
            release = latest_release("owner/project")
            self.assertEqual(open_release_page.call_args.args[0].full_url, "https://github.com/owner/project/releases/latest")
            self.assertEqual(release["tag_name"], "v0.2.1")
            self.assertEqual(release["assets"][0]["browser_download_url"],
                             "https://github.com/owner/project/releases/download/v0.2.1/release-manifest.json")
            response.geturl.return_value = "https://github.com/different/project/releases/tag/v0.2.1"
            with self.assertRaisesRegex(ValueError, "configured repository"):
                latest_release("owner/project")

    def test_malformed_configuration_reports_file_and_preserves_content(self):
        for name, value in (("settings", []), ("settings", {"port": "8188"}), ("active", {}),
                            ("active", {"active": "0.1.5", "pending": "bad-release"})):
            with self.subTest(name=name, value=value), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "data" / f"{name}.json"
                atomic_json(path, value)
                original = path.read_bytes()
                with self.assertRaisesRegex(ValueError, rf"{name}\.json"):
                    Installation(temp)
                self.assertEqual(path.read_bytes(), original)

    def test_selected_checkpoint_is_registered_in_comfy_model_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            checkpoint = root / "shared model.safetensors"
            checkpoint.touch()
            atomic_json(root / "data/settings.json", {"model_path": str(checkpoint)})
            node = root / "versions/0.1.5/UnlimitedSVGNative/__init__.py"
            node.parent.mkdir(parents=True)
            node.touch()
            paths = Installation(root).yaml("0.1.5").read_text(encoding="utf-8")
            self.assertIn(f'unlimited_svg_file: "{checkpoint.as_posix()}"', paths)
            self.assertIn(f'unlimited_svg: "{root.as_posix()}"', paths)

    def test_rollback_refuses_missing_runtime_without_changing_active_release(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = {"active": "0.1.4", "previous": "0.1.3"}
            atomic_json(root / "data/active.json", state)
            app = Installation(root)
            node = app.versions / "0.1.3/UnlimitedSVGNative/__init__.py"
            node.parent.mkdir(parents=True)
            node.touch()
            atomic_json(node.parent.parent / "runtime-state.json", {"sha256": "b" * 64})
            runtime = app.runtime_for("0.1.3")
            with self.assertRaisesRegex(FileNotFoundError, "runtime for release 0.1.3"):
                app.rollback()
            self.assertEqual(read_json(app.state_path), state)
            for component in ("python_embeded/python.exe", "ComfyUI/main.py"):
                path = runtime / component
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            self.assertIn("Rolled back to 0.1.3", app.rollback())

    def test_runtime_stage_replaces_incomplete_version_and_reports_failed_extract(self):
        runtime_spec = read_json(Path(__file__).resolve().parents[1] / "runtime.json")
        with tempfile.TemporaryDirectory() as temp:
            app = Installation(temp)
            version_root = app.root / "runtime_versions" / runtime_spec["sha256"]
            version_root.mkdir(parents=True)
            (version_root / "sentinel").touch()

            def start(args, **_):
                if args[0] == "tar.exe":
                    runtime = Path(args[-1]) / "ComfyUI_windows_portable"
                    for component in ("python_embeded/python.exe", "ComfyUI/main.py"):
                        path = runtime / component
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.touch()

            with patch("manager.download", return_value="archive"), patch("manager.subprocess.run",
                    side_effect=subprocess.CalledProcessError(1, ["tar.exe"])):
                with self.assertRaisesRegex(RuntimeError, "extract"):
                    app.stage_runtime(runtime_spec)
            with patch("manager.download", return_value="archive"), patch("manager.subprocess.run", side_effect=start):
                app.stage_runtime(runtime_spec)
            self.assertTrue(app.runtime_ready(version_root / "ComfyUI_windows_portable"))
            self.assertTrue(next(version_root.parent.glob("*.invalid-*")).joinpath("sentinel").is_file())

    def test_damaged_update_cache_can_be_replaced_without_overwriting_a_user_asset(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "release.zip"
            path.write_bytes(b"broken")
            good = b"verified"
            digest = sha256(good).hexdigest()
            with patch("download._request", return_value=io.BytesIO(good)) as request:
                with self.assertRaises(ValueError):
                    download("https://example.com/archive", path, len(good), digest)
                request.assert_not_called()
                self.assertEqual(path.read_bytes(), b"broken")
                download("https://example.com/archive", path, len(good), digest, replace_invalid_cache=True)
                self.assertEqual(path.read_bytes(), good)
                self.assertEqual(next(path.parent.glob("release.zip.invalid-*")).read_bytes(), b"broken")

    def test_explicit_retry_can_reselect_a_locally_bundled_release(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            atomic_json(root / "portable/deployment.json", {"version": "0.1.3"})
            atomic_json(root / "data/active.json", {"active": "0.1.2", "failed": "0.1.3"})
            app = Installation(root)
            node = app.versions / "0.1.3/UnlimitedSVGNative/__init__.py"
            node.parent.mkdir(parents=True)
            node.touch()
            self.assertIn("0.1.3 will be retried", app.retry_bundled())
            self.assertEqual(read_json(app.state_path), {"active": "0.1.2"})

    def test_download_checks_explicit_official_file_before_reusing_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = root / "Shared models"
            snapshot.mkdir()
            model = read_json(Path(__file__).resolve().parents[1] / "model.json")
            for name in model["files"]:
                (snapshot / name).write_bytes(b"fake")
            atomic_json(root / "data/settings.json", {"model_path": str(snapshot / "model-00001-of-000001.safetensors")})
            app = Installation(root)
            with patch("manager.download") as transfer:
                with self.assertRaisesRegex(ValueError, "failed SHA-256"):
                    app.model_download()
                transfer.assert_not_called()

    def test_runtime_overlay_keeps_base_and_uses_versioned_runtime_for_new_nodes(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Installation(temp)
            self.assertEqual(app.base_runtime_digest(), LEGACY_RUNTIME_SHA256)
            base_digest, newer_digest = "a" * 64, "b" * 64
            atomic_json(app.runtime.parent / "runtime-state.json", {"sha256": base_digest})
            atomic_json(app.versions / "0.1.1/runtime-state.json", {"sha256": base_digest})
            atomic_json(app.versions / "0.1.2/runtime-state.json", {"sha256": newer_digest})
            self.assertEqual(app.runtime_for("0.1.0"), app.runtime)
            self.assertEqual(app.runtime_for("0.1.1"), app.runtime)
            self.assertEqual(app.runtime_for("0.1.2"), app.root / "runtime_versions" / newer_digest / app.runtime.name)

    def test_retry_replaces_stale_candidate_and_checks_it_before_launch(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        signing_key = Ed25519PrivateKey.generate()
        public = base64.b64encode(signing_key.public_key().public_bytes_raw()).decode()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            atomic_json(root / "data/settings.json", {"github_repository": "owner/project", "release_public_key": public})
            atomic_json(root / "data/active.json", {"active": "0.1.0", "failed": "0.2.0"})
            app = Installation(root)
            archive = app.data / "cache/0.2.0.zip"
            entry = "UnlimitedSVGNative/__init__.py"
            stale = app.versions / "0.2.0" / entry
            stale.parent.mkdir(parents=True)
            stale.write_bytes(b"stale")
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr(entry, b"signed")
            payload = json.dumps({"schema": 1, "platform": "windows-x64", "repository": "owner/project", "version": "0.2.0",
                "runtime_sha256": read_json(Path(__file__).resolve().parents[1] / "runtime.json")["sha256"],
                "asset": {"name": "unlimited-svg-node.zip", "size": archive.stat().st_size, "sha256": sha256(archive.read_bytes()).hexdigest()}}).encode()
            release = json.dumps({"tag_name": "v0.2.0", "assets": [
                {"name": name, "browser_download_url": f"https://example.com/{name}"}
                for name in ("release-manifest.json", "release-manifest.sig", "unlimited-svg-node.zip")
            ]})
            with patch("manager.fetch", side_effect=OSError("offline")):
                with self.assertRaises(OSError):
                    app.check(install=True, retry=True)
            self.assertEqual(read_json(app.state_path)["failed"], "0.2.0")
            with patch("manager.fetch", side_effect=[release, payload, base64.b64encode(signing_key.sign(payload))]), patch("manager.download", return_value=archive):
                self.assertIn("Staged 0.2.0", app.check(install=True, retry=True))
            self.assertEqual(stale.read_bytes(), b"signed")
            self.assertEqual(read_json(app.state_path), {"active": "0.1.0", "pending": "0.2.0"})
            stale.write_bytes(b"edited")
            process = Mock()
            process.wait.return_value = 0
            with patch.object(app, "launch", return_value=(process, "http://127.0.0.1")) as launch:
                self.assertTrue(app.start(offline=True))
                launch.assert_called_once_with("0.1.0", True)
            self.assertEqual(read_json(app.state_path), {"active": "0.1.0", "failed": "0.2.0"})

    def test_packaged_node_does_not_include_local_files(self):
        package = Path("dist/unlimited-svg-node.zip")
        if not package.is_file():
            self.skipTest("Build the publication archive first")
        with zipfile.ZipFile(package) as archive:
            names = [name.casefold() for name in archive.namelist()]
        self.assertTrue(any(name.endswith("/unlimited_svg/engine.py") for name in names))
        self.assertFalse(any("roadmap.md" in name or ".local/" in name or name.endswith(".safetensors") for name in names))

    def test_paths_and_persistent_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            node = root / "versions" / "0.1.0" / "UnlimitedSVGNative" / "__init__.py"
            node.parent.mkdir(parents=True)
            node.touch()
            settings = {"model_path": "shared models/共享", "comfy_model_root": "all models"}
            atomic_json(root / "data/settings.json", settings)
            app = Installation(root)
            yaml = app.yaml("0.1.0").read_text(encoding="utf-8")
            self.assertIn("shared models/共享", yaml)
            self.assertIn("text_encoders: text_encoders", yaml)
            self.assertEqual(read_json(root / "data/settings.json"), settings)
            self.assertGreater(version_tuple("v0.10.0"), version_tuple("0.2.5"))

    def test_archive_requires_managed_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            for bad in ("../outside", "../../ROADMAP.MD", "C:/absolute.txt", "root/ROADMAP.MD"):
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as archive:
                    archive.writestr(bad, b"example")
                buffer.seek(0)
                with self.assertRaises(ValueError):
                    safe_unpack(buffer, path)
            self.assertFalse(list(path.iterdir()))

    def test_release_identity_and_signature(self):
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        except ImportError:
            self.skipTest("The portable runtime supplies cryptography")
        signing_key = Ed25519PrivateKey.generate()
        public = base64.b64encode(signing_key.public_key().public_bytes_raw()).decode()
        manifest = {"schema": 1, "platform": "windows-x64", "repository": "owner/project", "version": "0.2.0",
                    "runtime_sha256": "b" * 64,
                    "asset": {"name": "unlimited-svg-node.zip", "size": 64, "sha256": "a" * 64}}
        payload = json.dumps(manifest).encode()
        signature = base64.b64encode(signing_key.sign(payload))
        self.assertEqual(verify_manifest(payload, signature, public, "owner/project"), manifest)
        with self.assertRaises(InvalidSignature):
            verify_manifest(payload.replace(b"0.2.0", b"0.3.0"), signature, public, "owner/project")
        with self.assertRaises(ValueError):
            verify_manifest(payload, signature, public, "other/project")

    def test_failed_candidate_leaves_previous_release_and_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = {"model_path": "existing models/共享"}
            atomic_json(root / "data/settings.json", settings)
            atomic_json(root / "data/active.json", {"active": "0.1.0", "pending": "0.2.0"})
            app = Installation(root)

            class HealthyProcess:
                def wait(self):
                    return 0

            with patch.object(app, "launch", side_effect=[RuntimeError("broken candidate"), (HealthyProcess(), "http://127.0.0.1:8188")]) as launch:
                self.assertTrue(app.start(offline=True))
            self.assertEqual([call.args[0] for call in launch.call_args_list], ["0.2.0", "0.1.0"])
            self.assertEqual(read_json(root / "data/active.json"), {"active": "0.1.0", "failed": "0.2.0"})
            self.assertEqual(read_json(root / "data/settings.json"), settings)

    def test_newer_installer_overlay_uses_trial_and_preserves_shared_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            atomic_json(root / "portable/deployment.json", {"version": "0.2.0"})
            atomic_json(root / "data/active.json", {"active": "0.1.0"})
            settings = {"model_path": "existing models/共享"}
            atomic_json(root / "data/settings.json", settings)
            app = Installation(root)
            process = Mock()
            process.wait.return_value = 0
            with patch.object(app, "launch", return_value=(process, "http://127.0.0.1")) as launch, patch.object(app, "open_browser") as browser:
                self.assertTrue(app.start(offline=True))
                launch.assert_called_once_with("0.2.0", False)
                browser.assert_called_once_with("http://127.0.0.1")
            self.assertEqual(read_json(root / "data/active.json"), {"active": "0.2.0", "previous": "0.1.0"})
            self.assertEqual(read_json(root / "data/settings.json"), settings)


if __name__ == "__main__":
    unittest.main()
