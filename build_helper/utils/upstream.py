"""Resolve current upstream releases once per build, retaining download verification."""
import hashlib
import re
import shutil
import urllib.request
from pathlib import Path
from typing import Callable


def stable_version(release: dict, prefix: str = "v") -> str:
    tag = release.get("tag_name", "")
    if release.get("draft") or release.get("prerelease") or not tag.startswith(prefix):
        raise ValueError(f"不是预期的稳定版 Release: {tag}")
    version = tag[len(prefix):]
    if not re.fullmatch(r"[0-9][A-Za-z0-9.+_-]*", version):
        raise ValueError(f"无法使用上游版本号: {tag}")
    return version


def refresh_feed_refs(content: str, branch: str) -> str:
    if not re.fullmatch(r"openwrt-[0-9]{2}\.[0-9]{2}", branch):
        raise ValueError(f"无效的兼容软件源分支: {branch}")
    lines = []
    for line in content.splitlines():
        match = re.match(r"^(\s*src-git(?:-full)?\s+\S+\s+)(\S+)(.*)$", line)
        if match:
            url = re.split(r"[;^]", match[2], maxsplit=1)[0]
            line = f"{match[1]}{url};{branch}{match[3]}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def relocate_package_includes(content: str) -> str:
    """Keep feed helper includes valid after a recipe is moved to cmzj_packages."""
    pattern = r"^(\s*(?:-?include|sinclude)\s+)(?:\.\./)+(luci\.mk|lang/(?:golang|rust|python|node)/[^\s]+\.mk)(\s*(?:#.*)?)$"
    def replace(match: re.Match) -> str:
        helper = match[2]
        target = "luci/luci.mk" if helper == "luci.mk" else f"packages/{helper}"
        return f"{match[1]}$(TOPDIR)/feeds/{target}{match[3]}"
    return re.sub(pattern, replace, content, flags=re.MULTILINE)


def ensure_line_after_unique(path: Path, marker: str, inserted_line: str) -> bool:
    """Add one stable startup hook independently of adjacent upstream log text."""
    content = path.read_text(encoding="utf-8")
    lines = content.splitlines(keepends=True)
    indices = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == marker]
    if len(indices) != 1:
        raise ValueError(f"预期唯一启动锚点 {marker!r}，实际找到 {len(indices)} 个")
    index = indices[0]
    if index + 1 < len(lines) and lines[index + 1].rstrip("\r\n") == inserted_line:
        return False
    if any(line.rstrip("\r\n") == inserted_line for line in lines):
        raise ValueError("兼容启动命令已存在于其他位置")
    ending = "\r\n" if lines[index].endswith("\r\n") else "\n"
    lines.insert(index + 1, inserted_line + ending)
    path.write_text("".join(lines), encoding="utf-8")
    return True


def set_make_value(content: str, key: str, value: str) -> str:
    pattern = rf"^{re.escape(key)}\s*:?=.*$"
    updated, count = re.subn(pattern, lambda _: f"{key}:={value}", content, count=1, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"软件包未定义 {key}，请检查新版打包结构")
    return updated


def package_names(makefile: Path) -> set[str]:
    content = makefile.read_text(encoding="utf-8", errors="ignore")
    pkg = re.search(r"^PKG_NAME\s*:?=\s*([^\s$]+)", content, re.MULTILINE)
    if pkg:
        content = content.replace("$(PKG_NAME)", pkg[1])
    names = set(re.findall(r"^define Package/([^/\s$]+)\s*$", content, re.MULTILINE))
    names.update(re.findall(r"\$\(call BuildPackage,([^\s$(),]+)\)", content))
    if makefile.parent.name.startswith("luci-") and "luci.mk" in content:
        names.add(makefile.parent.name)
    return names


def remove_package_duplicates(providers: list[tuple[Path, int]], selected: set[str]) -> list[str]:
    """Dedicated packages win over bundles; later bundles win over earlier bundles/feeds."""
    records = []
    for order, (root, priority) in enumerate(providers):
        if not root.is_dir():
            continue
        for makefile in sorted(root.rglob("Makefile")):
            names = package_names(makefile) & selected
            if names:
                direct = int(makefile.parent == root and priority >= 0)
                records.append((makefile.parent, names, (priority + direct, order)))
    winners = {}
    for directory, names, rank in records:
        for name in names:
            if name not in winners or rank > winners[name][1]:
                winners[name] = (directory, rank)
    removed = []
    for directory, names, _rank in records:
        losing = {name for name in names if winners[name][0] != directory}
        if not losing:
            continue
        if losing != names:
            raise ValueError(f"软件包目录部分冲突，请检查来源: {directory}: {sorted(losing)}")
        if directory.exists():
            shutil.rmtree(directory)
            removed.append(str(directory))
    return removed


