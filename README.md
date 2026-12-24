# MWOB · 跨设备键鼠共享

用一套键鼠操作多台 Windows 电脑，在屏幕边缘切换设备、共享文本，或在对方确认后传输文件。两端能互访时直接连接。跨网时可自建 Linux 中继。每台电脑仍使用自己的显示器。

[双机配置](docs/GUIDE.md) · [构建与测试](docs/DEVELOPMENT.md) · [中继部署](docs/RELAY.md) · [集群配置](docs/CLUSTER.md) · [性能报告](docs/benchmark/README.md)

## 快速开始

在两台 Windows x64 电脑上运行 `mwob.exe`。从源码构建需要 Go 1.24 或更新版本。在项目根目录打开 PowerShell 运行以下命令。

```powershell
cd native
go build -trimpath -ldflags="-H=windowsgui -s -w" -o mwob.exe ./cmd/client
.\mwob.exe
```

| 设置 | 电脑 A | 电脑 B |
|---|---|---|
| 本机名称 | `desk-a` | `desk-b` |
| 地址 | `:45870` | `192.168.1.20:45870`，替换成 A 的实际地址 |
| 双机密钥 | 点击「生成密钥」 | 通过私密渠道取得并输入同一密钥 |
| 中继房间码 | 留空 | 留空 |

先启动 A，再启动 B。连接后点击「控制对端」，按 **Esc** 或 **Ctrl+Alt+F12** 收回。只与可信设备配对，避免把 Windows 监听端口暴露到公网。

- **自动穿屏**　启动前勾选「边缘穿屏」，按实际摆放选择相邻方向。
- **复制文件**　在资源管理器选中文件按 **Ctrl+C**，点击「发送剪贴板文件」。接收端确认并完成校验后，按 **Ctrl+V** 粘贴。断网后可以[重发续传](docs/GUIDE.md#在两台电脑间复制文件)。

## 系统架构

[![MWOB 直连、单节点中继与集群架构](docs/architecture.png)](docs/architecture.svg)

| 入口 | 职责 |
|---|---|
| [relay](relay/) | C++17 中继、epoll 工作线程、双向背压、半关闭、Protobuf RPC |
| [gateway.cpp](relay/gateway.cpp) · [registry.hpp](relay/registry.hpp) | 可选 Asio 网关、Redis 房间路由和租约 |
| [events.cpp](relay/events.cpp) | 可选 Kafka 异步会话统计 |
| [client](native/cmd/client/) · [desk](native/desk/) | Windows 控制窗口、桌面坐标与多设备切换 |
| [transfer](native/transfer/) | 文件清单、接收确认、分块与断点校验 |
| [link](native/link/) | 握手、双向帧、发现和中继接入 |
| [bench](native/cmd/bench/) · [status](native/cmd/status/) · [stats](native/cmd/stats/) | 本地压测、房间状态、会话统计 |

了解 [键鼠事件如何在两端传递](docs/PRINCIPLES.md) 和 [配对及文件传输协议](docs/PROTOCOL.md)。在 Linux 或 WSL 准备好[依赖](docs/DEVELOPMENT.md)后，运行 `make all` 构建，`make test` 验证基础功能，`make cluster-test` 验证集群。详见[测试清单](docs/TESTING.md)。

## 性能边界

WSL 单中继回环测试建立了 **10 万条 TCP 连接**。在三轮测试中，500 个房间活跃时 P99 为 10～35 ms，全部 5 万个房间活跃时 P99 为 802～983 ms。测试未覆盖公网或真实桌面操作。[查看负载设置、各轮数据及 1 GiB 文件传输测试](docs/benchmark/README.md)。
