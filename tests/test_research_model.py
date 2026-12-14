import os
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from grephopper.research_model import PROFILES, ResearchModel, resolve


class ResearchProfiles(unittest.TestCase):
    http = {
        "GREPHOPPER_LLM_MODEL": "other",
        "GREPHOPPER_LLM_URL": "https://example.invalid/chat/completions",
        "GREPHOPPER_LLM_KEY": "unused-secret",
    }

    def test_explicit_cloud_selection_and_legacy_default(self):
        self.assertCountEqual(PROFILES, ["astra-low", "terra-low", "qwen-local"])
        cases = [
            (None, None),
            ("astra-low", ResearchModel("astra-low", "codex", "gpt-6.3-astra", "low")),
            ("terra-low", ResearchModel("terra-low", "codex", "gpt-6.1-terra", "low")),
        ]
        for env in ({}, self.http, {**self.http, "GREPHOPPER_MLX_DIR": "/missing"}):
            with patch.dict(os.environ, env, clear=True):
                for profile, expected in cases:
                    with self.subTest(profile=profile, settings=list(env)):
                        self.assertEqual(resolve(profile), expected)
                        self.assertEqual(dict(os.environ), env)

    def test_local_uses_installed_directory_and_resolves_links(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "model"
            root.mkdir()
            (root / "config.json").write_text("{}")
            alias = Path(tmp) / "alias"
            alias.symlink_to(root, target_is_directory=True)
            for path in (root, alias):
                env = {**self.http, "GREPHOPPER_MLX_DIR": str(path)}
                with self.subTest(path=path), patch.dict(os.environ, env, clear=True):
                    self.assertEqual(
                        resolve("qwen-local"),
                        ResearchModel("qwen-local", "mlx", str(root.resolve())),
                    )
                    self.assertEqual(dict(os.environ), env)

    def test_local_fails_without_configuration_even_with_http(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            file = root / "file"
            file.touch()
            for path in (None, "", root / "missing", file, root):
                env = self.http.copy()
                if path is not None:
                    env["GREPHOPPER_MLX_DIR"] = str(path)
                with self.subTest(path=path), patch.dict(os.environ, env, clear=True):
                    with self.assertRaisesRegex(ValueError, "GREPHOPPER_MLX_DIR"):
                        resolve("qwen-local")

    def test_rejects_unrecognized_profile(self):
        for profile in ("", "astra-high", "terra", "gpt-6.3-astra", "qwen-local "):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                resolve(profile)

    def test_selection_is_immutable_and_cache_identity_tracks_settings(self):
        selection = resolve("astra-low")
        with self.assertRaises(FrozenInstanceError):
            selection.effort = "high"
        self.assertEqual(selection.identity, resolve("astra-low").identity)
        for field in ("provider", "model", "effort"):
            with self.subTest(field=field):
                other = replace(selection, **{field: "different"})
                self.assertNotEqual(selection.identity, other.identity)
