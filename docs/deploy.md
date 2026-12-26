# EasyTier Control 并行试部署

目标为 Ubuntu 22.04 / 24.04 x86_64 云服务器，以及 Windows 10/11 x64 或 Ubuntu x86_64 客户端。首次试部署保留原网络、原服务和原端口。所有命令在新包解压后的 `easytier-control` 目录执行。**请勿在上级旧项目目录执行。**

## 1　准备两份预填文件

| 文件 | 谁填写 | 要填写的内容 |
|---|---|---|
| `server.conf` | 服务器管理员 | 公网 IPv4 或域名、管理员和普通设备名、两个互不重叠的网段、端口 |
| `client.conf` | 服务器签发 | 每台设备一份，包含服务器地址、设备名称、独立凭据和证书。收到原件后无需输入密钥 |

服务器包中如果已有预填的 `server.conf`，请先核对 `PUBLIC_HOST` 和设备列表。没有此文件时，复制 `server.conf.example` 并填写。设备名只使用小写英文开头的字母、数字和短横线，多个用英文逗号分隔。管理员和普通设备不能重名。首次试用建议一台管理员电脑 `admin-pc` 和一台普通电脑 `office-pc`。

`client.conf.example` 只说明预填格式，不能直接入网。服务器会自动填好 `ENROLLMENT_B64`，内容相当于明文私钥。只通过可信渠道向对应设备发送，不上传 Git、不发到聊天群、不重复复制到其他机器。管理员文件还有浏览器证书及其导入密码，须单独保管。

## 2　开通新网的公网入口

| 位置 | 默认端口 | 处理 |
|---|---|---|
| 云安全组及主机防火墙 | TCP 12120 | 新管理网接入，允许客户端访问 |
| 云安全组及主机防火墙 | TCP 12110 和 UDP 12110 | 业务网接入和中继，允许客户端访问 |
| 旧 EasyTier | 11010 | 不关闭、不占用 |
| 管理网接口 `etctl0` | TCP 12443、22120、19443 | 分别为管理员 HTTPS、受保护的配置下发、续期。禁止公网放行 |
| 云主机内部 | TCP 12111、22121 | 内部 Web API 和原始配置服务。禁止公网放行 |
| 每台主机本地 | TCP 16788、16789、16790 | 独立 RPC 和客户端内部连接，禁止公网放行 |
| 业务客户端 | TCP/UDP 12151 | 业务监听。无须统一把客户端公网端口映射到此端口，直连受 NAT 和防火墙影响 |

检查 IPv4 和 IPv6 规则。云安全组只为本项目增加前两行，保留现有 SSH、旧网和其他业务规则。请保留可独立使用的云厂商控制台，以备排查。

Linux 服务只管理专用 nftables 表 `inet et_control_v1`。原始配置服务可能监听所有地址，系统服务会在启动核心前安装主机侧访问限制。现有 UFW 等更严格的规则也可能阻止连接。若 Ubuntu 已开启 UFW，检查 `sudo ufw status verbose`，按需仅添加以下规则，不要关闭现有防火墙。

```bash
sudo ufw allow 12120/tcp
sudo ufw allow 12110/tcp
sudo ufw allow 12110/udp
sudo ufw allow in on etctl0 from 10.240.61.0/24 to 10.240.61.1 port 12443,22120,19443 proto tcp
```

修改过网段或端口时，同步修改安全组和 UFW 参数。以上 UFW 规则需要自行管理，卸载程序不会改动原 UFW 规则。若其他防火墙工具重置了 nftables，重新启动本项目服务并检查规则。

## 3　安装云服务器

将 Ubuntu 压缩包上传到服务器，在新的空目录中解压，再进行预检和安装。

```bash
tar -xzf EasyTier-Control-Ubuntu-x64.tar.gz
cd easytier-control
bash install.sh server --check
sudo bash install.sh server
sudo bash install.sh status
```

`--check` 只检查文件、路由与本机端口。实际安装要求 systemd、TUN、Python 3.10+、iproute2、nftables、OpenSSL 和 CA 证书。非离线模式下如缺少依赖会调用 apt。默认先查询最新稳定版。首次对照验收如需固定已测试版本，可用 `sudo bash install.sh server --offline`，系统依赖需已安装。

安装完成后应看到 `easytier-control.service` 和“最近管理检查 正常”。数据保存在 `/opt/easytier-control/data`，和原来的 `/opt/easytier-node` 分开。安装过程会随机生成网络密钥，修改内置账号密码，禁用公开注册，创建业务网络和两个独立证书用途。不要将整个数据目录分发给客户端。

## 4　领取每台设备的文件

先用以下命令核对文件位置和 CA 文件的 SHA-256。在私密终端查看管理登录信息，文件三行依次是管理地址、账号、随机密码。

```bash
sudo ls /opt/easytier-control/data/exports
sudo sha256sum /opt/easytier-control/data/pki/ca.crt
sudo cat /opt/easytier-control/data/admin-login.txt
```

- 管理员电脑只领取 `/opt/easytier-control/data/exports/admin-pc/client.conf`。
- 普通电脑只领取 `/opt/easytier-control/data/exports/office-pc/client.conf`。
- 后续增加 Linux 设备可运行 `sudo bash install.sh issue linux-01`。增加管理员设备可运行 `sudo bash install.sh issue admin-backup --admin`。

