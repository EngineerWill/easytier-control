# EasyTier Control 部署与维护

Ubuntu 22.04 / 24.04 x86_64 云服务器，Windows 10/11 x64 或 Ubuntu x86_64 客户端。保留 SSH 和原服务，解压到新目录。首次部署在解压后的目录进行。安装成功后，日常管理使用 `etctl`。

## 1　选对安装包

| 使用者 | 所需文件 | 启动方式 |
|---|---|---|
| Ubuntu 服务器 | `EasyTier-Server.zip`，填好 `server.conf` | `sudo bash install.sh` |
| 每台管理员设备 | 单独的 `EasyTier-Admin-<设备名>.zip`，已含专属 `client.conf` | Windows 双击 `install.cmd`，Ubuntu 运行 `sudo bash install.sh` |
| 普通成员 | 同一站点的 `EasyTier-Join.zip`，已含 `join.json` | 同样方式安装，等管理员核对并批准 |
| 已安装的旧客户端 | 更新中心提供的 `EasyTier-Update-Setup.zip` | Windows 双击 `Enable-Updates.cmd`，Ubuntu 运行 `sudo bash enable-updates.sh` |

新装客户端需完整解压，保留 `payload/`。不要把管理员和普通成员两个包解压到同一目录。两种包在站点部署时生成，GitHub 构建产物只包含服务器程序和空白配置模板。传统平台包和手工专属文件仍可使用。

