# Windows 原生单网兼容入口

管理员和普通成员解压后直接双击 `install.cmd`，默认安装 EasyTier Control 双网客户端。仅需独立单网服务或单独安装官方工具时，显式使用下面的 `official` 模式。它不会自动加入本项目的管理网络。

```powershell
.\install.cmd official -Help
.\install.cmd official -Version stable -InstallDir "D:\EasyTier" -Check
.\install.cmd official -Version v2.7.2 -Offline
.\install.cmd official -ConfigType File -Config "D:\net\work.toml" -ServiceName WorkNet
.\install.cmd official -C Remote -Server tcp://server:22020/user -N HomeNet
.\install.cmd official -C CLI -N TestNet -Check --ipv4 10.9.0.2 --network-name lab
.\install.cmd official -U -N WorkNet
.\install.cmd official -X -N WorkNet
```

- `-Help/-H/-?` 显示帮助。只有 `official` 时显示帮助。未指定服务操作时，使用 `-Version latest|stable|vX.Y.Z` 或 `-InstallDir` 可将原生程序安装到新目录。默认注册系统 PATH，自定义目录只加入当前用户 PATH，默认目录为 `%ProgramFiles%\EasyTier`。请勿选择他人可写的目录。
- `-ConfigType/-C` 指定 File、Remote 或 CLI，`-ServiceName/-N` 默认 EasyTierService。File 会将本地 TOML 复制到受保护的独立服务目录，后续仅使用该副本，Remote 可传配置服务器地址或用户名。省略这两个模式的配置值时交互输入。CLI 模式先写安装器选项，随后以 `--` 分隔或直接给出首个原生长选项。CLI 不接受直接的本地配置、状态和日志目录参数，请使用 File。不要在 CLI 中写入口令，系统服务命令行可能对其他用户可见。
- `-Update/-U` 和 `-Uninstall/-X` 只处理本入口创建的指定服务。服务文件位于 `%ProgramFiles%\EasyTierStandalone\<服务名>`。卸载保留程序和配置，不接管同名服务，不增设全局计划任务。安装前请选择不与双网服务冲突的地址、网卡、监听端口和 RPC 端口。
- `-UseProxy/-UP` 的默认 HTTP 代理为 `http://127.0.0.1:7890`，可用 `-Proxy/-P URL` 指定。`-UseGitHubProxy/-UGHP` 的默认下载镜像为 `https://ghfast.top/`，可用 `-GitHubProxy/-GHP URL` 指定。两种代理方式互斥。镜像只代理发布包，版本元数据和预期 SHA-256 从 GitHub 获取。latest 和 stable 与上游一样均查询 GitHub 的最新稳定版。所选版本必须是带可验证 SHA-256 的 Windows x64 稳定版且不低于项目基线 v2.7.2。
- `-Check` 只验证选项、目录格式和本地基线，不请求网络、不安装、不接管服务。`-Offline` 仅使用随附的已校验版本。`-NoPause` 禁用完成时的等待。

## 参考版本

独立服务设为开机启动，恢复策略仅作用于该服务，失败时分别等待 5 秒和 30 秒再重启。不会修改其他 EasyTier 服务或系统级计划任务。

本目录为项目自行实现的兼容入口。接口依据 [EasyTier v2.7.2 服务安装脚本](https://github.com/EasyTier/EasyTier/blob/2d5d1c9ee8538dbed4e3111f4f19e73a279a7d3c/script/install.cmd) 和 [官方程序安装脚本](https://github.com/EasyTier/EasyTier/blob/2d5d1c9ee8538dbed4e3111f4f19e73a279a7d3c/script/install.ps1)。上游程序、许可证及 SHA-256 见 [离线基线](../README.md)。