如使用普通 SSH 用户和 SFTP，可先在该用户自己的安全目录创建受限副本，再通过 SFTP 下载。以下只复制一台设备的文件。下载后妥善清理该临时副本，不要将服务器目录改为全员可读。

```bash
mkdir -m 700 "$HOME/et-admin-pc"
sudo install -m 600 -o "$(id -un)" /opt/easytier-control/data/exports/admin-pc/client.conf "$HOME/et-admin-pc/client.conf"
```

## 5　安装客户端

### Windows

完整解压 Windows ZIP，把本机专属的 `client.conf` 放在 `install.cmd` 旁。双击 `install.cmd`，同意管理员权限请求。已内置独立 Python 运行时，无须安装系统 Python。服务名为 `EasyTierControl`，目录为 `%ProgramFiles%\EasyTierControl`。

也可以先在普通 PowerShell 预检，再用管理员 PowerShell 运行安装。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 client -Check
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 client
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 status
```

**仅管理员设备首次使用网页时**，使用登录浏览器的同一 Windows 账号打开管理员 PowerShell，执行下列命令。通过独立可信渠道核对显示的 CA 文件 SHA-256 与服务器输出，完全一致才输入 `TRUST`。此操作将管理员证书与项目私有 CA 导入当前用户的证书库。若不信任服务器，请勿导入。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 certificate
```

重开浏览器，默认访问 [管理网页](https://10.240.61.1:12443)，选择本机的管理员证书并登录。普通设备不要运行证书导入命令。卸载服务不会删除用户已导入的证书，设备退役时须在 Windows 当前用户证书库单独移除对应的管理员证书和 CA。

### Ubuntu

使用同一 Ubuntu 包，放入本机专属的 `client.conf`，明确选择客户端角色。即使目录里存在 `server.conf`，客户端操作也只读取客户端文件。

```bash
chmod 600 client.conf
bash install.sh client --check
sudo bash install.sh client
sudo bash install.sh status
```

如果这台 Linux 机器也负责网页管理，请将 `/opt/easytier-control/data/admin/` 中的 `management.p12` 和 `ca.crt` 安全地导入该设备浏览器，导入密码见同目录 `password.txt`。仅在核对服务器 CA 摘要后信任。

## 6　管理员批准业务网接入

第一次安装成功只说明管理连接通过检查。**新设备未经批准不会自动获得业务 IP。** 在云服务器新项目目录执行以下命令进行首轮验收，逐台批准。

```bash
sudo bash install.sh approve admin-pc
sudo bash install.sh approve office-pc
```

这两个命令通过本机 Web API 核对已签发的设备 ID，在业务网添加成员，并为没有设置监听的设备填入业务端口。需要手动指定地址时可用 `sudo bash install.sh approve office-pc --ip 10.240.62.40`，先确认地址未被使用。也可在 Web 的网络成员管理中手动添加已登记设备；仅在网页批准时请同时检查节点的监听列表。不要再手工创建第二份同名业务网络。

等待约一分钟并分别运行状态检查。预期管理地址在 `10.240.61.0/24`，业务地址在 `10.240.62.0/24`。用另一台设备的实际业务地址验证互访。CLI 显示 `p2p` 时为直连，`relay` 时为中继。公网 NAT 条件会影响打洞结果。

```powershell
& "$env:ProgramFiles\EasyTierControl\bin\easytier-cli.exe" -p 127.0.0.1:16789 peer
```

```bash
sudo /opt/easytier-control/bin/easytier-cli -p 127.0.0.1:16789 peer
```

## 7　维护与退出测试

| 操作 | Ubuntu | Windows 管理员 PowerShell |
|---|---|---|
| 状态 | `sudo bash install.sh status` | `.\install.ps1 status` |
| 停止、启动 | `sudo bash install.sh stop`、`sudo bash install.sh start` | `.\install.ps1 stop`、`.\install.ps1 start` |
| 更新 | `sudo bash install.sh update` | `.\install.ps1 update` |
| 原包回退 | `sudo bash install.sh update --offline` | `.\install.ps1 update -Offline` |
| 卸载 | `sudo bash install.sh uninstall` | `.\install.ps1 uninstall` |

- 已安装的相同设备再次安装不会替换身份。更新时先停新项目服务并备份旧程序和数据，候选启动失败时尝试恢复，再按策略尝试随附包。若恢复本身失败，程序会停止并给出备份路径。跨版本迁移后的数据库不能保证由旧程序直接读取。升级前另做完整备份。
- 先执行 `sudo bash install.sh withdraw office-pc` 撤销业务访问。设备在线同步后，再执行 `sudo bash install.sh revoke office-pc` 吊销管理凭据。离线缓存可能延迟撤权。丢失或失陷设备还应在业务服务器单独禁用访问。
- 管理凭据有效期 365 天，剩余 60 天开始自动换发。续期只切换管理实例。超过有效期、设备证书到期或设备丢失时需要重新核准并签发，不要分发旧文件。测试版设备与网页证书有效期三年，证书续签仍需另行安排。
- 卸载需输入 `DELETE`，只注销新项目服务，Linux 同时清理专用 nftables 表，保留 `backups` 内的含密钥备份。请妥善保管或按组织要求销毁。
- 本轮已经验证隔离环境中的服务进程、配置签发和双网互访。真实云安全组、systemd 开机启动、Windows SCM/Wintun、浏览器证书导入和异地 NAT 尚需现场确认。全程保留旧网和独立登录云服务器的途径。
