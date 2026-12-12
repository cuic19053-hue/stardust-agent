Stardust Agent 桌面工作台支持自动更新。v2.2.0 用户请下载对应平台的安装包并覆盖安装。之后客户端会验证发行证明、后台下载新版，并在退出时安装。也可从「帮助」选择「重启并安装更新」。

安装包自带 Python 和 OCR 模型，直接打开可创建本机项目、上传并识别图片、编辑草稿和导出 Word。项目与原始材料保存在电脑上。

| 电脑 | 下载 |
| --- | --- |
| macOS 14 或更新版本，Apple Silicon | `mac-arm64.dmg` |
| macOS 14 或更新版本，Intel | `mac-x64.dmg` |
| Windows，Intel / AMD | `win-x64.exe` |
| Windows on ARM | `win-arm64.exe` |
| Linux，Intel / AMD | `linux-x64.deb` 或 `linux-x64.tar.gz` |
| Linux，ARM64 | `linux-arm64.deb` 或 `linux-arm64.tar.gz` |

macOS 打开 DMG 后将应用拖入「应用程序」。Windows 运行 EXE。Debian 或 Ubuntu 可安装 DEB，更新 DEB 时系统会请求管理员授权。其他兼容的 Linux 桌面可解压 TAR.GZ，在保留原解压目录名称的情况下运行 `stardust-agent`。

macOS 应用采用临时签名，尚未通过 Apple 公证。Windows 安装包尚未做发布者签名。下载文件可用 `SHA256SUMS.txt` 核对。需要本机 AI 对话时，可按说明安装 Ollama 并下载模型。

[桌面版使用说明](https://github.com/cuic19053-hue/stardust-agent/blob/main/desktop/README.md) · [在线工作台](https://agent.stardust.website)
