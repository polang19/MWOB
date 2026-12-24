# MWOB · 跨设备键鼠共享

一套键鼠控制多台 Windows 电脑。客户端用 Go 和 Win32 实现，Linux 中继与网关使用 C++17。直连时无需服务端。两端无法直接互访时，可部署带 TCP TLS 入口的中继。程序不传输屏幕画面。

[使用指南](docs/GUIDE.md) · [构建与测试](docs/DEVELOPMENT.md) · [中继](docs/RELAY.md) · [集群](docs/CLUSTER.md) · [压测报告](docs/benchmark/README.md) · [审查与回归](docs/REVIEW.md)

## 系统架构

[![MWOB 直连、单节点中继与集群架构](docs/architecture.png)](docs/architecture.svg)

绿色实线表示两端直接通信。跨网时沿蓝色实线，经 TLS 入口接入单节点中继，或由 Asio 网关把同一房间的两端转到同一节点。虚线表示 Redis 调度和可选的 Kafka 统计，键鼠数据只经过实线链路。

## Windows 快速开始

已有 `mwob.exe` 可以直接运行。源码用户安装 Go 1.24 或更新版本，在 Windows x64 项目根目录执行以下 PowerShell 命令。

```powershell
cd native
go build -trimpath -ldflags="-H=windowsgui -s -w" -o mwob.exe ./cmd/client
.\mwob.exe
```

1. 双方设置不同的本机名称。A 点「生成密钥」，通过私密渠道将同一串密钥交给 B。只连接可信设备。
2. A 地址填 `:45870`，B 填 A 的实际 IPv4 和端口，如 `192.168.1.20:45870`。房间码留空。先启动 A，再启动 B。
3. 连接后点「测延迟」或「控制对端」。需要自动穿屏时先停止，勾选「边缘穿屏」，A 选右、B 选左并重新启动。将鼠标从屏幕内部推向相邻边缘。
4. 按 **Esc** 或 **Ctrl+Alt+F12** 收回。控制窗口失去焦点也会释放控制。文本剪贴板和局域网发现默认关闭。

## 文件复制

两端更新客户端后，在发送端选中文件按 **Ctrl+C**，点击「发送剪贴板文件」，接收端点击「确认接收」。校验完成后按 **Ctrl+V** 粘贴，或打开「接收目录」。支持分块传输、同名保护及重发续传。详见 [双机使用指南](docs/GUIDE.md#在两台电脑间复制文件)。

## 项目结构

| 入口 | 职责 |
|---|---|
| [relay](relay/) | C++17 中继、epoll 工作线程、双向背压、半关闭、Protobuf RPC |
| [gateway.cpp](relay/gateway.cpp) · [registry.hpp](relay/registry.hpp) | 可选 Asio 网关、Redis 房间路由和租约 |
| [events.cpp](relay/events.cpp) | 可选 Kafka 异步会话统计 |
| [client](native/cmd/client/) · [desk](native/desk/) | Windows 控制窗口、桌面坐标与多设备切换 |
| [transfer](native/transfer/) | 文件清单、接收确认、分块与断点校验 |
| [link](native/link/) | 握手、双向帧、发现和中继接入 |
| [bench](native/cmd/bench/) · [status](native/cmd/status/) · [stats](native/cmd/stats/) | 本地压测、房间状态、会话统计 |

Linux 或 WSL 安装 [构建依赖](docs/DEVELOPMENT.md) 后，执行 `make all` 生成中继、客户端和命令行工具，`make test` 运行基础测试，`make cluster-test` 验证集群。所有 Go 模块只使用标准库。

## 性能数据

[本次单中继复测](docs/benchmark/README.md) 在 WSL 回环环境建立 5 万个房间，共 10 万条 TCP 连接。500 个房间活跃时 P99 为 10.098 ms。全部活跃时完成 100 万次往返，约 88,714 次往返/秒，P99 为 802.215 ms。两轮错误数均为零。测试未包含 TLS、网关、桌面输入或跨网时延。
