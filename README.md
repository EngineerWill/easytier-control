# EasyTier Control 双网集中管理

用一台 Linux 云服务器管理分散在不同地点的 Windows 电脑和 Linux 服务器，让管理员决定哪些设备可以加入业务网、使用哪个虚拟 IP，以及何时撤销访问。已获批的设备优先通过 P2P 通信，无法直连时经业务中继转发。

支持 Ubuntu 22.04 / 24.04 x86_64 服务器，Windows x64 和 Ubuntu x86_64 客户端。可和旧版单网 EasyTier 并行试用。新部署使用独立目录、端口、证书和服务名，不覆盖旧节点。

[GitHub 正式版](https://github.com/EngineerWill/easytier-control/releases/latest) · [快速部署](#安装入口) · [更新中心](#通过管理网发布升级) · [本地升级与回退](#版本选择与回退) · [查看节点](#查看节点) · [业务网排障](#业务网检查与密钥修复) · [部署指南](docs/deploy.md) · [Windows 独立模式](vendor/easytier/windows/README.md) · [设备审批](#ssh-终端管理台) · [隔离测试](#隔离验证)

## 通过管理网发布升级

**v1.2.0 试验版。** 服务器自动缓存，管理员决定谁能获取，设备使用者在本机确认安装。先用测试站点和一台非关键设备验证，保留独立 SSH 或云控制台。旧版 v1.0.x、v1.1.0 客户端首次使用前需要更新一次维护入口。

| 步骤 | 操作 |
|---|---|
| 1. 更新服务器 | 已部署的 Ubuntu 服务器先备份，再进入新版通用包解压出的 `EasyTier-Server`，执行 `sudo bash install.sh update --offline`。沿用原站点和授权，不必重新填写模板。全新站点看[安装入口](#安装入口) |
| 2. 准备候选版本 | 登录[网络控制台](https://10.240.61.1:12443/)，在同一浏览器打开[更新中心](https://10.240.61.1:12445/updates)。初次可以直接选「本站安装包」。也可用服务器 `sudo etctl` 菜单 **10** |
| 3. 接入旧客户端 | 从更新中心下载 `EasyTier-Update-Setup.zip`，核对摘要并完整解压。Windows 双击 `Enable-Updates.cmd`，Ubuntu 执行 `sudo bash enable-updates.sh`。本步骤不重启服务。新装的 v1.2.0 客户端跳过这一步 |
| 4. 管理员试用 | 选一个候选版本，点「管理员试用」并输入 `TRIAL`。在管理员电脑重新打开终端运行 `etctl`，选 **6**，确认目标并输入 `UPDATE`。检查管理网和业务网，查看更新中心的设备版本 |
| 5. 向全体发布 | 测试通过后点「向全体发布」，输入 `PUBLISH`。所有仍有管理网授权的客户端和服务器本机都可用菜单 **6** 检查和安装。Linux 使用 `sudo etctl`。发布不会强制设备重启 |

只升级控制程序时，客户端优先复用通过校验的本地核心，只下载对应平台的控制程序。缓存缺失或损坏会从管理网补取。**下载前后管理连接必须可用**，全部文件到齐、校验通过后才短暂重启双网。业务网故障不影响管理网可达时的下载。

[更新中心操作与故障处理](docs/deploy.md#通过管理网分发升级包) · [发布流程与信任边界](docs/design.md#更新中心)

## 管理网运维

1. 在指定管理员设备上登录 [网络控制台](https://10.240.61.1:12443/)，用同一浏览器打开 [业务管理](https://10.240.61.1:12445/network)。修改过管理地址时，请使用实际地址。原来的设备审批页也有入口。
2. 查看各设备的管理回报、分配地址、实际业务 IP 和对端情况。业务断开时可以指定一台在线设备重新同步或重启业务实例，也可单独重启公网中继。
3. 用「换业务密钥」生成随机密钥，或用「更换网段」让在线终端检查路由。原生网页的本站业务网设置也经过相同校验。管理网络、邻居授权和业务配置分别维护。
4. 先查看实际连通性，再决定是否回退。配置变更会造成短暂业务中断，设备离线时不会立即生效。详情见[管理网运维说明](docs/deploy.md#通过管理网维护业务网络)。

只想看操作流程时，在项目目录运行 `python3 -I -B tools/management_preview.py`，打开 `dist/preview/EasyTier-Updates-Demo.html` 试用更新中心，或打开 `dist/preview/EasyTier-Control-Demo.html` 体验业务管理。两页都使用虚构设备，禁用网络请求，刷新即可重置。

## 安装入口

**新站点只需在服务器填一次地址。管理员和普通成员拿到各自的 ZIP 后，都不用再编辑配置。** 已有站点请直接看[用本地包升级](#用本地包升级)。

1. 取得可信的 `EasyTier-Server.zip` 和同名 `.sha256` 文件。私有仓库需要用有权限的账号登录 [GitHub Releases](https://github.com/EngineerWill/easytier-control/releases/latest) 下载，也可以使用管理员提供的本地包。通用服务器包只含程序与空白模板。
2. 云安全组和主机防火墙为管理网放行 TCP `12120`，为业务网放行 TCP/UDP `12110`。保留 SSH 和旧网端口。网页、配置、续期和 RPC 端口仅供内部使用，详见[端口清单](docs/deploy.md)。
3. 通过 SSH 在 Ubuntu 上校验并解压到空目录，编辑 `server.conf`。将 `PUBLIC_HOST` 填成实际公网 IPv4 或域名，不带协议和端口。默认首台管理员标识为 `admin-pc`。部署完成后终端会显示两类包的路径、证书摘要和管理入口。

```bash
sha256sum -c EasyTier-Server.zip.sha256 &&
python3 -m zipfile -e EasyTier-Server.zip . &&
cd EasyTier-Server &&
nano server.conf &&
sudo bash install.sh --check &&
sudo bash install.sh
```

**网段在首次部署前选择。** 默认管理网 `10.240.61.0/24`，业务网 `10.240.62.0/24`。例如需要把业务网改到 `10.88.20.0/24`，在 `server.conf` 中设置 `BUSINESS_CIDR=10.88.20.0/24`。两张网不能重叠，还要避开云内网、各地局域网及旧 VPN。已部署站点请通过新版管理页更换业务网段。重跑安装不会迁移已有设备。[更改地址的适用范围](docs/deploy.md#选择网段和固定地址)

### 分发客户端与批准入网

| 给谁 | 从服务器安全取回 | 解压后的操作 |
|---|---|---|
| 指定管理员 | `/opt/easytier-control/data/exports/<设备名>/EasyTier-Admin-<设备名>.zip` | 仅本人使用。Windows 双击 `install.cmd`，Ubuntu 运行 `sudo bash install.sh` |
| 普通成员 | `/opt/easytier-control/downloads/EasyTier-Join.zip` | 同样方式安装，等待审批。向管理员提供屏幕上的 8 位核对码 |

**管理员包内有私钥，一台设备一个包。** 普通成员包带有限期的申请凭据，可交给本站成员，不要公开。服务器上使用 `sudo etctl packages` 检查并修复两类包。两个包均有同名 `.sha256` 文件。

**普通成员** 安装时保持窗口打开。管理员在服务器执行 `sudo etctl tui`，按 **1** 打开「待审批」，用 ↑↓ 选设备，按 **A** 输入申请人提供的 8 位核对码。批准一次即可。电脑名可以重复，务必核对完整标识和核对码。

**管理员电脑** 先取得管理权限。如也要访问业务网，等安装并登记后，在服务器执行 `sudo etctl approve admin-pc`，或在管理台按 **3** 选设备后按 **A**。有多个管理员时用实际标识替换 `admin-pc`。

**Windows 网页管理可选。** 核对服务器的 CA 摘要，一致且信任时输入 `TRUST`。默认在管理员电脑上打开 [控制台](https://10.240.61.1:12443/)，使用浏览器证书登录，再用同一浏览器打开[审批页](https://10.240.61.1:12445/)。账号为 `admin`，密码由本站随机生成。只在私密的服务器终端用 `sudo cat /opt/easytier-control/data/admin-login.txt` 查看。只用 SSH 管理可跳过证书导入。

从 Git 项目部署时，可直接创建只有 `PUBLIC_HOST` 的 `server.conf`，再运行 `sudo bash install.sh`。保留原菜单入口 `sudo bash install.sh menu`。本地构建服务器 ZIP 可执行 `python3 -I -B tools/package.py --server-only`，默认不会加入工作目录里的配置。

## 查看节点

**Ubuntu 输入 `sudo etctl`，Windows 在新终端输入 `etctl`。** 输入数字并回车，查询后可以继续选择。

```text
EasyTier Control · 本机管理
  1  业务网节点
  2  管理网节点
  3  服务器管理台（客户端显示入网帮助）
  4  查看运行状态
  5  重启本机服务
  6  检查本站更新并升级
  7  回退版本
  8  卸载本机服务并保留备份
  9  业务网检查与密钥修复（仅控制服务器）
 10  更新中心（缓存、试用、发布，仅控制服务器）
  0  退出
```

普通电脑选 **1** 看业务 IP 和通信路径，选 **2** 查看管理连接。第 **3** 项在服务器上进入审批与设备管理，在客户端上打开入网帮助。Windows 管理员电脑也属于客户端。

节点表中 `Local` 是本机，`p2p` 表示直连，`relay` 表示经中继。云端业务中继不创建业务虚拟网卡，IP 一栏可以为空。只看这一行无法判断远端电脑是否获批。可在服务器用 `sudo etctl devices` 核对登记、授权与分配地址。

**只修复菜单或命令补全**，在每台机器上解压新版服务器包，进入 `EasyTier-Server` 目录。Ubuntu 运行 `sudo bash install.sh register-cli`，Windows 在 PowerShell 运行 `.\app\install.cmd register-cli`。重新打开终端。仅注册命令不会升级常驻服务或重启。详见[命令补全与修复](docs/deploy.md#系统命令)。

## 业务网检查与密钥修复

两台设备都拿到了业务 IP，节点表却各自只剩 `Local` 时，请在 **Ubuntu 控制服务器** 运行 `sudo etctl doctor`。菜单 **4** 也会显示检查摘要。它会对比控制台和本机中继的网络标识、业务密钥、安全模式、网段、组网方式与初始节点，不显示密钥。

- **只有业务密钥不一致**，且中继原密钥仍可信时，选择菜单 **9** 或执行 `sudo etctl repair-biz-key`。确认方向后输入 `REPAIR`。程序先保存受保护的备份，再将中继原密钥写回控制台。配置一致时不会重复写入。
- **因泄露正在换密钥**，请取消修复，避免恢复已弃用的密钥。若还有网段或入口等差异，先核对站点设置。
- **确认恢复**，刷新已打开的管理网页，等待配置同步。用两台设备各自的菜单 **1** 核对业务对端，再测试实际业务。只看到无 IP 的中继无法证明终端间已连通。

已有 v1.0.0 或 v1.0.1 站点，可在新版 `EasyTier-Server` 目录运行 `sudo bash install.sh register-cli` 启用新菜单和维护命令，无需重启或重新分发客户端。完整升级另见[本地包升级](#用本地包升级)。[详细排障步骤](docs/deploy.md#业务网检查与密钥修复)

## 安装后的系统命令

习惯直接输入命令时，原有快捷方式仍可使用。

| 目的 | Ubuntu | Windows 新终端 |
|---|---|---|
| 业务网节点 | `sudo et-biz peer` | `et-biz peer` |
| 管理网节点 | `sudo et-mgmt peer` | `et-mgmt peer` |
| 业务网路由 | `sudo etctl route` | `etctl route` |
| 管理网路由 | `sudo etctl mgmt route` | `etctl mgmt route` |

Windows 上，`etctl doctor` 检查双网连接，`etctl status` 查看本机状态。`install.cmd doctor` 可在新版包中运行。若提示缺少命令工具，请先执行上面的 `register-cli`。不带业务 IP 的中继不计入其他业务终端。

- 两端都支持 `etctl start`、`etctl stop` 和 `etctl restart`，Ubuntu 前面加 `sudo`。停止和重启会断开本机双网，请保留独立登录通道。
- `install.cmd -Help` 查看双网安装参数。独立单网模式参考 [Windows 独立模式](vendor/easytier/windows/README.md)。
- 已授权的 Windows 本机任务可使用 [Dot 只读诊断技能](skills/easytier-status/SKILL.md)，项目不会自动授予设备访问权限。

## SSH 终端管理台

在已安装本版服务的 Ubuntu 服务器上，在节点菜单按 **3**，或直接运行 `sudo etctl tui`。也可在服务器包目录执行 `sudo bash install.sh tui`。旧版先按[部署指南](docs/deploy.md#终端管理台)更新服务端，无需重装客户端。通过 SSH 管理无需浏览器证书，无需开放额外端口。

| 在服务器上执行 | 用途 |
|---|---|
| `sudo etctl queue` | 查通用包的待审批申请、设备标识与核对码 |
| `sudo etctl queue --all` | 查审批结果和同步进度 |
| `sudo etctl devices` | 查管理员和普通设备的管理连接、业务授权、分配地址与中继可见性 |
| `sudo etctl issue admin-backup --admin` | 为另一台管理员电脑签发独立身份和专属包 |
| `sudo etctl approve admin-pc --ip 10.240.62.40` | 允许已登记设备进入业务网并指定地址，省略 `--ip` 让中台分配 |
| `sudo etctl packages` | 检查并修复两类安装包，列出有效管理员包及普通成员包 |
| `sudo etctl join-package` | 校验通用包并打印本机路径和 SHA-256 |

使用专属 `client.conf` 的管理员不经过待审批队列。在管理台按 **3** 进入「设备与业务网」，选中设备后按 **A** 授权或指定业务 IP。使用通用包的新设备在 **1**「待审批」中核对并批准。

## 两份模板

| 文件 | 用途 |
|---|---|
| [server.conf.example](server.conf.example) | 首次安装预填公网地址、管理员、端口和两个网段。`DEVICES` 只为手工逐台签发保留 |
| [client.conf.example](client.conf.example) | 管理员或手工签发的专属格式。实际文件由云端签发，含私钥，一机一份 |

普通用户使用通用包自带的 `join.json`，无需编辑模板。包内含可重复使用的受限凭据，请勿公开。默认有效期 30 天，过期或泄露时可在审批页更换，已完成接入的设备继续使用各自的凭据。新服务名为 `easytier-control.service` 或 `EasyTierControl`。

## 两张网分别做什么

| 网络 | 用途 | 谁能访问 |
|---|---|---|
| 管理网 | 设备登记、接收配置、远程维护。常驻在线，断开后重连 | 通用凭据只能申请。获批后使用独立凭据。指定管理员设备有网页权限 |
| 业务网 | 文件共享、远程桌面和业务系统等实际流量 | 管理员明确批准的设备。地址自动分配并保留，也可以手动指定 |

![双网架构，业务流量直连，管理网连接云端](docs/figures/topology.svg)

图中的网段和端口是安装默认值，部署前要排除与现场路由冲突。管理实例和业务实例在同一台设备上分别运行，管理电脑关机不影响其他设备正常接入。

## 设计思路

- **先有独立的管理连接，再接收业务配置。** 如果登录中台本身就依赖业务网，业务网地址配错后，管理员可能失去修复通道。管理实例使用本地凭据启动，业务实例只接收已批准的网络配置。
- **分别控制设备、管理员和业务权限。** 管理凭据和业务网成员资格分别核验。管理网页额外检查来源、管理员证书和登录会话。通用凭据仅能提交和查询接入申请，审批与配置服务分别验证权限。
- **中台负责配置，终端负责传输。** 中台无需转发日常文件流量。业务实例单独缓存配置，已获批设备在中台故障时仍有机会恢复连接。
- **先验证再替换。** 换发凭据时先测试新凭据，升级前核对来源和 SHA-256，切换后检查服务状态。失败时保留仍然可用的旧凭据，或重试已验证的离线程序包。

## 隔离验证

从仓库根目录选择与当前操作系统对应的命令。每次默认先查询官方最新稳定版，失败时使用仓库内置的 [v2.7.2 回退包](vendor/easytier/README.md)。需要完全离线时，在命令后加 `--offline`。测试不需要公网服务器地址或真实密钥。

### Linux 双网全流程

推荐 Ubuntu 24.04 x86_64。使用普通用户，需要支持用户、网络、PID 命名空间，以及 TUN、veth、网桥和 nftables。依赖 Python 3.12+、iproute2、util-linux、iputils-ping、nftables、OpenSSL 和 GNU coreutils。

```bash
python3 -I -B release.py test
```

在已安装 Ubuntu 24.04 的 Windows WSL2 环境，也可从 PowerShell 启动同一测试。

```powershell
wsl.exe -d Ubuntu-24.04 --exec python3 -I -B release.py test
```

通用包下载、同名设备审批及撤权的独立验证命令见[通用包验收记录](docs/verification.md)。

运行器会创建一台模拟云服务器和三台模拟设备。它会验证管理员证书、审批前后的网络访问、手动改 IP、直连与中继、离线恢复、换发和吊销。一般需要几分钟，单次隔离测试最长 12 分钟。最后显示 `OK` 且退出码为 0 表示全流程完成。

### Windows 本机兼容性

在 Windows x64 的普通 PowerShell 窗口运行，需要 Python 3.10+ 和 Python Launcher。

```powershell
py -3 -I -B .\release.py test
```

程序在本机回环地址启动临时节点，检查管理网凭据、重连和业务实例独立性。各项显示 `PASS` 且退出码为 0 表示通过。此项不创建虚拟网卡，不注册 Windows 服务，不能替代跨设备实网验收。

## 设备从登记到入网

![通用包申请，管理员核对，获批设备换为独立凭据并接收配置](docs/figures/admission.svg)

1. **申请接入。** 临时管理连接只能访问申请服务。安装器根据包中的站点 CA 校验服务端。每次申请默认有效 15 分钟，未获批不会发放正式身份。
2. **核准与下发。** 获批设备经原连接领取自己的凭据，关闭临时实例，重新建立常驻管理连接。服务验明凭据和登记的设备 ID 后，自动将其加入业务网。控制台分配并保留 IP，需要时可手动指定。
3. **检查连通性。** 确认设备的业务网卡已有预期 IP。试部署的业务 RPC 使用 `127.0.0.1:16789`，原隔离验证使用 `127.0.0.1:15889`。路径显示 `p2p` 表示直连，显示 `relay` 表示经中继。确认双方互访后再交付。
4. **撤销权限。** 从业务网络移除成员可取消业务访问。设备退役或丢失时还要单独吊销管理凭据。如果是管理员设备，同时撤销其证书和后台会话。

## 一年期管理凭据

完成接入后，每台设备拥有独立凭据。有效期 365 天，剩余 60 天时进入自动换发窗口。换发只影响管理网接入，不改变业务网成员资格和管理员身份。已过期或已吊销的凭据必须重新授权。

![管理凭据到期检查、重新签发、上线验证及回退](docs/figures/renewal.svg)

续期逻辑在 [renewal.py](lab/renewal.py) 中实现。设备使用独立身份请求新凭据，服务端验证新凭据确实已上线后才撤销旧凭据。换发失败时恢复仍然有效的旧凭据，按 5 分钟、15 分钟、1 小时、6 小时的间隔重试，之后每 6 小时重试。实验会主动触发检查并验证重试，不需要等一年。新部署的常驻客户端会执行到期检查，独立于网页登录和业务网络。详见[续期机制与异常恢复](docs/operations.md)。

## 版本选择与回退

如果在网页修改了控制台 `admin` 密码，请在云端执行 `sudo etctl sync-admin` 同步服务端凭据。首次安装无需执行。

### 用本地包升级

**服务器首次采用更新中心或管理网不可达时，用已核验的本地包。** 先备份站点并保留独立的 SSH 或云控制台连接。将新版通用服务器 ZIP 解压到新目录，进入 `EasyTier-Server`。不必填写新模板，也不用重新申请身份。先升级服务器并核对两张网的节点，再逐台升级客户端。

| 升级哪台机器 | 在这台机器上执行 |
|---|---|
| Ubuntu 服务器或 Ubuntu 客户端 | `sudo bash install.sh update` |
| Windows 客户端 | `.\app\install.cmd update` |

这两条命令使用包内的控制程序，优先获取官方稳定核心，失败时尝试随附 v2.7.2。需要明确使用随附核心时，Ubuntu 追加 `--offline`，Windows 追加 `-Offline`。安装包旧于本机控制程序或维护工具时会停止，正式回退请用菜单 **7**。升级会短暂重启服务。

### 在线检查与回退

菜单 **6** 和 `etctl update` 都只读本站的发布记录。管理网不可用或没有批准的版本时保留现有程序。服务器默认每 6 小时同步 [EasyTier Control](https://github.com/EngineerWill/easytier-control/releases/latest) 和 [EasyTier 核心](https://github.com/EasyTier/EasyTier/releases/latest) 正式版，遇到访问限制时保留现有发布。测试分支可手工导入无凭据通用包。

首次安装和手工运行本地完整包仍可按原设置查询官方核心。需要全程离线时使用 `-Offline` 或 `--offline`。菜单 **7** 只在本机执行回退，适合升级后遇到兼容问题的设备。

| 操作 | Ubuntu 服务器或客户端 | Windows 客户端 |
|---|---|---|
| 只查版本，不下载 | `sudo etctl check-update` | `etctl check-update` |
| 检查并升级 | `sudo etctl update` | `etctl update` |
| 回退程序 | `sudo etctl rollback` | `etctl rollback` |
| 卸载本机服务 | `sudo etctl uninstall` | `etctl uninstall` |

- **升级** 在显示本机和目标版本后输入 `UPDATE`。校验通过后备份并短暂重启本机服务。没有新版本时不下载、不重启。新版本启动失败会尝试恢复升级前的程序与数据。
- **回退** 输入 `ROLLBACK` 后恢复上一版程序，保留当前配置和授权记录。没有上一版且核心较新时可回退到已校验的随包核心。跨版本数据库可能不兼容，操作前请单独备份。
- **卸载** 输入 `DELETE` 确认。会保留含私钥的受保护备份。设备退役还应在服务器撤销业务权限及管理凭据。
- Windows 维护操作会按需弹出系统授权。断网、下载失败、维护入口损坏时可用[安装包维护命令](docs/deploy.md)。

以下 `release.py` 命令只操作仓库内运行目录，适合隔离验证。真正注册系统服务请使用前面的安装入口。

![优先下载稳定版，失败时重试仓库基线](docs/figures/fallback.svg)

| 用途 | Linux | Windows PowerShell |
|---|---|---|
| 隔离测试 | `python3 -I -B release.py test` | `py -3 -I -B .\release.py test` |
| 测试通过后准备项目内运行文件 | `python3 -I -B release.py install` | `py -3 -I -B .\release.py install` |
| 检查已选版本，异常时自动回退 | `python3 -I -B release.py verify` | `py -3 -I -B .\release.py verify` |
| 直接测试并选用回退版 | `python3 -I -B release.py install --offline` | `py -3 -I -B .\release.py install --offline` |

`test` 只运行测试。`install` 将不同版本分目录保存在 `runtime/<平台>/`，用 `current.json` 记录选中的目录。运行 `verify` 会检查已安装文件并复测运行状态。查询、校验、解压或运行验证失败时，最多重试一次仓库基线。两次均失败时保留原选择并报错。这些命令按需运行，不常驻监控生产服务，也不会降级已迁移的生产数据库。

## 断线与撤权

![管理网断开后，撤权在恢复同步时生效](docs/figures/offline.svg)

**离线策略会影响撤权。** 中台不可用时，已批准设备优先沿用本地缓存。设备与管理网断开期间，后台撤权可能无法立即阻断旧连接。敏感资源还应在业务服务端独立校验访问权限。

## 常见问题

| 现象 | 处理方法 |
|---|---|
| `unshare` 权限不足或找不到 TUN | 使用支持非特权命名空间和 TUN 的 Linux 测试机。保留隔离参数，不要直接在宿主网络运行测试程序 |
| 发行包校验失败 | 检查系统、架构和版本。对照 [官方摘要](https://github.com/EasyTier/EasyTier/releases/expanded_assets/v2.7.2) 恢复正确的 ZIP，勿修改校验值绕过检查 |
| GitHub 返回 403 或网络超时 | 查看输出中的实际版本。出现“已验证仓库基线”表示已使用离线包，还需等待该次测试通过 |
| 设备离线超过凭据有效期 | 管理员重新核对并发放管理网凭据。不要用过期凭据绕过审批 |
| 中台分配了地址，客户端暂时无网卡 | 等待配置同步，核对设备在线状态、成员资格和实际网卡。分配记录可能先于实际生效 |
| 节点始终走中继 | 先检查业务实例的监听地址，再检查防火墙和 NAT。隔离网络直连成功不保证跨运营商也能直连 |

## 相关文档

- [一键部署和管理命令](docs/deploy.md)
- [网络拓扑、端口和授权边界](docs/design.md)
- [续期、自动回退与验证方法](docs/operations.md)
- [隔离验收报告及适用范围](docs/verification.md)
- [离线基线、上游源码和校验值](vendor/easytier/README.md)

流程图由 [tools/draw.py](tools/draw.py) 生成。编辑后运行 `python3 tools/draw.py` 即可更新 [SVG 文件](docs/figures/)，无需安装额外绘图库。

请勿将真实凭据、管理员证书私钥、运行配置、数据库或日志提交到 Git。实验中的账号、代理和防火墙规则只用于验证。