使用管理员提供的可信本地包，或从 [GitHub Releases](https://github.com/EngineerWill/easytier-control/releases/latest) 下载 `EasyTier-Server.zip` 和 `EasyTier-Server.zip.sha256`。私有仓库需要先登录有权限的账号。Ubuntu 执行 `sha256sum -c EasyTier-Server.zip.sha256`。Windows 可运行 `Get-FileHash .\EasyTier-Server.zip -Algorithm SHA256` 并逐位核对。摘要不一致时请停止。

首次只填 `PUBLIC_HOST`，不带协议和端口。多个管理员可设 `ADMIN_DEVICES=desk,laptop`，使用英文逗号、小写字母开头，最多 32 个小写字母、数字或短横线。普通成员不必预填。扩展选项见 `app/server.conf.example`。

### 选择网段和固定地址

默认管理网为 `10.240.61.0/24`，业务网为 `10.240.62.0/24`。**首次部署前**，可以在服务器包根目录的 `server.conf` 里改网段。例如，保留原管理网，把业务网改成 `10.88.20.0/24`。保留实际的 `PUBLIC_HOST`，只在文件中添加或修改以下一行，不要重复同名字段。

```ini
BUSINESS_CIDR=10.88.20.0/24
```

- `MGMT_CIDR` 和 `BUSINESS_CIDR` 都支持 `10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16` 内的 `/16` 到 `/29` 私网。填写网段起始地址。每台设备都要避开现有路由。
- 管理网首个可用地址留给服务器，最高四分之一留给临时申请。业务中继无需业务虚拟 IP。已授权终端由中台自动分配并保留地址。要指定单台 IP，在服务器执行 `sudo etctl tui`，按 **3** 选设备，按 **A** 填入业务网内的空闲地址。
- **已有站点不会通过重跑安装、重启或升级迁移网段。** v1.0.x 不会同步修改后的网段。使用本分支试验版时，按下方「通过管理网维护业务网络」操作。换段前请备份并保留独立登录通道。

### 离线安装

`OFFLINE=false` 是默认值，安装时优先获取官方稳定核心，受阻时使用随包的 v2.7.2。`OFFLINE=true` 让新安装使用随包核心，Ubuntu 也不会运行 apt，系统依赖要提前准备好。它不会断开管理网、业务网或配置同步。站点生成的客户端包带有该安装偏好。一次性指定随包版本可使用 Ubuntu 的 `--offline` 或 Windows 的 `-Offline`。升级时请按本文第 7 节选择。

## 2　开通新网的公网入口

| 位置 | 默认端口 | 处理 |
|---|---|---|
| 云安全组及主机防火墙 | TCP 12120 | 新管理网接入，允许客户端访问 |
| 云安全组及主机防火墙 | TCP 12110 和 UDP 12110 | 业务网接入和中继，允许客户端访问 |
| 旧 EasyTier | 11010 | 不关闭、不占用 |
| 管理网接口 `etctl0` | TCP 12443、12445、19444、22120、19443 | 分别为控制台、审批页、临时申请、配置下发、续期。禁止公网放行 |
| 云主机内部 | TCP 12111、22121 | 内部 Web API 和原始配置服务。禁止公网放行 |
| 每台主机本地 | TCP 16788、16789、16790 | 独立 RPC 和客户端内部连接，禁止公网放行 |
| 业务客户端 | TCP/UDP 12151 | 业务监听。无须统一把客户端公网端口映射到此端口，直连受 NAT 和防火墙影响 |

检查 IPv4 和 IPv6 规则。云安全组只为本项目增加前两行，保留现有 SSH、旧网和其他业务规则。请保留可独立使用的云厂商控制台，以备排查。

Linux 服务只管理专用 nftables 表 `inet et_control_v1`。原始配置服务可能监听所有地址，系统服务会在启动核心前安装主机侧访问限制。现有 UFW 等更严格的规则也可能阻止连接。若 Ubuntu 已开启 UFW，检查 `sudo ufw status verbose`，按需仅添加以下规则，不要关闭现有防火墙。

```bash
sudo ufw allow 12120/tcp
sudo ufw allow 12110/tcp
sudo ufw allow 12110/udp
sudo ufw allow in on etctl0 from 10.240.61.0/24 to 10.240.61.1 port 12443,12445,19444,22120,19443 proto tcp
```

修改过网段或端口时，同步修改安全组和 UFW 参数。以上 UFW 规则需要自行管理，卸载程序不会改动原 UFW 规则。若其他防火墙工具重置了 nftables，重新启动本项目服务并检查规则。

## 3　安装或升级云服务器

### 首次部署本项目

上传 `EasyTier-Server.zip`，在空目录校验、解压并编辑配置，已有预填配置则核对内容。需要预检时可先运行 `sudo bash install.sh --check`。

```bash
sha256sum -c EasyTier-Server.zip.sha256 &&
python3 -m zipfile -e EasyTier-Server.zip . &&
cd EasyTier-Server &&
nano server.conf &&
sudo bash install.sh --check &&
sudo bash install.sh &&
sudo etctl packages
```

`--check` 只检查文件、路由与本机端口。实际安装要求 systemd、TUN、Python 3.10+、iproute2、nftables、OpenSSL 和 CA 证书。非离线模式下如缺少依赖会调用 apt。默认先查询最新稳定版。首次对照验收如需固定已测试版本，可用 `sudo bash install.sh server --offline`，系统依赖需已安装。

安装完成后应看到 `easytier-control.service` 和“最近管理检查 正常”。数据保存在 `/opt/easytier-control/data`，和原来的 `/opt/easytier-node` 分开。安装过程会随机生成网络密钥，修改内置账号密码，禁用公开注册，创建业务网络和两个独立证书用途。不要将整个数据目录分发给客户端。

如果启动失败，先看安装窗口提示的组件、端口或退出码。在 Ubuntu 通过 `sudo journalctl -u easytier-control.service -n 80 --no-pager` 查看本机日志。启动时的本机 RPC 和内部 Web 端口不应在公网放行。

### 已经装过本项目双网服务

如果已经有 `easytier-control.service`，先备份 `/opt/easytier-control` 和控制台数据库，保留外部登录通道。本项目的内部端口 `12445` 和 `19444` 在主机防火墙中保留 TCP 和 UDP，服务只监听管理网 TCP。旧版首次升级会在停止服务前检查这两个端口，冲突时保留原服务，先处理端口冲突再升级。按第 2 节检查防火墙。将新版服务器包解压到新目录。填入同一个 PUBLIC_HOST 后运行一键命令即可。已明确填写且与原站点不同的字段会阻止自动部署，省略的选项继续沿用原值。若只想更新程序而不读新模板，可以直接执行以下命令。

```bash
sudo bash install.sh update
sudo bash install.sh status
```

该操作会短暂重启双网服务，继承已安装的配置、已签发的设备身份和业务网数据库。原有管理员可以直接登录设备审批页。已有普通客户端无需重新申请。只有旧版单网时走「首次部署本项目」，不要对旧目录运行这里的更新命令。

## 4　接入管理员设备

### 专属文件与证书

先用以下命令核对文件位置和 CA 文件的 SHA-256。在私密终端查看管理登录信息，文件三行依次是管理地址、账号、随机密码。

```bash
sudo ls /opt/easytier-control/data/exports
sudo sha256sum /opt/easytier-control/data/pki/ca.crt
sudo cat /opt/easytier-control/data/admin-login.txt
```

- 默认首台管理员领取 `/opt/easytier-control/data/exports/admin-pc/EasyTier-Admin-admin-pc.zip`。专属文件含凭据和私钥，只能用于目标设备。
- 增加另一台管理员设备可在云端运行 `sudo etctl issue admin-backup --admin`，给新设备取对应目录的文件。普通用户无法通过通用包申请成为管理员。
- 保留手工签发方式，如 `sudo etctl issue linux-01`。手工签发方式需要逐台交付文件并另外批准业务访问。日常增加普通用户无需此步骤。

如使用普通 SSH 用户和 SFTP，可先在该用户自己的安全目录创建受限副本，再通过 SFTP 下载。以下只复制一台设备的文件。下载后妥善清理该临时副本，不要将服务器目录改为全员可读。

```bash
mkdir -m 700 "$HOME/et-admin-pc"
sudo install -m 600 -o "$(id -un)" /opt/easytier-control/data/exports/admin-pc/EasyTier-Admin-admin-pc.zip "$HOME/et-admin-pc/EasyTier-Admin-admin-pc.zip"
```

### Windows 管理员

完整解压本机专属管理员 ZIP，双击 `install.cmd`，同意管理员权限请求。安装成功后可按提示核对 CA 并输入 `TRUST` 启用网页，也可回车跳过。已内置独立 Python 运行时，无须安装系统 Python。服务名为 `EasyTierControl`，目录为 `%ProgramFiles%\EasyTierControl`。

在解压目录打开普通 PowerShell。先用 `-Check` 检查配置、端口和路由，确认后再安装。查询状态无需携带 `client.conf`。

```powershell
.\install.cmd client -Check
.\install.cmd client
.\install.cmd status
```

首次预检无需提权。本机已有 EasyTierControl 服务时，复检需要读取受保护的安装记录，会弹出 Windows 授权窗口。安装器核对站点、设备和实际进程，只排除本服务正在使用的端口和虚拟网卡自动生成的路由。其他网卡或程序占用仍会报告。预检不改配置、不重启服务，也不会提交申请。

如果当前执行策略允许加载脚本，可直接运行 `.\install.ps1 status` 等同名命令。若 Windows PowerShell 提示禁止运行脚本，请用上面的 `.\install.cmd`，它仅为本次启动指定执行策略。两个入口共用提权逻辑，取消授权会终止操作。交互式安装和新开的管理员窗口会保留结果，按回车关闭。可用 `-Pause` 请求停留，或用 `-NoPause` 关闭退出等待，后者仍需完成 UAC 和操作本身的确认。

**仅管理员设备首次使用网页时**，使用登录浏览器的同一 Windows 账号执行下列命令。请确认授权后显示的账号与浏览器账号一致。通过独立可信渠道核对显示的 CA 文件 SHA-256 与服务器输出，完全一致才输入 `TRUST`。此操作将管理员证书与项目私有 CA 导入当前用户的证书库。若不信任服务器，请勿导入。

```powershell
.\install.cmd certificate
```

重开浏览器，默认访问 [管理网页](https://10.240.61.1:12443)，选择本机的管理员证书并登录。普通设备不要运行证书导入命令。卸载服务不会删除用户已导入的证书，设备退役时须在 Windows 当前用户证书库单独移除对应的管理员证书和 CA。

### Ubuntu 管理员

解压本机管理员 ZIP，进入 `easytier-control` 目录。脚本会读取随包的专属文件。

```bash
chmod 600 client.conf
bash install.sh client --check
sudo bash install.sh client
sudo bash install.sh status
```

如果这台 Linux 机器也负责网页管理，请将 `/opt/easytier-control/data/admin/` 中的 `management.p12` 和 `ca.crt` 安全地导入该设备浏览器，导入密码见同目录 `password.txt`。仅在核对服务器 CA 摘要后信任。

### 首台管理员打开审批页

在管理员设备上选择浏览器证书并登录默认控制台 [https://10.240.61.1:12443/](https://10.240.61.1:12443/)，用**同一浏览器、同一管理 IP** 打开 [https://10.240.61.1:12445/](https://10.240.61.1:12445/)。若更改过管理网段，替换为实际管理 IP。审批页使用本站业务网账号的现有登录会话。普通设备无权访问这两个页面。

如管理员电脑也需要和业务设备互访，待管理端登记后在云端执行 `sudo etctl approve admin-pc`。管理权限和业务网成员资格分别控制。其他手动签发的设备也按实际标识执行此命令。该标识取自 `sudo etctl devices`，可能与 Windows 电脑名不同。

## 系统命令

**日常查节点只需记一个入口。** Ubuntu 运行 `sudo etctl`，Windows 新开终端运行 `etctl`。输入数字后按回车。

| 选择 | 显示内容 |
|---|---|
| **1** | 业务网节点。查看业务 IP，以及 `p2p` 直连或 `relay` 中继路径 |
| **2** | 管理网节点。显示本机管理连接，通常用于确认服务器在线 |
| **3** | Ubuntu 服务器进入审批和设备管理，按 Q 返回。Windows 和 Ubuntu 客户端显示入网帮助 |
| **4** | 本机服务状态 |
| **5** | 重启本机服务，输入 `RESTART` 确认 |
| **6** | 对照 GitHub 正式版，输入 `UPDATE` 确认升级 |
| **7** | 校验上一版程序备份，输入 `ROLLBACK` 确认回退 |
| **8** | 输入 `DELETE` 卸载本机服务并保留备份 |
| **9** | 仅控制服务器显示。核对业务网配置，只有密钥一项不一致时才提示确认修复 |
| **0** | 退出菜单 |

Ubuntu 和 Windows 也支持直接查询，`etctl peer` 查看业务网，`etctl mgmt peer` 查看管理网。Ubuntu 的命令前加 `sudo`。普通客户端查不到其他设备的完整授权记录。云端业务中继采用 `--no-tun`，节点表里的业务 IP 可以为空。其他客户端没有地址时请同时核对授权、实际网卡和管理连接。

Windows 的 `etctl doctor --json` 提供只读诊断。两端都支持 `etctl start`、`etctl stop`、`etctl restart`，只操作本项目的双网服务。通过双网远程操作前请预留独立登录方式。独立单网模式见 `install.cmd official -Help`，详细说明位于完整项目的 `vendor/easytier/windows/README.md` 或客户端包内的 `payload/vendor/easytier/windows/README.md`。

Ubuntu 和 Windows 成功安装后会注册 [EasyTier 官方安装脚本](https://github.com/EasyTier/EasyTier/blob/main/script/install.sh) 提供的两个原生命令 `easytier-cli` 和 `easytier-core`。本项目继续由 EasyTier Control 服务管理双网进程。无需手动再启动核心或注册另一套服务。

| 命令 | 用途 |
|---|---|
| `et-mgmt peer` | 查询管理网，等价于 `easytier-cli -p 127.0.0.1:16788 peer` |
| `et-biz peer` | 查询业务网，等价于 `easytier-cli -p 127.0.0.1:16789 peer` |
| `easytier-cli --help` | 原生 CLI 帮助，保留上游默认 RPC。查询本项目双网时请指定端口或使用快捷命令 |
| `easytier-core --version` | 查看核心版本 |
| `etctl tui`、`etctl queue`、`etctl devices` | 仅 Ubuntu 服务器提供，启动终端管理台、查看待审批或查看设备 |

Ubuntu 客户端的 `sudo etctl status` 和 Windows 的 `etctl doctor` 会分别显示本机业务 IP 与有业务 IP 的对端数量。按不同的对端 IPv4 统计，排除本机地址、重复记录和无 IP 的中继。节点列表保留核心返回的原始记录。

**Ubuntu** 在上述命令前加 `sudo`。`/usr/local/bin` 只放不含密钥的可执行启动脚本，Bash 可以在 `sudo` 后补全命令名。实际程序和凭据仍在受保护的安装目录内。**Windows** 请重新打开终端。安装器将独立的 `%ProgramFiles%\EasyTierControl\commands` 目录追加到系统 Path，命令入口调用单独的只读工具副本。本地用户可以运行这些工具。服务目录中的凭据、数据和服务二进制保留原权限，无需修改 PowerShell 配置文件。

安装、同一设备重复安装和更新成功后均会检查命令。预检不会注册命令。系统已有同名工具时安装程序会提示并跳过冲突的入口，保留原工具。可以用 `command -v easytier-cli` 或 `Get-Command easytier-cli -All` 检查当前命令指向。找不到入口时，仍可使用第 6 节中的完整路径。

### 已安装的机器更新菜单与补全

从**新版**安装包运行一次，旧安装器无法生成新版菜单。Ubuntu 服务器和客户端在各自安装包目录运行以下命令。

```bash
sudo bash install.sh register-cli
sudo etctl
```

Windows 使用通用服务器 ZIP 时，在 `EasyTier-Server` 目录执行 `.\app\install.cmd register-cli`。使用新版客户端包时，在客户端包目录打开 PowerShell，运行 `.\install.cmd register-cli`，同意系统授权后重新打开终端，输入 `etctl`。旧版没有命令工具时，`doctor` 也会提示此修复方法。

这一步安装本机命令和受保护的维护程序，沿用原有服务、配置和设备身份，不重启服务。按 **6** 才会检查新版本并询问是否升级。它不会更新服务器已生成的客户端 ZIP。需要重新生成新版客户端包，或服务器尚未安装审批管理台时，按第 3 节更新服务器。无需把管理员专属包交给普通客户端。

### Ubuntu Bash 的 Tab 补全

在交互式 Bash 输入 `sudo et-mg` 后按 Tab，应补成 `sudo et-mgmt`。输入 `sudo et-b` 后按 Tab 可补全业务网命令。补全命令名不授予运行权限。

如果仍无补全，先检查 `command -v et-mgmt` 是否指向 `/usr/local/bin/et-mgmt`，并确认当前用户的 PATH 含 `/usr/local/bin`。极简系统可能未装 Bash 补全组件，可运行 `sudo apt install bash-completion` 后重新登录，或在已安装组件的当前 Bash 运行 `source /usr/share/bash-completion/bash_completion`。安装器不改写已有的 Shell 配置或 sudo 规则，不要放开 `/opt/easytier-control` 的权限。

卸载时只清理本项目创建且能验证归属的入口和本次新增的 Path 项。若命令被替换，安装程序会提示并保留它。

## 终端管理台

服务器管理员可以通过 SSH 处理与网页审批页相同的申请。使用已有的控制台账号配置，保留网页自身的证书和会话检查。终端访问只允许服务器本机管理员，服务在安装目录下建立权限为 `0600` 的 `admin.sock`，不新增 TCP 或 UDP 端口。

旧版请先按第 3 节备份并在新版 Ubuntu 包目录执行 `sudo bash install.sh update`，更新会短暂重启服务。若要沿用随包的 v2.7.2，可以使用 `sudo bash install.sh update --offline`。只替换安装脚本无法启用新版常驻服务的审批接口。客户端无需重装。

运行 `sudo etctl` 并选 **3**，或输入 `sudo etctl tui` 直接进入管理台。在服务器包目录中执行 `sudo bash install.sh tui`，也可在 `sudo bash install.sh menu` 菜单选 **10**。离开安装包目录后直接执行 `sudo /opt/easytier-control/app/etctl.py`。使用支持 UTF-8 的交互式终端，建议至少 80 列、24 行。通过 SSH 直接运行命令时可使用 `ssh -t` 分配终端。

| 页面 | 操作 |
|---|---|
| **1 待审批** | 按 ↑↓ 选中设备，向申请人核对 8 位核对码。按 A 批准或 D 拒绝，再输入核对码。批准只签发普通设备身份 |
| **2 全部记录** | 查看领取和业务网同步状态。前两页每 5 秒刷新，已完成的记录保留 7 天。最近一次申请结果不代表当前业务权限 |
| **3 设备与业务网** | 按 A 授权或修改 IP，留空则保留原地址或自动分配。W 撤销业务权限，X 吊销管理凭据。按提示输入完整设备标识确认。N 手工签发专属文件，输入 USER 或 ADMIN 选择权限，文件含私钥 |
| **4 部署包** | 查看成员包有效期和 SHA-256。按 B 检查并修复两类包。按 E 校验并显示路径或另存 ZIP。按 T 并输入 ROTATE 更换接入凭据，旧包及待审批、待领取的申请失效，已完成接入的设备不受影响 |

按 Tab 切换页面，PgUp/PgDn 翻页，**/** 搜索设备标识、显示名、地址或核对码，Esc 取消输入或清除搜索，R 刷新，Q 退出。业务地址由控制台分配，中继可见说明中继节点列表中有该地址。缺少该记录时仍需检查设备网卡与端到端通信。数据源不可用时显示「未知」。未匹配本站身份的业务成员可在 `devices` 输出中核对。

### 非交互查询和单条操作

安装 v1.0.1 或更新版本后，在服务器任意目录直接运行 `sudo etctl`。旧版可回到安装包目录，将 `sudo etctl` 替换为 `sudo bash install.sh`。查询命令也支持 `--json`。输出包含设备地址及核对码，只应保存在受控终端或受限文件中。

```bash
sudo etctl queue
sudo etctl queue --all --search office
sudo etctl devices --json
sudo etctl devices --search admin-pc
sudo etctl join-package
sudo etctl packages
```

以下操作按需单独执行。将示例标识替换为队列中实际的完整设备标识。交互审批会提示输入申请人的核对码，自动化调用可以传入 `--code`。同名设备需逐一核对。若网页已处理该申请，终端会拒绝重复操作。

| 目的 | 示例 |
|---|---|
| 批准通用包的入网申请 | `sudo etctl accept office-1a2b3c4d` |
| 拒绝通用包的入网申请 | `sudo etctl reject office-1a2b3c4d` |
| 给已登记的专属设备授权业务网 | `sudo etctl approve admin-pc` |
| 为已登记设备指定业务 IP | `sudo etctl approve admin-pc --ip 10.240.62.2` |
| 另存经过校验的通用包，文件权限 0600，目标不可已存在 | `sudo etctl join-package --output /root/EasyTier-Join.zip` |
| 更换通用接入凭据，需交互确认并重新分发 | `sudo etctl rotate-join` |

管理员和手工签发的设备不会进入通用包审批队列。管理网地址、网页权限和业务成员资格分别核验。设备管理优先用完整标识，业务网主机名可能与标识不同。网页改过 admin 密码后先执行 `sudo etctl sync-admin`。离线设备可能暂时使用旧业务配置，撤权后请确认同步结果。

## 5　普通用户安装通用包

1. 管理员在审批页点击「下载安装包」，将 `EasyTier-Join.zip` 和页面显示的 SHA-256 通过可信渠道发给用户。服务器也保留一份 `/opt/easytier-control/downloads/EasyTier-Join.zip`。包在服务器初次部署后生成，来自不同站点的包不能混用。
2. 用户核对文件摘要。Windows 可运行 `Get-FileHash .\EasyTier-Join.zip -Algorithm SHA256`，Ubuntu 可运行 `sha256sum EasyTier-Join.zip`。完整解压到空目录，确认有 `join.json`，无需编辑配置。
3. Windows x64 双击 `install.cmd` 并同意系统授权。Ubuntu x86_64 在解压后的 `easytier-control` 目录执行 `sudo bash install.sh client`。如需先做本机预检，可执行 `.\install.cmd -Check` 或 `bash install.sh client --check`。预检不会发起申请。
4. 安装器临时连接受限管理网，显示设备标识和 **8 位核对码**。把核对码通过已知可信渠道告知管理员，保持安装窗口开启。申请默认保留 15 分钟，等待时会定期显示剩余时间。
5. 管理员在「待审批」核对申请人和核对码，点「批准入网」并确认。拒绝或超时后，设备无法领取独立凭据。怀疑冒名时请拒绝，不要仅依据电脑名称批准。

设备显示名默认取本机名称，可重名。需要自定义时，在 PowerShell 中执行 `.\install.cmd -DeviceName "仓库电脑"`，或在 Ubuntu 执行 `sudo bash install.sh client --label "仓库电脑"`。最终设备标识带随机后缀，运维命令使用完整标识。

## 6　确认设备已入网

批准后客户端自动领取独立凭据，退出临时连接，建立常驻管理连接。服务确认新身份上线并核对机器 ID 后自动授权业务网。**通用包用户无需再执行一次 `approve`。** 先在审批页的「全部记录」查看进度，再在控制台的业务网成员中核对当前地址和权限。审批页保留最近 7 天的申请结果，当前成员资格以控制台为准。

| 现象 | 处理方法 |
|---|---|
| 申请期间窗口被关闭 | 同一台机器重跑同一安装包。有效期内会尝试续用申请，已领取且安装尚未完成时会复用保存在本机的独立身份 |
| 申请超时或被拒绝 | 先核实原因，重新运行可提交新申请 |
| 已批准但仍在同步 | 检查独立管理连接、设备登记、控制台账号和日志。领取后 30 分钟仍未完成会转为「需人工检查」，确认设备身份后可手动执行 `sudo etctl approve 设备标识` |
| 通用包过期或疑似泄露 | 在审批页点击「更换接入凭据」，下载并重新分发新包。旧凭据和未领取的申请失效。已经领取的独立凭据需逐台撤销 |
| 需要固定业务 IP | 默认自动分配并保留。可在控制台手动设置，或使用 `sudo etctl approve 设备标识 --ip 10.240.62.40`，先确认地址空闲 |

通用包默认有效 30 天。不要公开发布到 GitHub、网盘公共链接或群公告。更换凭据期间如果中断，审批页会暂停新申请和下载，服务将自动重试并核实旧凭据已经失效。已经获批并使用独立身份的设备不受更换影响。

### 通过管理网维护业务网络

**v1.1.0 及后续试验版。** 先在隔离站点完整部署试验版服务器和客户端。仅执行 `register-cli` 不会更新正在运行的服务。旧版终端不支持状态回报、路由检查或远程操作，换段前应完成终端升级。更新中心可以集中发布版本。安装需本机确认，不支持远程静默安装或任意系统命令。

指定管理员用自己的浏览器证书登录 `https://10.240.61.1:12443/`，再用同一浏览器访问 `https://10.240.61.1:12445/network`。也可在设备审批页点击「业务管理」。保留现有端口规则，管理页、配置服务及管理接口均不向公网开放。

| 目标 | 操作及影响 |
|---|---|
| 观察终端 | 管理回报与业务连接分别显示。终端在管理网连接正常时约每 6 秒回报一次，30 秒未更新会标记为无近期回报。分配 IP、终端实际 IP、其他有地址的终端数量和中继可见性分别核对 |
| 重新同步 | 选中在线设备，点击「重新同步」输入 `SYNC`。断开其本地配置连接，让官方核心重新连接中台。已执行只代表设备处理了请求，还需检查实际 IP 和通信 |
| 重启业务 | 选择单台设备或公网中继，再输入 `RESTART`。只重启目标业务进程，管理连接保留。远程设备操作有效期 60 秒，过期不再投递，离线或路由受阻时不可下发 |
| 更换业务密钥 | 点击「换业务密钥」，输入 `ROTATE`。服务器生成随机密钥，更新中台并单独切换中继。在线设备由官方配置服务重新下发。原生控制台也可更改业务密钥，推荐使用随机密钥 |
| 主动换段 | 清空成员的手动固定地址，等未完成的申请结束。点击「更换网段」，填入不重叠的私网并输入 `CHANGE`。检查通过后更新官方网络、站点记录、专属文件及服务器上的两类包。IP 尾号可能变化，文件共享、业务防火墙等配置需另行核对 |
| 修复既有密钥失配 | 确认中继原密钥仍可信后点「恢复中继密钥」，输入 `RESTORE`，将原密钥写回控制台。若原密钥已泄露，请勿恢复 |
| 回退业务配置 | 输入 `ROLLBACK` 恢复上一次业务配置。回退也会检查网段冲突，不覆盖授权和数据库。已废弃的密钥不应重新启用 |

在本项目的原生控制台入口修改本站业务网络，保存请求同样先经过变更检查。本站的网络标识、组网方式、安全模式和公网入口保持固定。直接改数据库、通过本机回环接口绕开管理页或手工修改文件不会触发这套同步。请避免同时在多个标签页编辑，保存后刷新旧页面。

**网段冲突和离线设备。** 新段与管理网、本机其他网络或已存在的路由重叠时会被拒绝。网段切换需要在线成员及时完成本机检查，只回报检查结论。已离线的设备暂时保留旧缓存，重连管理网时检查新段。有冲突时暂停配置连接并保留管理回报，解除冲突后重试。不会主动删除旧路由。已发送到用户手上的 ZIP 无法就地修改，换段后请从服务器取最新版用于后续新装。以后重跑服务器模板时记得同步 `BUSINESS_CIDR`，或直接用 `update` 保留站点记录。

**恢复边界。** 服务端变更前保存受保护的 `backups/managed-*.json`。这些文件含业务密钥，请勿上传。保存、启用中继或重建安装包失败时尝试恢复原配置。服务中断后会核对控制台实际结果再恢复，无法确认时保留变更记录并暂停新申请。处理原因后可在管理页点「处理未完成的变更」并输入 `RECOVER`。远端设备失联或应用不可达不会触发全网自动回退。网页报告成功以后，仍需检查各设备业务 IP 和实际通信。

### 业务网检查与密钥修复

管理网在线、网页显示成员运行中，但业务网节点各自只显示 `Local`，可能是控制台下发的业务密钥与中继启动时使用的密钥不同。**管理登录密码、管理网凭据和业务密钥用途不同**。`sync-admin` 用于登录密码同步，不能修复业务密钥。

1. 在公网控制服务器执行 `sudo etctl doctor`，或在菜单 **4** 看检查摘要。检查会通过回环地址登录本站 Web API，与本机保存的中继参数核对。它不修改业务配置。Windows 的 `etctl doctor` 只检查该客户端的连接状态。
2. 有网段、网络标识、安全模式、组网方式或初始节点差异时，先核对原站点记录。旧网和新网并行时，分配互不重叠的网段。云服务器业务入口默认是公网 TCP 和 UDP `12110`，管理入口 `12120` 和旧网端口 `11010` 不能代替它。
3. 若只有密钥不一致，且原密钥仍应继续使用，暂停其他管理员的网页编辑。选择服务器菜单 **9**，或执行 `sudo etctl repair-biz-key`。只有在交互终端输入大写 `REPAIR` 才会写入。回车取消。若因泄露主动换密钥，请勿使用此恢复命令。
4. 工具在确认后重新核对配置，将原网页配置保存至 `/opt/easytier-control/backups/web-before-<随机标识>.json`，权限为 `0600`。**备份含原网页密钥，请勿上传或转发。** 备份校验失败或发现设置变化时停止。写入后回读核对，响应丢失时不会重复提交。显示无法确认时请先重新检查。
5. 修复后刷新或关闭旧的网页标签，防止保存旧表单再次覆盖。等待两台设备同步，分别执行 `etctl peer`（Ubuntu 加 `sudo`）。有业务 IP 的对端重新出现后，再检查实际业务连通性。

v1.0.2 的服务器安装包也可直接对已有站点执行 `sudo bash install.sh doctor` 和 `sudo bash install.sh repair-biz-key`。只需更新命令入口时使用 `sudo bash install.sh register-cli`。查询脚本可调用 `sudo etctl doctor --json`，`ok` 表示配置是否一致，`can_repair` 表示是否只有业务密钥不一致，`checks` 是各项布尔值。检查通过时退出码为 0，存在异常或无法完成检查时为非零。

### 修改控制台密码后

自动授权和服务器管理命令使用本站 `admin` 账号。如果在控制台修改了密码，请在云端交互终端运行以下命令，并根据提示输入当前密码。未修改密码时跳过这一步。

```bash
sudo etctl sync-admin
```

输入时不会回显。服务端先验证 Web 登录和本站业务网访问权限，验证成功后才更新受保护目录里的 `secrets.json` 与 `admin-login.txt`。这个命令只同步已修改的密码。不要把密码写进命令行、项目配置或 Git。

等待约一分钟并分别运行状态检查。预期管理地址在 `10.240.61.0/24`，业务地址在 `10.240.62.0/24`。用另一台设备的实际业务地址验证互访。CLI 显示 `p2p` 时为直连，`relay` 时为中继。公网 NAT 条件会影响打洞结果。

```powershell
& "$env:ProgramFiles\EasyTierControl\bin\easytier-cli.exe" -p 127.0.0.1:16789 peer
```

```bash
sudo /opt/easytier-control/bin/easytier-cli -p 127.0.0.1:16789 peer
```

## 7　维护与退出测试

### 通过管理网分发升级包

**使用范围**　v1.2.0 试验版提供本站更新中心。仅服务器需要从 GitHub 同步公开正式版。客户端的 `etctl check-update` 和菜单 **6** 都使用管理网。管理网不通时可使用完整本地包恢复。

1. 已部署站点先备份，通过与双网无关的 SSH 或云控制台进入新版 `EasyTier-Server`。执行 `sudo bash install.sh update --offline`，再用 `sudo etctl doctor` 核对服务和业务网。该命令使用随包核心 v2.7.2，已安装更新核心时请先评估版本差异。不要卸载原站点。
2. 在已指定的管理员设备登录 `https://10.240.61.1:12443/`，同一浏览器访问 `https://10.240.61.1:12445/updates`。实际管理地址不同请替换。首次安装和更新服务器都不会自动批准新包。
3. **旧版客户端只做一次**。从页面底部下载 `EasyTier-Update-Setup.zip`，通过可信渠道交给旧设备，独立核对页面给出的 SHA-256。完整解压。Windows 双击 `Enable-Updates.cmd`，Ubuntu 运行 `sudo bash enable-updates.sh`。会更新本机受保护的维护程序和命令入口，保留运行中的服务、授权、管理证书和业务设置。请重新打开终端。缺少运行时或未安装本站客户端时请使用完整包。
4. 在「服务器缓存」中选「本站安装包」或核验过的新版本。先点「管理员试用」并输入 `TRIAL`。指定的所有管理员设备可查询和下载试用版，普通设备及服务器仍使用原来的全体发布。试用权限与业务网成员资格无关。
5. 在试用设备上选择菜单 **6**，核对签名、版本、摘要和下载量后输入 `UPDATE`。安装时双网会短暂断开。核对菜单 **1、2、4** 和业务应用，再查看网页「设备版本」。仅靠版本匹配无法证明应用已恢复。30 秒没有新回报的设备不会计入已匹配。
6. 在更新中心选择「向全体发布」并输入 `PUBLISH`，同时结束当前试用。其他客户端在各自菜单 **6** 确认安装。控制服务器本机的 **6** 只取全体发布，保留独立登录通道再操作。
7. 发布有问题时，选择「结束试用」输入 `END` 或「撤回分发」输入 `STOP`。下载后还会复核批准记录。撤回无法撤销已进入本机安装阶段的操作。已安装设备可按 **7** 选择本地回退。

**如何准备候选版本**

| 来源 | 行为 |
|---|---|
| 本站安装包 | 服务器按程序文件清单生成空白配置包。面向新站点或 GitHub 正式版落后于当前试验版的情况 |
| 自动缓存 | 服务启动约一分钟后进行首次到期检查。正常每 6 小时查一次，失败约 1 小时后再试。仅取公开正式版，不跟踪分支。只在两个系统的程序和核心都经过核验后展示候选版本 |
| 手工导入 | 将支持更新中心的无凭据通用服务器 ZIP 放在服务器上，独立核对摘要后执行 `sudo etctl updates import /root/EasyTier-Server.zip --sha256 完整的64位摘要`。导入完成后仍需要管理员确认发布。禁止导入站点凭据和客户端专属包 |

初次部署时 `OFFLINE=true` 会让更新中心默认暂停自动同步。网页「启用自动同步」输入 `ONLINE` 允许服务器获取正式版，「暂停同步」输入 `OFFLINE` 会保留已有缓存及发布。这项选择独立保存在本站数据中。单次安装参数 `--offline` 仅控制该次安装。

**SSH 入口**　服务器终端输入 `sudo etctl` 后选择 **10**，或输入 `sudo etctl updates`。直接命令如下。

| 操作 | 命令 |
|---|---|
| 查看候选和分发状态 | `sudo etctl updates list` |
| 手动同步正式版 | `sudo etctl updates refresh` |
| 试用或全体发布 | `sudo etctl updates trial` 或 `sudo etctl updates publish`，按提示选择版本 |
| 结束试用或撤回 | `sudo etctl updates end-trial` 或 `sudo etctl updates withdraw` |
| 开启或暂停自动同步 | `sudo etctl updates sync-on` 或 `sudo etctl updates sync-off` |

**故障处理**　若菜单 **6** 仍显示「正在查询两个 GitHub 仓库」，请先更新本机入口。若提示没有可用发布，管理员检查设备是普通成员还是管理员、站点是否批准了对应版本。若提示更新中心不可达，先核对菜单 **2**、管理凭据和服务端版本。签名错误、文件损坏、检查期间撤回或版本低于本机时不会安装，不要绕过校验。GitHub 查询受限只影响服务器后续缓存，已批准的包仍然可以在本站分发。

### 日常维护

Ubuntu 运行 `sudo etctl`，Windows 运行 `etctl`。服务端缓存程序不代表批准发布。确认发布后，安装也需要由每台设备在本机确认。

| 目标 | Ubuntu | Windows PowerShell |
|---|---|---|
| 只查本站可用版本 | `sudo etctl check-update` | `etctl check-update` |
| 预览版本并确认升级 | `sudo etctl update` | `etctl update` |
| 回退 | `sudo etctl rollback` | `etctl rollback` |
| 卸载 | `sudo etctl uninstall` | `etctl uninstall` |

1. 先备份站点，保证可直接登录云主机。建议先更新服务器，再逐台更新客户端。每次操作只影响命令所在的机器。Windows 会为需要访问受保护目录的操作请求管理员权限。
2. 按 **6** 查看本机版本和本站发布版本。输入 `UPDATE` 后从管理网获取所需文件，本机核验完成才备份并重启。回车取消。下载失败、版本未变或验证失败均不会触发服务切换。旧版若显示「无版本记录」，可通过首次升级建立版本记录。
3. 若切换失败，会尝试立即还原本次操作前的程序和数据。日后手动按 **7** 时只回退程序，保留当前成员、证书和数据库。无上一版备份且核心比内置版新时，使用本机缓存的已校验基线。找不到可用版本时不会强行降级。
4. 确认服务状态和两张网的节点，必要时核对业务 IP。正式升级后服务器会重新生成适配新版本的管理员包和普通成员包。不要公开发布它们。

### 使用本地安装包维护

同一个无凭据的 `EasyTier-Server.zip` 可以更新已经安装的服务器和客户端。核对 SHA-256 后解压到空目录，进入 `EasyTier-Server`，Ubuntu 执行 `sudo bash install.sh update`，Windows 执行 `.\app\install.cmd update`。无需填写新配置。先更新服务器，再更新各台客户端。用旧包升级时，程序会在停服前检查控制程序与维护工具版本，拒绝自动降级。

下表的 Windows 命令按客户端包根目录写，使用通用服务器包时将 `.\install.cmd` 换成 `.\app\install.cmd`。这里的 `update` 使用手上的控制程序代码并查询官方核心。

| 操作 | Ubuntu | Windows PowerShell |
|---|---|---|
| 状态 | `sudo bash install.sh status` | `.\install.cmd status` |
| 停止、启动 | `sudo bash install.sh stop`、`sudo bash install.sh start` | `.\install.cmd stop`、`.\install.cmd start` |
| 更新 | `sudo bash install.sh update` | `.\install.cmd update` |
| 使用当前安装包代码和随附核心 | `sudo bash install.sh update --offline` | `.\install.cmd update -Offline` |
| 卸载 | `sudo bash install.sh uninstall` | `.\install.cmd uninstall` |

- 已安装的相同设备再次安装不会替换身份。更新时先停新项目服务并备份旧程序和数据，候选启动失败时尝试恢复，再按策略尝试随附包。若恢复本身失败，程序会停止并给出备份路径。跨版本迁移后的数据库不能保证由旧程序直接读取。升级前另做完整备份。
- 把示例中的 `office-pc` 替换为实际完整标识。先执行 `sudo etctl withdraw office-pc` 撤销业务访问。设备在线同步后，再执行 `sudo etctl revoke office-pc` 吊销管理凭据。离线缓存可能延迟撤权。丢失或失陷设备还应在业务服务器单独禁用访问。
- 管理凭据有效期 365 天，剩余 60 天开始自动换发。续期只切换管理实例。超过有效期、设备证书到期或设备丢失时需要重新核准并签发，不要分发旧文件。测试版设备与网页证书有效期三年，证书续签仍需另行安排。
- 卸载需输入 `DELETE`，只注销新项目服务，Linux 同时清理专用 nftables 表，保留 `backups` 内的含密钥备份。服务器也会把校验匹配的通用成员包移入此次备份。与站点记录不匹配的文件留在原处，并提示人工核对。请妥善保管或按组织要求销毁。
- 本轮已经验证隔离环境中的服务进程、配置签发和双网互访。真实云安全组、systemd 开机启动、Windows SCM/Wintun、浏览器证书导入和异地 NAT 尚需现场确认。全程保留旧网和独立登录云服务器的途径。
