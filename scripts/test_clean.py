"""Regressões da retenção de builds: python3 -m unittest discover -s scripts -p 'test_clean.py'."""

import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import clean


class BuildRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.dist = self.root / "backend" / "dist"
        self.dist.mkdir(parents=True)
        self.patch = patch.multiple(clean, ROOT=self.root, DIST=self.dist)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def file(self, name):
        path = self.dist / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture")
        return path

    def test_latest_existing_build_survives_project_version_bump(self):
        self.file("notisbook-0.9.0-py3-none-any.whl")
        self.file("notisbook-0.10.0-py3-none-any.whl")
        self.assertEqual(clean.latest_build_version("0.11.0"), "0.10.0")

    def test_local_build_can_be_latest(self):
        self.file("notisbook-0.20.0.tar.gz")
        self.file("local-0.21.0/notisbook-0.21.0-py3-none-any.whl")
        self.assertEqual(clean.latest_build_version("0.20.0"), "0.21.0")

    def test_cleanup_removes_old_builds_and_keeps_latest_and_protected(self):
        old = [
            self.file("notisbook-0.20.0.tar.gz"),
            self.file("constraints-0.20.0.txt"),
            self.file("release-notes-v0.20.0.md"),
        ]
        self.file("local-0.20.0/install.sh")
        old.append(self.dist / "local-0.20.0")
        kept = [
            self.file("notisbook-0.21.0-py3-none-any.whl"),
            self.file("notisbook-0.21.0.tar.gz"),
            self.file("constraints-0.21.0.txt"),
            self.file("local-0.21.0/install.sh"),
            self.file("local-preview/install.sh"),
            self.file("notislake/storage.tar.gz"),
            self.file("SHA256SUMS"),
        ]
        targets = [clean.Target("builds", paths=clean.stale_dist_files("0.21.0"))]
        clean.apply_policy(targets, (set(), set()))
        for target in targets:
            target.remove()
        self.assertTrue(all(not path.exists() for path in old))
        self.assertTrue(all(path.exists() for path in kept))

    def test_tracked_old_local_build_is_protected(self):
        tracked = self.file("local-0.20.0/install.sh")
        directory = tracked.parent
        targets = [clean.Target("builds", paths=clean.stale_dist_files("0.21.0"))]
        clean.apply_policy(targets, (
            {tracked.relative_to(self.root).as_posix()},
            {directory.relative_to(self.root).as_posix()},
        ))
        self.assertEqual(targets, [])
        self.assertTrue(tracked.exists())

    def test_no_build_uses_project_version(self):
        self.assertEqual(clean.latest_build_version("0.21.0"), "0.21.0")


class DeepConfirmationTests(unittest.TestCase):
    def test_deep_uses_only_general_confirmation(self):
        cases = [
            # yes, dry_run, skip_uv, accepted, has_targets
            (False, False, False, True, True),
            (False, False, False, False, True),
            (True, False, False, True, True),
            (False, True, False, True, True),
            (False, False, True, True, True),
            (False, False, False, True, False),
        ]
        for yes, dry_run, skip_uv, accepted, has_targets in cases:
            with self.subTest(case=(yes, dry_run, skip_uv, accepted, has_targets)), ExitStack() as stack:
                target = Mock(label="fixture")
                args = SimpleNamespace(deep=True, yes=yes, dry_run=dry_run, skip_uv=skip_uv)
                mocks = {
                    "parse_args": Mock(return_value=args),
                    "read_version": Mock(return_value="0.21.0"),
                    "latest_build_version": Mock(return_value="0.21.0"),
                    "tracked_paths": Mock(return_value=(set(), set())),
                    "default_targets": Mock(return_value=[target] if has_targets else []),
                    "deep_path_targets": Mock(return_value=[]),
                    "apply_policy": Mock(),
                    "print_list": Mock(),
                    "uv_target": Mock(return_value=("/mock/cache", 0, False)),
                    "confirm": Mock(return_value=accepted),
                    "run_command": Mock(),
                }
                stack.enter_context(patch.multiple(clean, **mocks))
                stack.enter_context(redirect_stdout(StringIO()))
                self.assertEqual(clean.main(), 0)
                self.assertEqual(mocks["confirm"].call_count, int(not yes and not dry_run))
                should_clean = not dry_run and (yes or accepted)
                self.assertEqual(target.remove.call_count, int(should_clean and has_targets))
                if should_clean and not skip_uv:
                    mocks["run_command"].assert_called_once_with(["uv", "cache", "clean"])
                else:
                    mocks["run_command"].assert_not_called()
                self.assertEqual(mocks["uv_target"].call_count, int(not skip_uv))


if __name__ == "__main__":
    unittest.main()
