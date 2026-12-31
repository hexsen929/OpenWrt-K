# SPDX-FileCopyrightText: Copyright (c) 2024-2025 沉默の金 <cmzj@cmzj.org>
# SPDX-License-Identifier: MIT
import gzip
import json
import os
import re
import shutil
import subprocess
import tarfile
from datetime import datetime, timedelta, timezone
from multiprocessing.pool import Pool
from pathlib import Path
from typing import Any

import pygit2
from actions_toolkit.github import Context

from .utils.downloader import DLTask, dl2, wait_dl_tasks
from .utils.error import ConfigError, ConfigParseError
from .utils.logger import logger
from .utils.network import get_gh_repo_last_releases, request_get
from .utils.openwrt import OpenWrt
from .utils.paths import paths
from .utils.repo import compiler, get_current_commit, get_release_suffix, user_repo
from .utils.upload import uploader
from .utils.upstream import (create_tuic_package, ensure_line_after_unique, normalize_vlmcsd, refresh_feed_refs,
                             relocate_package_includes, remove_package_duplicates, stable_version, update_lucky,
                             update_source_package)
from .utils.utils import apply_patch, parse_config, parse_optional_config


SOURCE_PIN_KEYS = (
    "immortalwrt_packages_commit",
    "turboacc_package_commit",
    "openwrt_smartdns_commit",
    "luci_app_smartdns_commit",
    "packages_lang_golang_commit",
)


def get_repo_key(repo: str, branch: str | None = None, commit: str | None = None) -> tuple[str, str, str | None]:
    return repo, branch or "", commit


