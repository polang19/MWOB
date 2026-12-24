# MWOB · 跨设备键鼠共享

用一套键鼠操作两台 Windows 电脑。两台电脑要能看见各自的屏幕，客户端不传输桌面画面。网络可达时直接连接；跨网且无法直连时可自建 Linux 中继。

**先看 [双机快速开始](dist/双机快速开始.txt) 或 [完整使用与部署指南](docs/GUIDE.md)**。开发和面试准备可直接看 [源码导读、构建与测试](docs/DEVELOPMENT.md)。

## 从哪个文件开始

| 用途 | 工作区内的文件 | 实现 |
|---|---|---|
| 鼠标移到边缘自动穿屏、共享剪贴板 | `dist/mwob-client-r4.exe` | Windows，Python 已打包 |
| 前台窗口手动控制对端 | `dist/r7/mwob-native.exe` | Windows x64，Go |
| 自建跨网中继或运行压测 | `dist/mwob-r8-linux-x86_64.tar.gz` | C++17 中继和网关，Go 压测器 |

各组件独立迭代。R8 是服务端版本，Windows 两端建议使用同一款客户端。`dist/mwob.exe` 和带 fixed、latency、repaired 等后缀的程序仅供历史对照。Git 仓库只包含源码和文档。表中的路径对应本地发行文件，源码运行和编译方法见 [开发指南](docs/DEVELOPMENT.md)。

## 第一次连接

两台电脑都打开 `mwob-client-r4.exe`。设置不同名称、同一安全密钥，端口均填 `45870`。关闭自动发现，清空中继地址和房间码，取消 R4 RPC。A 留空对端地址，先启动。B 填 A 的实际 IPv4 和端口，例如 `192.168.1.20:45870`，再启动。出现 `peer up` 后点「测延迟」，按 `topology` 指示的方向移出屏幕，按 **Ctrl+Alt+F12** 夺回。

## 目录与文档

- `mwob/`、`launcher.py` 是自动穿屏版。参阅 [工作原理](docs/PRINCIPLES.md) 和 [基础协议](docs/PROTOCOL.md)。
- `native/` 是 Go 客户端、连接库和压测器。参阅 [原生版说明](docs/NATIVE.md)。
- `relay/` 是 Linux 服务端。参阅 [中继协议和 TLS](docs/RELAY.md)、[Redis 调度和 Kafka 统计](docs/CLUSTER.md)。原文中 r4、r6 等目录对应当时构建，当前命令见新版指南。
- `tests/`、`scripts/`、`tools/` 包含回归测试、验证和辅助工具。`assets/` 存放图标。`build/` 是构建中间目录，`dist/` 是发行文件。
- [R8 单中继十万连接报告](docs/perf-r8/README.md) 与 [R6 集群测试](docs/review-r6/README.md) 的负载和链路不同。旧版长文见 [历史说明](README-legacy.md)。
