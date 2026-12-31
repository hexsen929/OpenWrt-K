import ast
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from build_helper.utils.upstream import (create_tuic_package, ensure_line_after_unique, normalize_vlmcsd, refresh_feed_refs, relocate_package_includes,
                                        remove_package_duplicates, stable_version, update_lucky,
                                        update_source_package)


class UpstreamUpdateTests(unittest.TestCase):
    def test_passwall_hook_insert_ignores_changed_neighboring_log_line(self):
        command = '\t[ ! -r /usr/libexec/openwrt-k-passwall-tailscale ] || /bin/sh /usr/libexec/openwrt-k-passwall-tailscale'
        marker = '\tstart_crontab "$1"'
        for trailing in ['\techolog "运行完成！\\n"\n', '\tlog 0 "$(i18n "Running complete!")\\n"\n']:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'app.sh'
                path.write_text('start() {\n\tif true; then\n\t\t:\n\tfi\n\tstart_crontab "$1"\n' + trailing + '}\n')
                self.assertTrue(ensure_line_after_unique(path, marker, command))
                updated = path.read_text()
                self.assertIn(marker + '\n' + command, updated)
                self.assertFalse(ensure_line_after_unique(path, marker, command))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'app.sh'
            path.write_text('start() {\n\tlog done\n}\n')
            with self.assertRaises(ValueError):
                ensure_line_after_unique(path, marker, command)

    def test_relocated_feed_recipe_can_load_its_build_helpers(self):
        make = shutil.which("gmake") or shutil.which("make")
        self.assertIsNotNone(make)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recipe = root / "package/cmzj_packages/frp"
            recipe.mkdir(parents=True)
            helpers = {
                "feeds/packages/lang/golang/golang-package.mk": "GO_HELPER:=loaded",
                "feeds/packages/lang/rust/rust-package.mk": "RUST_HELPER:=loaded",
                "feeds/luci/luci.mk": "LUCI_HELPER:=loaded",
            }
            for path, value in helpers.items():
                helper = root / path
                helper.parent.mkdir(parents=True, exist_ok=True)
                helper.write_text(value + "\n")
            original = "include ../../lang/golang/golang-package.mk\ninclude ../../../lang/rust/rust-package.mk\ninclude ../../luci.mk\ncheck:\n\t@test '$(GO_HELPER) $(RUST_HELPER) $(LUCI_HELPER)' = 'loaded loaded loaded'\n"
            (recipe / "Makefile").write_text(original)
            broken = subprocess.run([make, "-s", "check", f"TOPDIR={root}"], cwd=recipe, capture_output=True, text=True)
            self.assertNotEqual(broken.returncode, 0)
            fixed = relocate_package_includes(original)
            self.assertEqual(relocate_package_includes(fixed), fixed)
            (recipe / "Makefile").write_text(fixed)
            result = subprocess.run([make, "-s", "check", f"TOPDIR={root}"], cwd=recipe, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_package_local_includes_are_preserved(self):
        original = "include ../common.mk\ninclude $(INCLUDE_DIR)/package.mk\n# include ../../lang/golang/golang-package.mk\n"
        self.assertEqual(relocate_package_includes(original), original)

    def test_local_luci_packages_are_visible_to_metadata_scan(self):
        for path in Path("packages").glob("*/Makefile"):
            content = path.read_text()
            if "luci.mk" in content:
                self.assertIn("BuildPackage", content, str(path))

    def test_project_and_generator_defaults_do_not_restore_commit_pins(self):
        for path in Path("config").rglob("*.config"):
            self.assertIsNone(re.search(r"^EXT_PACKAGES_COMMIT\[", path.read_text(), re.MULTILINE), str(path))
            if path.name == "source_pins.config":
                self.assertIsNone(re.search(r"^[^#\n]+_commit=.+", path.read_text(), re.MULTILINE), str(path))

    def test_release_validation(self):
        self.assertEqual(stable_version({"tag_name": "app/v4.2.0"}, "app/v"), "4.2.0")
        for release in ({"tag_name": "v1.0", "prerelease": True}, {"tag_name": "v1.0", "draft": True},
                        {"tag_name": "v1.0$(bad)"}, {"tag_name": "release-1.0"}):
            with self.assertRaises(ValueError):
                stable_version(release)

    def test_feed_snapshot_becomes_compatible_rolling_branch(self):
        old = "# preserve this comment\nsrc-git packages https://example/packages.git^oldsha\nsrc-git luci https://example/luci.git;old-branch\n"
        new = refresh_feed_refs(old, "openwrt-25.12")
        self.assertIn("# preserve this comment", new)
        self.assertNotIn("oldsha", new)
        self.assertNotIn("old-branch", new)
        self.assertEqual(new.count(";openwrt-25.12"), 2)

    def test_source_version_url_hash_and_release_change_together(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Makefile"
            path.write_text("PKG_VERSION:=1.0\nPKG_RELEASE:=7\nPKG_HASH:=old\nPKG_SOURCE_URL:=old\n")
            urls = []
            def checksum(url):
                urls.append(url)
                return "a" * 64
            record = update_source_package(path, {"repository": "example/app"}, {"tag_name": "v9.8.7"}, checksum)
            self.assertEqual(urls, ["https://codeload.github.com/example/app/tar.gz/v9.8.7"])
            self.assertIn("PKG_VERSION:=9.8.7", path.read_text())
            self.assertIn("PKG_RELEASE:=1", path.read_text())
            self.assertIn("PKG_HASH:=" + "a" * 64, path.read_text())
            self.assertEqual(record["version"], "9.8.7")

    def test_source_ref_recipe_uses_new_tag_without_old_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Makefile"
            path.write_text("PKG_VERSION:=1.0\nPKG_RELEASE:=1\nPKG_HASH:=old\nPKG_SOURCE_URL:=old\nPKG_SOURCE_VERSION:=oldsha\nPKG_SOURCE_URL_FILE:=$(PKG_SOURCE_VERSION)\n")
            update_source_package(path, {"repository": "example/dns", "tag_prefix": "Release", "ref_variable": "PKG_SOURCE_VERSION"},
                                  {"tag_name": "Release49.0"}, lambda _: "b" * 64)
            self.assertIn("PKG_SOURCE_VERSION:=Release49.0", path.read_text())
            self.assertNotIn("oldsha", path.read_text())

    def test_lucky_tracks_release_and_requires_published_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Makefile"
            original = "PKG_VERSION:=2.0\nPKG_SOURCE:=lucky_$(PKG_VERSION)_Linux_$(LUCKY_ARCH).tar.gz\nPKG_SOURCE_URL:=old\nPKG_HASH:=skip\n/etc/config/lucky\nendef\n"
            path.write_text(original)
            release = {"tag_name": "v8.0.0", "assets": [{"name": "lucky_8.0.0_Linux_x86_64.tar.gz", "digest": "sha256:" + "c" * 64}]}
            update_lucky(path, release)
            self.assertIn("PKG_VERSION:=8.0.0", path.read_text())
            self.assertNotIn("PKG_HASH:=skip", path.read_text())
            self.assertIn("LUCKY_RELEASE_HASH_x86_64:=" + "c" * 64, path.read_text())
            self.assertIn("/etc/config/lucky.daji/", path.read_text())
            path.write_text(original)
            release["assets"][0]["digest"] = None
            with self.assertRaises(ValueError):
                update_lucky(path, release)

    def test_tuic_is_created_without_pinning_a_removed_package_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            release = {"tag_name": "v7.0.0", "assets": [{"name": "tuic-client-x86_64-linux-musl", "digest": "sha256:" + "d" * 64}]}
            create_tuic_package(Path(directory), release)
            content = (Path(directory) / "Makefile").read_text()
            self.assertIn("PKG_VERSION:=7.0.0", content)
            self.assertIn("d" * 64, content)
            self.assertNotIn("HASH:=skip", content)

    def test_latest_provider_wins_and_explicit_theme_beats_old_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def recipe(name, content):
                path = root / name
                path.mkdir(parents=True)
                (path / "Makefile").write_text(content)
                return path
            feed = recipe("feed/sing-box", "define Package/sing-box\nendef\n")
            old = recipe("old/sing-box", "define Package/sing-box\nendef\n")
            current = recipe("new/sing-box", "define Package/sing-box\nendef\n")
            theme = recipe("luci-theme-argon", "include ../../luci.mk\n")
            old_theme = recipe("old/luci-theme-argon", "include ../../luci.mk\n")
            removed = remove_package_duplicates([(root / "feed", -1), (theme, 0), (root / "old", 0), (root / "new", 0)], {"sing-box", "luci-theme-argon"})
            self.assertFalse(feed.exists())
            self.assertFalse(old.exists())
            self.assertFalse(old_theme.exists())
            self.assertTrue(current.exists())
            self.assertTrue(theme.exists())
            self.assertEqual(len(removed), 3)

    def test_vlmcsd_normalization_preserves_upstream_release(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Makefile"
            path.write_text("PKG_VERSION:=svn9999\nPKG_RELEASE:=5\nPKG_SOURCE:=vlmcsd.tar.gz\nPKG_SOURCE_URL:=https://example/tar.gz/$(PKG_VERSION)?\n\trm $(PKG_BUILD_DIR)/GNUmakefile\n")
            normalize_vlmcsd(path)
            content = path.read_text()
            self.assertIn("PKG_VERSION:=9999", content)
            self.assertIn("PKG_RELEASE:=5", content)
            self.assertIn("/tar.gz/svn$(PKG_VERSION)?", content)
            self.assertIn("\trm -f ", content)

    def test_compatibility_patch_is_repeatable_and_rejects_unrelated_changes(self):
        # Load only this function to avoid GitHub Actions initialization on a developer machine.
        import subprocess
        source = Path("build_helper/utils/utils.py").read_text()
        function = next(node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef) and node.name == "apply_patch")
        namespace = {"subprocess": subprocess}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "apply_patch", "exec"), namespace)
        patch = "--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "file"
            path.write_text("old\n")
            self.assertTrue(namespace["apply_patch"](patch, directory))
            self.assertTrue(namespace["apply_patch"](patch, directory))
            path.write_text("unrelated\n")
            self.assertFalse(namespace["apply_patch"](patch, directory))
            self.assertEqual(path.read_text(), "unrelated\n")


if __name__ == "__main__":
    unittest.main()

