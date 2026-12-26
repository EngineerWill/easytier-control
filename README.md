# EasyTier 双网控制台验证

独立的本地验证项目，目标版本为 EasyTier v2.7.2。正式安装脚本、现有组网服务及云服务器都不在本次改动范围内。

## 已确定的管理策略

| 项目 | 决策 |
|---|---|
| 首批设备 | Windows 电脑和 Linux 服务器 |
| 管理网 | 常驻。开机接入，失联重试。设备各自使用独立凭据 |
| 控制台 | 仅允许管理网内指定的多台管理员设备访问，网页和原始 API 不对公网开放 |
| 业务网准入 | 登记不自动授权。管理员逐台核对并批准 |
| 业务网地址 | 中台自动分配并保留，允许手动指定 |
| 业务流量 | 已批准设备互访，优先 P2P |
| 控制中台中断 | 优先保持已批准设备的业务可用，恢复后同步。必须验证缓存和撤权时效 |

## 版本管理

只提交测试程序、使用说明和脱敏报告。禁止放入真实配置、设备凭据、私钥、数据库、日志和二进制发行包。测试凭据仅在隔离环境内临时生成。

## 如何复测

[查看隔离验收报告](docs/verification.md) · [查看接入与权限设计](docs/design.md)

两个测试都直接读取官方原始 ZIP，先校验内置的 SHA-256，再临时解压所需程序。请从 [EasyTier v2.7.2 官方发布资产](https://github.com/EasyTier/EasyTier/releases/expanded_assets/v2.7.2) 下载对应文件，不需要安装 EasyTier。不要把生产配置放到此仓库。

要在 Windows 电脑上复测两部分，可以从仓库根目录运行以下命令，下载到 Git 已忽略的 `cache` 目录。已有官方 ZIP 时可直接使用自己的文件路径。

```powershell
New-Item -ItemType Directory -Path .\cache -Force | Out-Null
foreach ($platform in 'linux', 'windows') {
    $file = "easytier-$platform-x86_64-v2.7.2.zip"
    $path = Join-Path .\cache $file
    if (!(Test-Path -LiteralPath $path)) {
        Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/$file" -OutFile $path
    }
}
```

### Linux 全流程

使用 Ubuntu 24.04 x86_64 或具备相应内核功能的 WSL2。需普通用户可创建用户、PID 和网络命名空间，并具备 `/dev/net/tun`、`/dev/shm`、Python 3.12+、iproute2、util-linux、nftables、iputils-ping、OpenSSL 及 GNU coreutils。在仓库根目录运行脚本，将参数换成 Linux ZIP 的实际路径。

```bash
bash lab/run-linux.sh /path/to/easytier-linux-x86_64-v2.7.2.zip
```

从 Windows PowerShell 调用已安装的 Ubuntu 24.04 时，以下命令会读取仓库 `cache` 目录中的 Linux ZIP。

```powershell
wsl.exe -d Ubuntu-24.04 --exec bash lab/run-linux.sh cache/easytier-linux-x86_64-v2.7.2.zip
```

运行器进入新的网络、用户和 PID 命名空间，检查隔离条件，再建模拟云端和三台设备。若系统拒绝 `unshare`，请在支持此功能的隔离 Linux 测试环境中运行，不要去掉隔离参数。测试需要几分钟，最长运行时间设为 12 分钟。看到最终 `OK` 且退出码为 0 才表示整轮完成。

### Windows 本机兼容性

在 Windows x64 的普通 PowerShell 窗口运行，需有 Python 3.10+ 和 Python Launcher。以下命令读取 `cache` 中的 Windows ZIP。

```powershell
py -3 -I -B .\lab\wincheck.py .\cache\easytier-windows-x86_64-v2.7.2.zip
```

只启动监听 `127.0.0.1` 的临时进程，明确禁用 TUN、外部发现和端口映射。该测试覆盖凭据接入和实例独立运行。Windows 服务、Wintun 网卡、真实开机恢复及异地穿透仍需在单独授权的设备上验证。

### 边界

- 测试运行器不会调用原目录的安装脚本，不会注册系统服务，也不会连接现有云服务器。
- `lab/gate.py` 是测试专用的双向 TLS 转发器。测试使用官方空白数据库的预置账号，证书、凭据、节点密钥和 SQLite 数据库均临时生成。请勿将测试代理、测试登录方式或防火墙片段用于生产。
- Linux 测试只在新建的隔离空间里使用虚拟网卡和防火墙。Windows 测试和 Linux 测试相互独立。