def normalize_vlmcsd(makefile: Path) -> None:
    content = makefile.read_text(encoding="utf-8")
    version = re.search(r"^PKG_VERSION:=svn([0-9]+)$", content, re.MULTILINE)
    if version:
        content = set_make_value(content, "PKG_VERSION", version[1])
        content = content.replace("/tar.gz/$(PKG_VERSION)", "/tar.gz/svn$(PKG_VERSION)")
        if "PKG_BUILD_DIR:=" not in content:
            content = content.replace("PKG_SOURCE:=", "PKG_BUILD_DIR:=$(BUILD_DIR)/$(PKG_NAME)-svn$(PKG_VERSION)\nPKG_SOURCE:=", 1)
    content = content.replace("\trm $(PKG_BUILD_DIR)/GNUmakefile", "\trm -f $(PKG_BUILD_DIR)/GNUmakefile")
    makefile.write_text(content, encoding="utf-8")


def archive_sha256(url: str) -> str:
    digest = hashlib.sha256()
    request = urllib.request.Request(url, headers={"User-Agent": "OpenWrt-K-builder"})
    with urllib.request.urlopen(request, timeout=60) as response:
        while chunk := response.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def update_source_package(makefile: Path, spec: dict, release: dict,
                          checksum: Callable[[str], str] = archive_sha256) -> dict:
    version = stable_version(release, spec.get("tag_prefix", "v"))
    tag = release["tag_name"]
    if not re.fullmatch(r"[A-Za-z0-9._/+~-]+", tag):
        raise ValueError(f"无法使用上游标签: {tag}")
    base = f"https://codeload.github.com/{spec['repository']}/tar.gz"
    url = f"{base}/{tag}"
    digest = checksum(url)
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError(f"未取得源码校验值: {url}")
    content = makefile.read_text(encoding="utf-8")
    old = re.search(r"^PKG_VERSION:=(.*)$", content, re.MULTILINE)
    content = set_make_value(content, "PKG_VERSION", version)
    content = set_make_value(content, "PKG_HASH", digest)
    if spec.get("ref_variable"):
        key = spec["ref_variable"]
        content = set_make_value(content, key, tag)
        content = set_make_value(content, "PKG_SOURCE_URL", base)
        content = set_make_value(content, "PKG_SOURCE_URL_FILE", f"$({key})")
    else:
        # The version remains a Make variable so the archive and build directory agree.
        prefix = spec.get("tag_prefix", "v")
        content = set_make_value(content, "PKG_SOURCE_URL", f"{base}/{prefix}$(PKG_VERSION)?")
    if old and old[1] != version:
        content = set_make_value(content, "PKG_RELEASE", "1")
    makefile.write_text(content, encoding="utf-8")
    return {"repository": spec["repository"], "version": version, "tag": tag, "sha256": digest, "url": url}


def release_asset_hashes(release: dict, pattern: str, architectures: set[str]) -> dict[str, str]:
    hashes = {}
    for asset in release.get("assets", []):
        match = re.fullmatch(pattern, asset.get("name", ""))
        if not match or match[1] not in architectures:
            continue
        digest = asset.get("digest") or ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"上游未提供 SHA256: {asset.get('name')}")
        hashes[match[1]] = digest.removeprefix("sha256:")
    if not hashes:
        raise ValueError("稳定版没有适用架构的校验资产")
    return hashes


