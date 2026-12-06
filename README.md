# 业务监控台

业务监控台是一个开源的 Windows 桌面监控应用。悬浮窗显示状态，大屏集中查看网站、服务器和自有应用的指标、趋势、异常和采集诊断。首次打开即可离线体验，准备好自己的监控目标后再启用真实采集。

[下载 Windows x64 安装包](https://github.com/ohyes-wang/business-monitor/releases/latest) · [中文功能手册](docs/功能手册.md) · [版本记录](CHANGELOG.md)

## 安装

支持 Windows 10/11 x64。缺少 WebView2 时，安装器会尝试联网下载组件。`v0.1.3` 的 Windows 安装包未签名。

1. 打开[最新版发布页](https://github.com/ohyes-wang/business-monitor/releases/latest)。在 **Assets** 下载文件名以 `_x64-setup.exe` 结尾的安装包和同页的 `SHA256SUMS.txt`。
2. 在下载目录打开 PowerShell，运行下方命令。安装其他版本时换成实际下载的文件名。核对输出的哈希与清单对应行一致，再运行安装包。
3. 从桌面或开始菜单打开「业务监控台」，按 **Ctrl+Alt+M** 打开大屏。

```powershell
Get-FileHash -LiteralPath '.\business-monitor_0.1.3_x64-setup.exe' -Algorithm SHA256
```

## 快速开始

- **先体验演示。** 大屏预置网站、SSH 和 HTTP 资源采集、自定义监控及经营数据。打开卡片详情可看 24 小时演示趋势。在「演示数据 · 网站」中点「模拟故障」和「切为正常」，再到「监控工具 → 异常中心」查看事件。
- **监控自己的网站。** 打开「插件管理 → 监控实例 → 添加监控实例」，选择「网站监控」。填写名称、实例 ID 和网站 URL，勾选「启用采集」，保存后点「重启并应用」。实例卡片会显示状态码和耗时。
- **按需扩展。** 服务器可通过 SSH 或 HTTP 轻探针采集。经营与价格页面带有演示数据，真实数据需接入自己的接口或插件。「监控工具」提供经营日报、价格总览和异常中心。

## 文档与反馈

- [中文功能手册](docs/功能手册.md) · [隐私与数据](docs/隐私与数据.md) · [开发、构建与插件](docs/开发指南.md)
- [版本记录](CHANGELOG.md) · [提交功能问题](https://github.com/ohyes-wang/business-monitor/issues/new/choose) · [报告安全问题](SECURITY.md)
- 项目采用 [MIT 许可证](LICENSE)。随包组件的声明见 [第三方许可证](THIRD_PARTY_LICENSES.txt)。