def get_defined_package_names(path: str) -> set[str]:
    makefile_path = os.path.join(path, "Makefile")
    if not os.path.isfile(makefile_path):
        return set()

    package_names: set[str] = set()
    with open(makefile_path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            if not line.startswith("define Package/"):
                continue
            package_name = line.removeprefix("define Package/").strip()
            if "/" in package_name or "$(" in package_name:
                continue
            package_names.add(package_name)
    return package_names


def get_selected_package_names(config_text: str) -> set[str]:
    return {
        line.removeprefix("CONFIG_PACKAGE_").removesuffix("=y")
        for line in config_text.splitlines()
        if line.startswith("CONFIG_PACKAGE_") and line.endswith("=y")
    }


def remove_duplicate_feed_packages(ext_path: str, openwrt_path: str, config_text: str) -> None:
    selected_packages = get_selected_package_names(config_text)
    if not selected_packages:
        return

    ext_packages: dict[str, str] = {}
    for entry in os.scandir(ext_path):
        if not entry.is_dir():
            continue
        for package_name in get_defined_package_names(entry.path):
            if package_name in selected_packages:
                ext_packages[package_name] = entry.path

    if not ext_packages:
        return

    feed_root = os.path.join(openwrt_path, "feeds", "packages")
    if not os.path.isdir(feed_root):
        return

    removed_dirs: set[str] = set()
    for root, _dirs, files in os.walk(feed_root):
        if "Makefile" not in files:
            continue
        if root in removed_dirs:
            continue

        overlap = ext_packages.keys() & get_defined_package_names(root)
        if not overlap:
            continue

        logger.info("删除feeds/packages中与扩展仓库重复的软件包目录 %s，重复包: %s",
                    root,
                    ",".join(sorted(overlap)))
        shutil.rmtree(root)
        removed_dirs.add(root)


def fix_turboacc_952_patch_for_linux_6_12(patch_path: str) -> None:
    """修正 turboacc 952 补丁在较新 Linux 6.12 内核上的过期上下文。"""
    if not os.path.isfile(patch_path):
        return

    with open(patch_path, encoding="utf-8") as f:
        content = f.read()

    old_hunk = (
        "@@ -3143,6 +3151,7 @@ errout:\n"
        " \treturn 0;\n"
        " }\n"
        " #endif\n"
        "+#endif\n"
        " static int ctnetlink_exp_done(struct netlink_callback *cb)\n"
        " {\n"
        " \tif (cb->args[1])\n"
    )
    new_hunk = (
        "@@ -3125,6 +3133,7 @@ errout:\n"
        " \treturn 0;\n"
        " }\n"
        " #endif\n"
        "+#endif\n"
        " \n"
        " static unsigned long ctnetlink_exp_id(const struct nf_conntrack_expect *exp)\n"
        " {\n"
    )
    if old_hunk not in content:
        return

    with open(patch_path, "w", encoding="utf-8") as f:
        f.write(content.replace(old_hunk, new_hunk))
    logger.info("已修正 turboacc 952 补丁以兼容 Linux 6.12 新版 nf_conntrack_netlink.c")


def fix_versioned_golang_host_dependencies(package_feed_path: str) -> None:
    """将官方 feed 的同版本 Go host 依赖映射到替换后的工具链。"""
    makefile_path = os.path.join(package_feed_path, "lang", "golang", "golang", "Makefile")
    with open(makefile_path, encoding="utf-8") as f:
        version = re.search(r"^GO_VERSION_MAJOR_MINOR:=(\d+\.\d+)\s*$", f.read(), re.MULTILINE)
    if not version:
        msg = "无法识别替换后的 Go 工具链版本"
        raise RuntimeError(msg)

    dependency = f"golang{version.group(1)}/host"
    pattern = re.compile(r"(?<![\w.-])" + re.escape(dependency) + r"(?![\w/.-])")
    for root, _dirs, files in os.walk(package_feed_path):
        if "Makefile" not in files:
            continue
        path = os.path.join(root, "Makefile")
        with open(path, encoding="utf-8") as f:
            content = f.read()
        updated = pattern.sub("golang/host", content)
        if updated != content:
            with open(path, "w", encoding="utf-8") as f:
                f.write(updated)
            logger.info("修复 %s 的 %s 依赖为 golang/host", path, dependency)


def parse_configs() -> dict[str, dict[str, Any]]:
    """解析配置文件"""
    configs: dict[str, dict] = {}
    for name, path in paths.configs.items():
        logger.info("解析配置: %s", name)
        configs[name] = {"path": path, "name": name}
        k_config_path = os.path.join(path, "OpenWrt-K")
        if not os.path.isdir(k_config_path):
            msg = f"未找到配置{name}的openwrt文件夹: {k_config_path}"
            raise NotADirectoryError(msg)

        configs[name]["compile"] = parse_config(os.path.join(k_config_path, "compile.config"),
                                                ("openwrt_tag/branch", "kmod_compile_exclude_list", "use_cache"))
        configs[name]["compile"].update(parse_optional_config(os.path.join(k_config_path, "compile.config"), ("feeds_branch",)))

        if isinstance(configs[name]["compile"]["kmod_compile_exclude_list"], str):
            configs[name]["compile"]["kmod_compile_exclude_list"] = [configs[name]["compile"]["kmod_compile_exclude_list"]]

        configs[name]["openwrtext"] = parse_config(os.path.join(k_config_path, "openwrtext.config"), ("ipaddr", "timezone", "zonename", "golang_version"))
        configs[name]["source_pins"] = parse_optional_config(os.path.join(k_config_path, "source_pins.config"), SOURCE_PIN_KEYS)
        updates_path = os.path.join(k_config_path, "upstream_updates.json")
        configs[name]["upstream_updates"] = {}
        if os.path.isfile(updates_path):
            with open(updates_path, encoding="utf-8") as f:
                configs[name]["upstream_updates"] = json.load(f)
        extpackages_config = os.path.join(k_config_path, "extpackages.config")
        configs[name]["extpackages"] = {}
        if os.path.isfile(extpackages_config):
            extpackages = {}
            with open(extpackages_config, encoding="utf-8") as f:
                for line in f:
                    matched = re.match(r"^EXT_PACKAGES_(?P<key>NAME|PATH|REPOSITORIE|BRANCH|COMMIT)\[(?P<id>\d+)\]=\"(?P<value>.*?)\"$", line.strip())
                    if matched:
                        if matched.group("id") not in extpackages:
                            extpackages[matched.group("id")] = {}
                        extpackages[matched.group("id")][matched.group("key")] = matched.group("value")
            for i, pkg in extpackages.items():
                pkg: dict
                keys = ("NAME", "PATH", "REPOSITORIE", "BRANCH")
                for key in keys:
                    if key not in pkg:
                        msg = f"配置{name}的extpackages{i}缺少{key}"
                        raise ConfigParseError(msg)
                pkg_name = pkg["NAME"]
                if pkg_name not in configs[name]["extpackages"]:
                    configs[name]["extpackages"][pkg_name] = {
                        "PATH": pkg["PATH"],
                        "REPOSITORIE": pkg["REPOSITORIE"],
                        "BRANCH": pkg["BRANCH"],
                        "COMMIT": pkg.get("COMMIT") or None,
                    }
                else:
                    msg = f"配置{name}的extpackages中存在重复的包名: {pkg_name}"
                    raise ConfigParseError(msg)

        configs[name]["openwrt"] = ""
        for file in os.listdir(path):
            if os.path.isfile(os.path.join(path, file)) and file.endswith(".config"):
                with open(os.path.join(path, file), encoding="utf-8") as f:
                    configs[name]["openwrt"] += f.read() + "\n"
        if configs[name]["compile"]["use_cache"] is True:
            configs[name]["openwrt"] += "CONFIG_DEVEL=y\nCONFIG_CCACHE=y"
    if not configs:
        msg = "没有找到任何可用配置文件"
        raise ConfigError(msg)
    return configs

def get_matrix(configs: dict[str, dict]) -> str:
    matrix = {"include": []}
    for name, config in configs.items():
        matrix["include"].append({"name": name, "config": gzip.compress(json.dumps(config, separators=(',', ':')).encode("utf-8")).hex().upper()})
    return json.dumps(matrix)

def clone(repo: str, path: str, branch: str | None, commit: str | None) -> tuple[str, str, str | None, str]:
    desc = repo if not branch else f"{repo} (分支: {branch})"
    if commit:
        desc += f" @ {commit[:12]}"
    logger.info("开始克隆仓库 %s", desc)

    os.makedirs(os.path.dirname(path), exist_ok=True)
    shutil.rmtree(path, ignore_errors=True)
    args = ["git", "clone"]
    if branch:
        args.extend(["--branch", branch])
    if not commit:
        args.extend(["--depth", "1"])
    args.extend([repo, path])
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 0:
        msg = f"克隆仓库失败: {desc}\nstdout: {result.stdout}\nstderr: {result.stderr}"
        raise RuntimeError(msg)
    if commit:
        checkout = subprocess.run(["git", "-C", path, "checkout", "--detach", commit], capture_output=True, text=True)
        if checkout.returncode != 0:
            msg = f"切换仓库提交失败: {desc}\nstdout: {checkout.stdout}\nstderr: {checkout.stderr}"
            raise RuntimeError(msg)

    logger.info("仓库 %s 克隆完成", desc)
    return repo, branch or "", commit, path

def prepare(configs: dict[str, dict[str, Any]]) -> None:
    releases = {}
    for config in configs.values():
        config["upstream_releases"] = {}
        for specs in config["upstream_updates"].values():
            for spec in specs:
                repository = spec["repository"]
                if repository not in releases:
                    release = get_gh_repo_last_releases(repository, os.getenv("GITHUB_TOKEN"))
                    if not release:
                        raise RuntimeError(f"无法获取 {repository} 最新稳定版本，停止构建以避免继续打包旧版")
                    version = stable_version(release, spec.get("tag_prefix", "v"))
                    releases[repository] = {key: release[key] for key in ("tag_name", "draft", "prerelease")}
                    releases[repository]["assets"] = [{"name": asset["name"], "digest": asset.get("digest")}
                                                       for asset in release.get("assets", [])]
                    logger.info("本次构建解析 %s 最新稳定版: %s", repository, version)
                config["upstream_releases"][repository] = releases[repository]
    # clone拓展软件源码
    logger.info("开始克隆拓展软件源码...")
    to_clone: set[tuple[str, str, str | None]] = {
        *[get_repo_key("https://github.com/immortalwrt/packages", "", config["source_pins"].get("immortalwrt_packages_commit")) for config in configs.values()],
        *[get_repo_key("https://github.com/chenmozhijin/turboacc", "package", config["source_pins"].get("turboacc_package_commit")) for config in configs.values()],
        *[get_repo_key("https://github.com/pymumu/openwrt-smartdns", "master", config["source_pins"].get("openwrt_smartdns_commit")) for config in configs.values()],
        *[get_repo_key("https://github.com/pymumu/luci-app-smartdns", "master", config["source_pins"].get("luci_app_smartdns_commit")) for config in configs.values()],
        *[get_repo_key(pkg["REPOSITORIE"], pkg["BRANCH"], pkg.get("COMMIT")) for config in configs.values() for pkg in config["extpackages"].values()],
        *[get_repo_key("https://github.com/sbwml/packages_lang_golang",
                       config["openwrtext"]["golang_version"],
                       config["source_pins"].get("packages_lang_golang_commit")) for config in configs.values()],
    }
    cloned_repos: dict[tuple[str, str, str | None], str] = {}
    with Pool(8) as p:
        for repo, branch, commit, path in p.starmap(clone, [
            (repo,
             os.path.join(paths.workdir, "repos", repo.split("/")[-2], repo.split("/")[-1], branch if branch else "@default@", commit if commit else "@head@"),
             branch,
             commit)
            for repo, branch, commit in to_clone
        ]):
            cloned_repos[get_repo_key(repo, branch, commit)] = path


    logger.info("开始处理拓展软件源码...")
    ext_pkg_paths = {os.path.join(cloned_repos[get_repo_key(pkg["REPOSITORIE"], pkg["BRANCH"], pkg.get("COMMIT"))], pkg["PATH"])
                     for config in configs.values() for pkg in config["extpackages"].values()}
    for path in ext_pkg_paths:
        logger.debug("处理拓展包 %s", path)
        for root, dirs, files in os.walk(path):

            # 扩展包离开原 feed 目录后，LuCI/语言工具链的相对路径不再有效。
            for file in files:
                if file == "Makefile":
                    with open(os.path.join(root, file), encoding="utf-8") as f:
                        content = f.read()
                    content = relocate_package_includes(content)
                    with open(os.path.join(root, file), "w", encoding="utf-8") as f:
                        f.write(content)
                    logger.info("修复%s中feed构建工具的路径", os.path.join(root, file))

            # 创建符号链接以修复中文支持
            for _dir in dirs:
                if _dir == "po":
                    po_path = os.path.join(root, _dir)
                    zh_hans = os.path.join(po_path , "zh_Hans")
                    zh_cn = os.path.join(po_path , "zh-cn")
                    if not os.path.isdir(zh_cn):
                        if os.path.isdir(zh_hans) or os.path.islink(zh_hans):
                            logger.debug("已存在符号链接或目录 %s，跳过", zh_hans)
                            continue
                        if os.path.isfile(zh_hans):
                            logger.info("已存在文件 %s，删除", zh_hans)
                            os.remove(zh_hans)
                        os.symlink("zh_Hans", zh_cn, target_is_directory=True)
                        logger.info("创建符号链接 %s -> %s", zh_cn, zh_hans)
                    elif not os.path.isdir(zh_hans) or not os.path.islink(zh_hans):
                        logger.info("%s 中不存在汉化文件，这可能是该luci插件原生为中文或不支持中文", po_path)


    logger.info("开始克隆openwrt源码...")
    openwrt_paths = os.path.join(paths.workdir, "openwrts")
    cfg_names = list(configs.keys())
    pygit2.clone_repository("https://github.com/openwrt/openwrt", os.path.join(openwrt_paths, cfg_names[0]))

    # 复制源码
    if len(cfg_names) > 1:
        for name in cfg_names[1:]:
            shutil.copytree(os.path.join(openwrt_paths, cfg_names[0]), os.path.join(openwrt_paths, name), symlinks=True)
    # 下载AdGuardHome规则与配置
    logger.info("下载AdGuardHome规则与配置...")
    global_files_path = os.path.join(paths.workdir, "files")
    shutil.copytree(os.path.join(paths.openwrt_k, "files"), global_files_path, symlinks=True)
    adg_filters_path = os.path.join(global_files_path, "usr", "bin", "AdGuardHome", "data", "filters")
    os.makedirs(adg_filters_path, exist_ok=True)
    filters = {"1628750870.txt": "https://adguardteam.github.io/AdGuardSDNSFilter/Filters/filter.txt",
               "1628750871.txt": "https://anti-ad.net/easylist.txt",
               "1677875715.txt": "https://easylist-downloads.adblockplus.org/easylist.txt",
               "1677875716.txt": "https://easylist-downloads.adblockplus.org/easylistchina.txt",
               "1677875717.txt": "https://raw.githubusercontent.com/cjx82630/cjxlist/master/cjx-annoyance.txt",
               "1677875718.txt": "https://raw.githubusercontent.com/zsakvo/AdGuard-Custom-Rule/master/rule/zhihu-strict.txt",
               "1677875720.txt": "https://gist.githubusercontent.com/Ewpratten/a25ae63a7200c02c850fede2f32453cf/raw/b9318009399b99e822515d388b8458557d828c37/hosts-yt-ads",
               "1677875724.txt": "https://raw.githubusercontent.com/banbendalao/ADgk/master/ADgk.txt",
               "1677875725.txt": "https://www.i-dont-care-about-cookies.eu/abp/",
               "1677875726.txt": "https://raw.githubusercontent.com/jdlingyu/ad-wars/master/hosts",
               "1677875727.txt": "https://raw.githubusercontent.com/Goooler/1024_hosts/master/hosts",
               "1677875728.txt": "https://winhelp2002.mvps.org/hosts.txt",
               "1677875733.txt": "https://raw.githubusercontent.com/hl2guide/Filterlist-for-AdGuard/master/filter_whitelist.txt",
               "1677875734.txt": "https://raw.githubusercontent.com/hg1978/AdGuard-Home-Whitelist/master/whitelist.txt",
               "1677875735.txt": "https://raw.githubusercontent.com/mmotti/adguard-home-filters/master/whitelist.txt",
               "1677875737.txt": "https://raw.githubusercontent.com/liwenjie119/adg-rules/master/white.txt",
               "1677875739.txt": "https://raw.githubusercontent.com/JamesDamp/AdGuard-Home---Personal-Whitelist/master/AdGuardHome-Whitelist.txt",
               #"1677875740.txt": "https://raw.githubusercontent.com/scarletbane/AdGuard-Home-Whitelist/main/whitelist.txt"
    }
    dl_tasks: list[DLTask] = []
    for name, url in filters.items():
        dl_tasks.append(dl2(url, os.path.join(adg_filters_path, name)))

    dl_tasks.append(dl2("https://raw.githubusercontent.com/hexsen929/OpenWrt-K/refs/heads/main/files/etc/AdGuardHome-dnslist(by%20cmzj).yaml",
                     os.path.join(global_files_path, "etc", "AdGuardHome-dnslist(by cmzj).yaml")))

    wait_dl_tasks(dl_tasks)

    # 获取用户信息
    logger.info("编译者：%s", compiler)

    tasks = []
    for cfg_name in cfg_names:
        config = configs[cfg_name]
        tasks.append((config,
                      cfg_name,
                      os.path.join(openwrt_paths, cfg_name),
                      config["compile"]["openwrt_tag/branch"],
                      cloned_repos,
                      global_files_path))
    with Pool(len(cfg_names)) as p:
        for cfg_name, config, tar_path in p.starmap(prepare_cfg, tasks):
            configs[cfg_name] = config
            uploader.add(f"openwrt-source-{cfg_name}", tar_path,retention_days=1,compression_level=0)
            logger.info("%s处理完成", cfg_name)


def prepare_cfg(config: dict[str, Any],
                cfg_name: str,
                openwrt_path: str,
                tag_branch: str,
                cloned_repos: dict[tuple[str, str, str | None], str],
                global_files_path: str) -> tuple[str, dict[str, Any], str]:
    openwrt = OpenWrt(openwrt_path, tag_branch)

    logger.info("%s开始更新feeds...", cfg_name)
    if branch := config["compile"].get("feeds_branch"):
        feed_path = Path(openwrt.path) / "feeds.conf.default"
        feed_path.write_text(refresh_feed_refs(feed_path.read_text(encoding="utf-8"), branch), encoding="utf-8")
    openwrt.feed_update()

    logger.info("%s开始更新netdata、smartdns...", cfg_name)
    # 更新netdata
    shutil.rmtree(os.path.join(openwrt.path, "feeds", "packages", "admin", "netdata"), ignore_errors=True)
    shutil.copytree(os.path.join(cloned_repos[get_repo_key("https://github.com/immortalwrt/packages", "", config["source_pins"].get("immortalwrt_packages_commit"))], "admin", "netdata"),
                        os.path.join(openwrt.path, "feeds", "packages", "admin", "netdata"), symlinks=True)
    netdata_makefile = Path(openwrt.path) / "feeds/packages/admin/netdata/Makefile"
    if "protobuf-compat" in netdata_makefile.read_text(encoding="utf-8"):
        # Netdata from the rolling feed requires its matching compatibility protobuf.
        protobuf_source = Path(cloned_repos[get_repo_key("https://github.com/immortalwrt/packages", "", config["source_pins"].get("immortalwrt_packages_commit"))]) / "libs/protobuf/protobuf-compat"
        protobuf_target = Path(openwrt.path) / "feeds/packages/libs/protobuf-compat"
        shutil.rmtree(protobuf_target, ignore_errors=True)
        shutil.copytree(protobuf_source, protobuf_target, symlinks=True)
        logger.info("%s同步netdata所需的protobuf-compat运行库与host编译器", cfg_name)
    # 更新smartdns
    shutil.rmtree(os.path.join(openwrt.path, "feeds", "luci", "applications", "luci-app-smartdns"), ignore_errors=True)
    shutil.rmtree(os.path.join(openwrt.path, "feeds", "packages", "net", "smartdns"), ignore_errors=True)
    shutil.copytree(cloned_repos[get_repo_key("https://github.com/pymumu/luci-app-smartdns", "master", config["source_pins"].get("luci_app_smartdns_commit"))],
                    os.path.join(openwrt.path, "feeds", "luci", "applications", "luci-app-smartdns"), symlinks=True)
    shutil.copytree(cloned_repos[get_repo_key("https://github.com/pymumu/openwrt-smartdns", "master", config["source_pins"].get("openwrt_smartdns_commit"))],
                    os.path.join(openwrt.path, "feeds", "packages", "net", "smartdns"), symlinks=True)

    logger.info("%s处理软件包...", cfg_name)
    for pkg_name, pkg in config["extpackages"].items():
        path = os.path.join(openwrt.path, "package", "cmzj_packages", pkg_name)
        repo_key = get_repo_key(pkg["REPOSITORIE"], pkg["BRANCH"], pkg.get("COMMIT"))
        pkg_path = os.path.join(cloned_repos[repo_key], pkg["PATH"])
        if not os.path.exists(pkg_path):
            msg = f"找不到{cfg_name}配置中的拓展软件包: {pkg_name} ,这可能是由于仓库 {pkg['REPOSITORIE']} 目录结构变更导致的,请检查您的拓展软件包配置"
            raise FileNotFoundError(msg)
        logger.debug("复制拓展软件包 %s 到 %s", pkg_name, path)
        shutil.copytree(pkg_path, path, symlinks=True)
        if os.path.isdir(os.path.join(path, ".git")):
            shutil.rmtree(os.path.join(path, ".git"))
        if pkg_name == "nft-fullcone":
            logger.info("%s为nft-fullcone应用Linux 6.12兼容补丁", cfg_name)
            nft_patch_path = os.path.join(paths.openwrt_k, "patches", "nft-fullcone-fix-linux-6.12-validate-signature.patch")
            with open(nft_patch_path, encoding="utf-8") as f:
                if not apply_patch(f.read(), path):
                    msg = f"{cfg_name} 应用nft-fullcone Linux 6.12兼容补丁失败"
                    raise RuntimeError(msg)
        if pkg_name == "vlmcsd":
            normalize_vlmcsd(Path(path) / "Makefile")
        if pkg_name == "luci-theme-7dollar":
            logger.info("%s为7Dollar应用保留已有主题设置补丁", cfg_name)
            theme_patch_path = os.path.join(paths.openwrt_k, "patches", "7dollar-preserve-theme-selection.patch")
            with open(theme_patch_path, encoding="utf-8") as f:
                if not apply_patch(f.read(), path):
                    msg = f"{cfg_name} 应用7Dollar主题设置兼容补丁失败"
                    raise RuntimeError(msg)
        if pkg_name == "luci-app-passwall":
            logger.info("%s为luci-app-passwall应用ImageBuilder环境兼容补丁", cfg_name)
            passwall_patch_path = os.path.join(paths.openwrt_k, "patches", "passwall-fix-ipkg-instroot-network-sh.patch")
            with open(passwall_patch_path, encoding="utf-8") as f:
                if not apply_patch(f.read(), path):
                    msg = f"{cfg_name} 应用luci-app-passwall ImageBuilder环境兼容补丁失败"
                    raise RuntimeError(msg)
            passwall_app = Path(path) / "root/usr/share/passwall/app.sh"
            try:
                ensure_line_after_unique(
                    passwall_app,
                    '\tstart_crontab "$1"',
                    '\t[ ! -r /usr/libexec/openwrt-k-passwall-tailscale ] || /bin/sh /usr/libexec/openwrt-k-passwall-tailscale'
                )
            except (OSError, ValueError) as error:
                raise RuntimeError(f"{cfg_name} 无法安全添加 PassWall/Tailscale 兼容启动钩子: {error}") from error
        if pkg_name == "hexsen929":
            mosdns_ui_path = os.path.join(path, "luci-app-mosdns")
            if os.path.isdir(mosdns_ui_path):
                with open(os.path.join(paths.openwrt_k, "patches", "luci-app-mosdns-remote-socks5.patch"), encoding="utf-8") as f:
                    if not apply_patch(f.read(), mosdns_ui_path):
                        raise RuntimeError(f"{cfg_name} 应用MosDNS上游代理兼容补丁失败")
            fileassistant_path = os.path.join(path, "luci-app-fileassistant")
            if os.path.isdir(fileassistant_path):
                logger.info("%s为luci-app-fileassistant应用APK版本号修复补丁", cfg_name)
                fileassistant_patch_path = os.path.join(paths.openwrt_k, "patches", "luci-app-fileassistant-fix-apk-version.patch")
                with open(fileassistant_patch_path, encoding="utf-8") as f:
                    if not apply_patch(f.read(), fileassistant_path):
                        msg = f"{cfg_name} 应用luci-app-fileassistant APK版本号修复补丁失败"
                        raise RuntimeError(msg)
            tailscale_path = os.path.join(path, "luci-app-tailscale")
            if os.path.isdir(tailscale_path):
                logger.info("%s为luci-app-tailscale应用Tailscale文件冲突修复补丁", cfg_name)
                tailscale_feed_path = os.path.join(openwrt.path, "feeds", "packages", "net", "tailscale")
                tailscale_patch_path = os.path.join(paths.openwrt_k, "patches", "tailscale-remove-default-files.patch")
                with open(tailscale_patch_path, encoding="utf-8") as f:
                    if not apply_patch(f.read(), tailscale_feed_path):
                        msg = f"{cfg_name} 应用luci-app-tailscale Tailscale文件冲突修复补丁失败"
                        raise RuntimeError(msg)
                logger.info("%s为luci-app-tailscale应用日志命令ACL兼容补丁", cfg_name)
                tailscale_log_patch_path = os.path.join(paths.openwrt_k, "patches", "luci-app-tailscale-fix-log-acl.patch")
                with open(tailscale_log_patch_path, encoding="utf-8") as f:
                    if not apply_patch(f.read(), tailscale_path):
                        msg = f"{cfg_name} 应用luci-app-tailscale日志命令ACL兼容补丁失败"
                        raise RuntimeError(msg)
                tailscale_state_patch_path = os.path.join(paths.openwrt_k, "patches", "luci-app-tailscale-preserve-tunnel-state.patch")
                with open(tailscale_state_patch_path, encoding="utf-8") as f:
                    if not apply_patch(f.read(), tailscale_path):
                        raise RuntimeError(f"{cfg_name} 应用Tailscale隧道地址与路由保护补丁失败")

    local_packages_path = os.path.join(paths.openwrt_k, "packages")
    if os.path.isdir(local_packages_path):
        logger.info("%s复制本地软件包...", cfg_name)
        for pkg_name in sorted(os.listdir(local_packages_path)):
            pkg_path = os.path.join(local_packages_path, pkg_name)
            if not os.path.isdir(pkg_path):
                continue
            path = os.path.join(openwrt.path, "package", "cmzj_packages", pkg_name)
            logger.debug("复制本地软件包 %s 到 %s", pkg_name, path)
            if os.path.exists(path):
                shutil.rmtree(path)
            shutil.copytree(pkg_path, path, symlinks=True)
            if os.path.isdir(os.path.join(path, ".git")):
                shutil.rmtree(os.path.join(path, ".git"))

    providers = [(Path(openwrt.path) / "feeds" / feed, -1) for feed in ("packages", "luci")]
    providers.extend((Path(openwrt.path) / "package" / "cmzj_packages" / name, 0) for name in config["extpackages"])
    if os.path.isdir(local_packages_path):
        providers.extend((Path(openwrt.path) / "package" / "cmzj_packages" / name, 2)
                         for name in sorted(os.listdir(local_packages_path)) if os.path.isdir(os.path.join(local_packages_path, name)))
    for removed in remove_package_duplicates(providers, get_selected_package_names(config["openwrt"])):
        logger.info("%s移除旧的重复软件包定义: %s", cfg_name, removed)

    resolved_versions = []
    for spec in config["upstream_updates"].get("source_packages", []):
        makefile = Path(openwrt.path) / spec["path"] / "Makefile"
        resolved = update_source_package(makefile, spec, config["upstream_releases"][spec["repository"]])
        resolved_versions.append(resolved)
        logger.info("%s采用 %s %s，SHA256=%s", cfg_name, spec["repository"], resolved["version"], resolved["sha256"])
    for spec in config["upstream_updates"].get("binary_packages", []):
        release = config["upstream_releases"][spec["repository"]]
        package_path = Path(openwrt.path) / spec["path"]
        if spec["kind"] == "lucky":
            resolved = update_lucky(package_path / "Makefile", release)
        elif spec["kind"] == "tuic-client":
            resolved = create_tuic_package(package_path, release)
        else:
            raise ValueError(f"未知上游软件包类型: {spec['kind']}")
        resolved_versions.append(resolved)
        logger.info("%s采用 %s %s，并保留各架构 SHA256 校验", cfg_name, spec["repository"], resolved["version"])

    # 替换golang版本
    golang_path = os.path.join(openwrt.path, "feeds", "packages", "lang", "golang")
    shutil.rmtree(golang_path)
    shutil.copytree(cloned_repos[get_repo_key("https://github.com/sbwml/packages_lang_golang",
                                              config["openwrtext"]["golang_version"],
                                              config["source_pins"].get("packages_lang_golang_commit"))], golang_path)
    fix_versioned_golang_host_dependencies(os.path.join(openwrt.path, "feeds", "packages"))
    # Recipes added or replaced after the initial fetch must enter the feed indexes
    # before install -a creates package/feeds symlinks (notably protobuf-compat).
    openwrt.feed_update(index_only=True)
    openwrt.feed_install()
    # 修复问题
    openwrt.fix_problems()
    # 应用配置
    openwrt.apply_config(config["openwrt"])
    openwrt.make_defconfig()
    for package_name in get_selected_package_names(config["openwrt"]):
        if os.path.isfile(os.path.join(local_packages_path, package_name, "Makefile")) and openwrt.get_package_config(package_name) != "y":
            raise RuntimeError(f"本地软件包 {package_name} 未进入最终配置，请检查软件包元数据")
    if openwrt.get_package_config("netdata") == "y" and "protobuf-compat" in netdata_makefile.read_text(encoding="utf-8"):
        if openwrt.get_package_config("protobuf-compat") != "y":
            raise RuntimeError("Netdata需要的protobuf-compat未进入最终配置，请检查feed索引与依赖")
    if not openwrt.check_package_dependencies():
        msg = f"{cfg_name} 存在软件包依赖错误，请先修复依赖再继续编译"
        raise RuntimeError(msg)
    config["openwrt"] = openwrt.get_diff_config()

    # 添加turboacc补丁
    turboacc_dir = os.path.join(cloned_repos[get_repo_key("https://github.com/chenmozhijin/turboacc", "package", config["source_pins"].get("turboacc_package_commit"))])
    kernel_version = openwrt.get_kernel_version()
    enable_sfe = (openwrt.get_package_config("kmod-shortcut-fe") in ("y", "m") or
               openwrt.get_package_config("kmod-shortcut-fe-drv") in ("y", "m") or
               openwrt.get_package_config("kmod-shortcut-fe-cm") in ("y", "m") or
               openwrt.get_package_config("kmod-fast-classifier") in ("y", "m"))
    enable_fullcone = openwrt.get_package_config("kmod-nft-fullcone") in ("y", "m")
    if enable_fullcone or enable_sfe:
        logger.info("%s添加952补丁", cfg_name)
        patch925 = f"952{"-add" if kernel_version != "5.10" else ""}-net-conntrack-events-support-multiple-registrant.patch"
        patch925_dst = os.path.join(openwrt.path, "target", "linux", "generic", f"hack-{kernel_version}", patch925)
        shutil.copy2(os.path.join(turboacc_dir, f"hack-{kernel_version}", patch925), patch925_dst)
        if kernel_version == "6.12":
            fix_turboacc_952_patch_for_linux_6_12(patch925_dst)
        logger.info("%s附加内核配置CONFIG_NF_CONNTRACK_CHAIN_EVENTS", cfg_name)
        with open(os.path.join(openwrt.path, "target", "linux", "generic", f"config-{kernel_version}"), "a") as f:
            f.write("\n# CONFIG_NF_CONNTRACK_CHAIN_EVENTS is not set")
    if enable_sfe:
        logger.info("%s添加953补丁", cfg_name)
        patch953 = "953-net-patch-linux-kernel-to-support-shortcut-fe.patch"
        shutil.copy2(os.path.join(turboacc_dir, f"hack-{kernel_version}", patch953),
                     os.path.join(openwrt.path, "target", "linux", "generic", f"hack-{kernel_version}", patch953))
        logger.info("%s添加613补丁", cfg_name)
        patch613 = "613-netfilter_optional_tcp_window_check.patch"
        shutil.copy2(os.path.join(turboacc_dir, f"pending-{kernel_version}", patch613),
                     os.path.join(openwrt.path, "target", "linux", "generic", f"pending-{kernel_version}", patch613))
        logger.info("%s附加内核配置CONFIG_SHORTCUT_FE", cfg_name)
        with open(os.path.join(openwrt.path, "target", "linux", "generic", f"config-{kernel_version}"), "a") as f:
            f.write("\nCONFIG_SHORTCUT_FE=y")
    if enable_fullcone:
        logger.info("%s添加libnftnl、firewall4、nftables补丁", cfg_name)
        def get_version(file_path: str, pattern: str) -> str | None:
            with open(file_path, encoding='utf-8') as f:
                content = f.read()
                match = re.search(pattern, content)
            return match.group(1) if match else None

        firewall4_ver = get_version(os.path.join(openwrt.path, "package", "network", "config", "firewall4", "Makefile"), r'PKG_SOURCE_VERSION:=(.*)')
        nftables_ver = get_version(os.path.join(openwrt.path, "package", "network", "utils", "nftables", "Makefile"), r'PKG_VERSION:=(.*)')
        libnftnl_ver = get_version(os.path.join(openwrt.path, "package", "libs", "libnftnl", "Makefile"), r'PKG_VERSION:=(.*)')
        latest_versions = parse_config(os.path.join(turboacc_dir, "version"), ("FIREWALL4_VERSION", "NFTABLES_VERSION", "LIBNFTNL_VERSION"))
        if not os.path.isdir(os.path.join(turboacc_dir, f"libnftnl-{libnftnl_ver}")):
            logger.warning("%s未找到当前libnftnl版本%s，使用最新版本", cfg_name, libnftnl_ver)
            libnftnl_ver = latest_versions["LIBNFTNL_VERSION"]
        if not os.path.isdir(os.path.join(turboacc_dir, f"firewall4-{firewall4_ver}")):
            logger.warning("%s未找到当前firewall4版本%s，使用最新版本", cfg_name, firewall4_ver)
            firewall4_ver = latest_versions["FIREWALL4_VERSION"]
        if not os.path.isdir(os.path.join(turboacc_dir, f"nftables-{nftables_ver}")):
            logger.warning("%s未找到当前nftables版本%s，使用最新版本", cfg_name, nftables_ver)
            nftables_ver = latest_versions["NFTABLES_VERSION"]
        shutil.rmtree(os.path.join(openwrt.path, "package", "libs", "libnftnl"))
        shutil.copytree(os.path.join(turboacc_dir, f"libnftnl-{libnftnl_ver}"), os.path.join(openwrt.path, "package", "libs", "libnftnl"))
        shutil.rmtree(os.path.join(openwrt.path, "package", "network", "config", "firewall4"))
        shutil.copytree(os.path.join(turboacc_dir, f"firewall4-{firewall4_ver}"),
                        os.path.join(openwrt.path, "package", "network", "config", "firewall4"))
        shutil.rmtree(os.path.join(openwrt.path, "package", "network", "utils", "nftables"))
        shutil.copytree(os.path.join(turboacc_dir, f"nftables-{nftables_ver}"),
                        os.path.join(openwrt.path, "package", "network", "utils", "nftables"))

    logger.info("%s准备自定义文件...", cfg_name)
    files_path = os.path.join(openwrt.path, "files")
    shutil.copytree(global_files_path, files_path)
    with open(os.path.join(files_path, "etc", "openwrt-k_versions.json"), "w", encoding="utf-8") as f:
        json.dump(resolved_versions, f, ensure_ascii=False, indent=2)
        f.write("\n")
    arch, version = openwrt.get_arch()
    match arch:
        case "i386":
            adg_arch, clash_arch = "386", "linux-386"
        case "i686":
            adg_arch, clash_arch = "386", None
        case "x86_64":
            adg_arch, clash_arch = "amd64", "linux-amd64"
        case "mipsel":
            adg_arch, clash_arch = "mipsel", "linux-mipsle-softfloat"
        case "mips64el":
            adg_arch, clash_arch = "mips64el", None
        case "mips":
            adg_arch, clash_arch = "mips", "linux-mips-softfloat"
        case "mips64":
            adg_arch, clash_arch = "mips64", "linux-mips64"
        case "arm":
            if version:
                adg_arch, clash_arch = f"arm{version}", f"linux-arm{version}"
            else:
                adg_arch, clash_arch = "armv5", "linux-armv5"
        case "aarch64":
            adg_arch, clash_arch = "arm64", "linux-arm64"
        case "powerpc":
            adg_arch, clash_arch = "powerpc", None
        case "powerpc64":
            adg_arch, clash_arch = "ppc64", None
        case _:
            adg_arch, clash_arch = None, None

    tmpdir = paths.get_tmpdir()
    dl_tasks: list[DLTask] = []
    if adg_arch and openwrt.get_package_config("luci-app-adguardhome") == "y":
        logger.info("%s下载架构为%s的AdGuardHome核心", cfg_name, adg_arch)
        releases = get_gh_repo_last_releases("AdguardTeam/AdGuardHome")
        if releases:
            for asset in releases["assets"]:
                if asset["name"] == f"AdGuardHome_linux_{adg_arch}.tar.gz":
                    dl_tasks.append(dl2(asset["browser_download_url"], os.path.join(tmpdir.name, "AdGuardHome.tar.gz")))
                    break
            else:
                logger.error("未找到可用的AdGuardHome二进制文件")

    if clash_arch and openwrt.get_package_config("luci-app-openclash") == "y":
        logger.info("%s下载架构为%s的OpenClash核心", cfg_name, clash_arch)
        dl_tasks.append(dl2(f"https://raw.githubusercontent.com/vernesong/OpenClash/refs/heads/core/dev/meta/clash-{clash_arch}.tar.gz",
                                os.path.join(tmpdir.name, "clash_meta.tar.gz")))
        #dl_tasks.append(dl2(f"https://raw.githubusercontent.com/vernesong/OpenClash/refs/heads/core/dev/smart/clash-{clash_arch}.tar.gz",
        #                        os.path.join(tmpdir.name, "clash.smart.tar.gz")))

    wait_dl_tasks(dl_tasks)
    # 解压
    if os.path.isfile(os.path.join(tmpdir.name, "AdGuardHome.tar.gz")):
        with tarfile.open(os.path.join(tmpdir.name, "AdGuardHome.tar.gz"), "r:gz") as tar:
            if file := tar.extractfile("./AdGuardHome/AdGuardHome"):
                with open(os.path.join(files_path, "usr", "bin", "AdGuardHome", "AdGuardHome"), "wb") as f:
                    f.write(file.read())
                os.chmod(os.path.join(files_path, "usr", "bin", "AdGuardHome", "AdGuardHome"), 0o755)  # noqa: S103

    clash_core_path = os.path.join(files_path, "etc", "openclash", "core")
    if not os.path.isdir(clash_core_path):
        os.makedirs(clash_core_path)

    if os.path.isfile(os.path.join(tmpdir.name, "clash_meta.tar.gz")):
        with tarfile.open(os.path.join(tmpdir.name, "clash_meta.tar.gz"), "r:gz") as tar:
            if file := tar.extractfile("clash"):
                with open(os.path.join(clash_core_path, "clash_meta"), "wb") as f:
                    f.write(file.read())
                os.chmod(os.path.join(clash_core_path, "clash_meta"), 0o755)  # noqa: S103

    #if os.path.isfile(os.path.join(tmpdir.name, "clash.smart.tar.gz")):
    #    with tarfile.open(os.path.join(tmpdir.name, "clash.smart.tar.gz"), "r:gz") as tar:
    #        if file := tar.extractfile("clash"):
    #            with open(os.path.join(clash_core_path, "clash"), "wb") as f:
    #                f.write(file.read())
    #            os.chmod(os.path.join(clash_core_path, "clash"), 0o755)  # noqa: S103

    tmpdir.cleanup()

    # 获取bt_trackers
    bt_tracker = request_get("https://github.com/XIU2/TrackersListCollection/raw/master/all_aria2.txt")
    # 替换信息
    with open(os.path.join(files_path, "etc", "uci-defaults", "zzz-chenmozhijin"), encoding="utf-8") as f:
        content = f.read()
    with open(os.path.join(files_path, "etc", "uci-defaults", "zzz-chenmozhijin"), "w", encoding="utf-8") as f:
        for line in content.splitlines():
            if line.startswith("  uci set aria2.main.bt_tracker="):
                f.write(f"  uci set aria2.main.bt_tracker='{bt_tracker}'\n")
            elif line.startswith("set_lan_ipaddr "):
                f.write(f'set_lan_ipaddr "{config["openwrtext"]["ipaddr"]}"\n')
            elif "Compiled by 沉默の金" in line:
                f.write(line.replace("Compiled by 沉默の金", f"Compiled by {compiler}") + "\n")
            else:
                f.write(line + "\n")

    logger.info("%s其他处理", cfg_name)
    with open(os.path.join(openwrt.path, "package", "base-files", "files", "bin", "config_generate"), encoding="utf-8") as f:
        content = f.read()
    with open(os.path.join(openwrt.path, "package", "base-files", "files", "bin", "config_generate"), "w", encoding="utf-8") as f:
        for line in content.splitlines():
            if "set system.@system[-1].hostname='OpenWrt'" in line:
                f.write(line.replace("set system.@system[-1].hostname='OpenWrt'", "set system.@system[-1].hostname='OpenWrt-k'") + "\n")
            elif "set system.@system[-1].timezone='UTC'" in line:
                f.write(line.replace("set system.@system[-1].timezone='UTC'",
                                     f"set system.@system[-1].timezone='{config['openwrtext']['timezone']}'") +
                                     f"\n		set system.@system[-1].zonename='{config["openwrtext"]["zonename"]}'\n")
            else:
                f.write(line + "\n")

    config["target"], config["subtarget"] = openwrt.get_target()

    with open(os.path.join(openwrt.files, "etc", "openwrt-k_info"), "w", encoding="utf-8") as f:
        context = Context()
        content = ""
        content += f'COMPILE_START_TIME="{datetime.now(timezone(timedelta(hours=8))).strftime('%y.%m.%d-%H')}"\n'
        content += f'COMPILER="{compiler}"\n'
        content += f'BUILD_RUN_ID="{context.run_id or ""}"\n'
        content += f'BUILD_COMMIT="{get_current_commit()}"\n'
        content += f'REPOSITORY_URL="https://github.com/{user_repo}"\n'
        content += f'TAG_SUFFIX="{get_release_suffix(config)[1]}"\n'
        f.write(content)
    logger.debug("openwrt-k_info: %s", content)

    logger.info("%s生成源代码归档", cfg_name)
    shutil.rmtree(os.path.join(openwrt.path, ".git"))
    os.makedirs(os.path.join(paths.uploads, cfg_name), exist_ok=True)
    tar_path = os.path.join(paths.uploads, cfg_name, "openwrt-source.tar.gz")
    openwrt.archive(tar_path)

    return cfg_name, config, tar_path
