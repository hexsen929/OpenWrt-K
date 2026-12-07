# OpenWrt-K

[![GitHub Repo stars](https://img.shields.io/github/stars/chenmozhijin/OpenWrt-K)](https://github.com/chenmozhijin/OpenWrt-K/stargazers)
[![GitHub forks](https://img.shields.io/github/forks/chenmozhijin/OpenWrt-K)](https://github.com/chenmozhijin/OpenWrt-K/forks?include=active%2Carchived%2Cinactive%2Cnetwork&page=1&period=2y&sort_by=stargazer_counts)
[![GitHub commit activity (branch)](https://img.shields.io/github/commit-activity/t/chenmozhijin/OpenWrt-K)](https://github.com/chenmozhijin/OpenWrt-K/commits)
[![GitHub last commit (by committer)](https://img.shields.io/github/last-commit/chenmozhijin/OpenWrt-K)](https://github.com/chenmozhijin/OpenWrt-K/commits)
[![Workflow Status](https://github.com/chenmozhijin/OpenWrt-K/actions/workflows/build-openwrt.yml/badge.svg)](https://github.com/chenmozhijin/OpenWrt-K/actions)
> OpenWRT软件包与固件自动云编译

## 本分支的软件更新方式

系统基线在 `config/x86_64/OpenWrt-K/compile.config` 中选择，当前为 OpenWrt 25.12.6。
`feeds_branch=openwrt-25.12` 让官方软件源每次构建都获取兼容分支的最新提交，不再使用发行标签内置的旧提交快照。

扩展软件源由 `config/x86_64/OpenWrt-K/extpackages.config` 指定仓库和分支，当前不设置固定提交。
`source_pins.config` 也不再固定额外来源的提交。
Lucky、frp、cloudflared、Tailscale 等程序由 `upstream_updates.json` 指定上游仓库，构建时查询最新稳定 Release，更新打包版本和 SHA256；该配置不写死版本号。
Lua/JavaScript 插件与主题跟随各自配置分支的最新源码。

每次构建解析的程序版本与校验值记录在固件 `/etc/openwrt-k_versions.json`，便于核对。
获取新版或校验数据失败时会停止构建，不会悄悄退回旧版或关闭下载校验。
“仅发布 / release_only”模式按其用途复用原有构建产物，不会重新获取软件源码。

Tailscale 的隧道地址与路由由守护进程维护，网络接口使用 `proto=none`，避免网络事件清理正在使用的隧道。
控制服务器直连受阻时，可在 `/etc/config/tailscale` 的 `settings` 段设置 `control_proxy` 为现有 HTTP/SOCKS5 代理地址。
该选项默认不设置，不会在固件中写入设备专用的代理端口。

使用 AdGuard Home 与 MosDNS 时，DNS 请求按 AdGuard Home → MosDNS → 上游解析器转发。
新装和升级后的首次启动都会运行 `zzzz-openwrt-k-dns-chain`，将 DNS 入口统一为 AdGuard Home:53 → MosDNS:5335，dnsmasq:5353 继续提供 DHCP/内部解析。
国内、国外域名均先经过 AdGuard Home；国内上游仍由 MosDNS 直连，国外上游由 MosDNS 配置决定。
保留配置升级时，迁移只调整监听/转发关系与 DHCP DNS 广播，先备份旧文件，保留 AdGuard Home 用户、过滤规则及 MosDNS 上游、PassWall 节点。
备份保存在 `/etc/openwrt-k/dns-chain-backup.*`。使用独立自定义 MosDNS YAML 时自动迁移会停止并保留原文件，需按自定义监听关系配置。
升级前仍需确保旧系统的备份包含 `/etc/AdGuardHome.yaml`、`/etc/config/mosdns`、`/etc/config/passwall` 及 `/etc/mosdns/`；新镜像无法补回旧系统未备份的数据。
MosDNS 的 `remote_socks5` 可指定现有本机 SOCKS 代理，仅用于国外/流媒体上游连接；国内上游继续使用原配置。
保留 PassWall 已有节点配置，不会因为新版将 `tcp_node` 改名为 `node` 而重新初始化。
Tailscale 与 PassWall 共用时，仅对回环接口上带 PassWall 标记的本机代理流量添加兼容规则，保持其他接口上的防伪造规则。

## 目录

[README](https://github.com/chenmozhijin/OpenWrt-K#openwrt-k):
1. [更新日志](https://github.com/chenmozhijin/OpenWrt-K#%E6%9B%B4%E6%96%B0%E6%97%A5%E5%BF%97) 
2. [固件介绍](https://github.com/chenmozhijin/OpenWrt-K#%E5%9B%BA%E4%BB%B6%E4%BB%8B%E7%BB%8D)
  
[Wiki页面](https://github.com/chenmozhijin/OpenWrt-K/wiki):

1. [固件使用方法](https://github.com/chenmozhijin/OpenWrt-K/wiki/%E5%9B%BA%E4%BB%B6%E4%BD%BF%E7%94%A8%E6%96%B9%E6%B3%95)
2. [仓库基本介绍](https://github.com/chenmozhijin/OpenWrt-K/wiki/%E4%BB%93%E5%BA%93%E5%9F%BA%E6%9C%AC%E4%BB%8B%E7%BB%8D)
3. [定制编译OpenWrt固件](https://github.com/chenmozhijin/OpenWrt-K/wiki/%E5%AE%9A%E5%88%B6%E7%BC%96%E8%AF%91-OpenWrt-%E5%9B%BA%E4%BB%B6)
4. [常见问题](https://github.com/chenmozhijin/OpenWrt-K/wiki/%E5%B8%B8%E8%A7%81%E9%97%AE%E9%A2%98)

## 更新日志
[2025/2/7]升级openwrt到v24.10.0,修复AdGuardHome规则下载错误导致其无法启动的问题,增减部分软件包
<details><summary>增减列表</summary>

1. 删除:passwall、passwall2、luci-app-rclone、luci-app-ddns、luci-app-aria2(你可以通过修改编译配置把他们加回来)
2. 添加:luci-app-vlmcsd、luci-app-sqm、luci-app-qbittorrent
</details>
<details><summary>完整更新日志</summary>

[2024/9/26] 使用python重构了编译工作流,提高了可维护性, 优化了编译流程,减少资源占用  
[2023/7/27] 添加多配置编译支持,移动README部分内容到wiki
</details>

## 固件介绍

1. 基于OpenWrt官方源码编译
2. 自带丰富的LuCI插件与软件包（见内置功能）
3. 自带SmartDNS+AdGuard Home配置（AdGuard Home 默认密码：```password```）
4. 随固件编译几乎全部kmod（无sfe），拒绝kernel版本不兼容(kmod在Releases allkmod.zip中，建议与固件一同下载)
5. 固件自带OpenWrt-K工具支持升级官方源没有的软件包（使用```openwrt-k```命令）
6. 提供多种格式固件以应对不同需求

### 内置功能

已内置以下软件包：

1. LuCI插件：  
  [luci-app-adguardhome](https://github.com/chenmozhijin/luci-app-adguardhome) :AdGuardHome广告屏蔽工具的luci设置界面  
  [luci-app-argon-config](https://github.com/jerrykuku/luci-app-argon-config):Argon 主题设置  
  luci-app-cifs-mount：SMB/CIFS 网络挂载共享客户端  
  [luci-app-diskman](https://github.com/lisaac/luci-app-diskman)：DiskMan 磁盘管理  
  luci-app-fileassistant：文件助手  
  luci-app-firewall：防火墙  
  luci-app-netdata：[Netdata](https://github.com/netdata/netdata) 实时监控  
  [luci-app-netspeedtest](https://github.com/sirpdboy/netspeedtest)：网速测试  
  luci-app-nlbwmon：网络带宽监视器  
  luci-app-opkg：软件包  
  [luci-app-openclash](https://github.com/vernesong/OpenClash):可运行在 OpenWrt 上的 Clash 客户端  
  luci-app-samba4：samba网络共享  
  [luci-app-smartdns](https://github.com/pymumu/luci-app-smartdns)：SmartDNS 服务器  
  [luci-app-socat](https://github.com/chenmozhijin/luci-app-socat)：Socat网络工具  
  luci-app-ttyd：ttyd 终端  
  [luci-app-turboacc](https://github.com/chenmozhijin/turboacc)：Turbo ACC 网络加速  
  luci-app-upnp：通用即插即用（UPnP）  
  luci-app-usb-printer：USB 打印服务器   
  luci-app-webadmin：Web 管理页面设置  
  [luci-app-wechatpush](https://github.com/tty228/luci-app-wechatpush)：微信推送  
  luci-app-wol：网络唤醒  
  luci-app-zerotier：ZeroTier虚拟局域网
  luci-app-qbittorrent：qBittorrent-Enhanced-Edition的luci设置界面
  luci-app-sqm：Smart Queue Management (SQM) QoS
  luci-app-vlmcsd：VLMCSd KMS 激活工具

1. 其他部分软件包：  
  ethtool-full：网卡工具用于查询及设置网卡参数  
  sudo：sudo命令支持  
  htop：系统监控与进程管理软件    
  cfdisk：磁盘分区工具  
  bc：一个命令行计算器  
  coremark：cpu跑分测试  
  pciutils：PCI 设备配置工具  
  usbutils：USB 设备列出工具  

1. LuCI主题：[Argon](https://github.com/jerrykuku/luci-theme-argon)

    > + 以上软件包都在生成在Releases的package.zip文件中，可安装使用。

2. 网卡驱动：  
  kmod-8139cp  
  kmod-8139too  
  kmod-alx  
  kmod-amazon-ena  
  kmod-amd-xgbe  
  kmod-bnx2  
  kmod-bnx2x  
  kmod-e1000  
  kmod-e1000e  
  kmod-forcedeth  
  kmod-i40e  
  kmod-iavf  
  kmod-igb  
  kmod-igbvf  
  kmod-igc  
  kmod-ixgbe  
  kmod-libphy  
  kmod-macvlan  
  kmod-mii  
  kmod-mlx4-core  
  kmod-mlx5-core  
  kmod-net-selftests  
  kmod-pcnet32  
  kmod-phy-ax88796b  
  kmod-phy-realtek  
  kmod-phy-smsc  
  [kmod-r8125](https://github.com/sbwml/package_kernel_r8125)  
  kmod-r8152  
  kmod-r8168  
  kmod-tg3  
  kmod-tulip  
  kmod-via-velocity  
  kmod-vmxnet3

### 固件预览

#### 概览

![概览](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/1.webp)

#### 新版netdata实时监控

![实时监控](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/2.webp)

#### DiskMan 磁盘管理

![磁盘管理](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/3.webp)

#### Argon 主题设置

![Argon 主题设置](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/4.webp)

#### AdGuardHome广告屏蔽工具

![luci-app-adguardhome](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/5.webp)
![AdGuardHome](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/11.webp)

#### SmartDNS DNS服务器

![SmartDNS](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/6.webp)

#### 文件助手

![文件助手](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/7.webp)

#### Socat网络工具

![概览](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/8.webp)

#### Turbo ACC 网络加速

![概览](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/9.webp)

#### ZeroTier虚拟局域网

![概览](https://raw.githubusercontent.com/chenmozhijin/OpenWrt-K/main/img/10.webp)

## 感谢

 感谢以下项目与各位制作软件包大佬的付出

+ [openwrt/openwrt](https://github.com/openwrt/openwrt/)
+ [coolsnowwolf/lede](https://github.com/coolsnowwolf/lede)
+ [Lienol/openwrt](https://github.com/Lienol/openwrt)
+ [immortalwrt/immortalwrt](https://github.com/immortalwrt/immortalwrt/)
+ [wongsyrone/lede-1](https://github.com/wongsyrone/lede-1)
+ [Github Actions](https://github.com/features/actions)
+ [softprops/action-gh-release](https://github.com/ncipollo/release-action)
+ [dev-drprasad/delete-older-releases](https://github.com/mknejp/delete-release-assets)