def update_lucky(makefile: Path, release: dict) -> dict:
    version = stable_version(release)
    architectures = {"arm64", "armv5", "armv6", "armv7", "i386", "x86_64", "riscv64",
                     "mips_softfloat", "mips_hardfloat", "mipsle_softfloat", "mipsle_hardfloat"}
    hashes = release_asset_hashes(release, rf"lucky_{re.escape(version)}_Linux_(.+)\.tar\.gz", architectures)
    content = makefile.read_text(encoding="utf-8")
    if "PKG_SOURCE:=lucky_$(PKG_VERSION)_Linux_$(LUCKY_ARCH).tar.gz" not in content:
        raise ValueError("Lucky 打包结构已变更，不能安全替换版本")
    content = set_make_value(content, "PKG_VERSION", version)
    content = set_make_value(content, "PKG_SOURCE_URL", "https://github.com/gdy666/lucky/releases/download/v$(PKG_VERSION)")
    content = set_make_value(content, "PKG_HASH", "$(LUCKY_RELEASE_HASH_$(LUCKY_ARCH))")
    definitions = "\n".join(f"LUCKY_RELEASE_HASH_{arch}:={digest}" for arch, digest in sorted(hashes.items()))
    content = content.replace("PKG_SOURCE:=", definitions + "\n\nPKG_SOURCE:=", 1)
    if "/etc/config/lucky.daji/" not in content:
        content = content.replace("/etc/config/lucky\nendef", "/etc/config/lucky\n/etc/config/lucky.daji/\nendef", 1)
    makefile.write_text(content, encoding="utf-8")
    return {"repository": "gdy666/lucky", "version": version, "tag": release["tag_name"], "asset_hashes": hashes}


def create_tuic_package(path: Path, release: dict) -> dict:
    version = stable_version(release)
    architectures = {"aarch64-linux-musl", "armv7-linux-musl", "armv7-linux-muslhf",
                     "i686-linux-musl", "x86_64-linux-musl"}
    hashes = release_asset_hashes(release, r"tuic-client-(.+)", architectures)
    cases = ["ifeq ($(ARCH),aarch64)", "  TUIC_ARCH:=aarch64-linux-musl",
             "else ifeq ($(ARCH),arm)", "  ifeq ($(CONFIG_SOFT_FLOAT),y)",
             "    TUIC_ARCH:=armv7-linux-musl", "  else", "    TUIC_ARCH:=armv7-linux-muslhf", "  endif",
             "else ifeq ($(ARCH),i386)", "  TUIC_ARCH:=i686-linux-musl",
             "else ifeq ($(ARCH),x86_64)", "  TUIC_ARCH:=x86_64-linux-musl", "endif"]
    definitions = "\n".join(f"TUIC_RELEASE_HASH_{arch}:={digest}" for arch, digest in sorted(hashes.items()))
    content = "\n".join([
        "# Generated from the current upstream stable release during source preparation.",
        "include $(TOPDIR)/rules.mk", "PKG_NAME:=tuic-client", f"PKG_VERSION:={version}", "PKG_RELEASE:=1",
        "PKG_LICENSE:=GPL-3.0-or-later", "", *cases, "", definitions,
        "PKG_HASH:=$(TUIC_RELEASE_HASH_$(TUIC_ARCH))", "include $(INCLUDE_DIR)/package.mk", "",
        "define Download/tuic-client",
        "  URL:=https://github.com/Itsusinn/tuic/releases/download/v$(PKG_VERSION)",
        "  URL_FILE:=tuic-client-$(TUIC_ARCH)", "  FILE:=tuic-client-$(TUIC_ARCH)-$(PKG_VERSION)",
        "  HASH:=$(PKG_HASH)", "endef", "$(eval $(call Download,tuic-client))", "",
        "define Package/tuic-client", "  SECTION:=net", "  CATEGORY:=Network", "  SUBMENU:=Web Servers/Proxies",
        "  TITLE:=TUIC client", "  DEPENDS:=@USE_MUSL @(aarch64||arm_v7||i386||x86_64)", "endef", "",
        "define Build/Prepare", "endef", "define Build/Compile", "endef", "",
        "define Package/tuic-client/install", "\t$(INSTALL_DIR) $(1)/usr/bin",
        "\t$(INSTALL_BIN) $(DL_DIR)/tuic-client-$(TUIC_ARCH)-$(PKG_VERSION) $(1)/usr/bin/tuic-client", "endef",
        "$(eval $(call BuildPackage,tuic-client))", ""])
    path.mkdir(parents=True, exist_ok=True)
    (path / "Makefile").write_text(content, encoding="utf-8")
    return {"repository": "Itsusinn/tuic", "version": version, "tag": release["tag_name"], "asset_hashes": hashes}

