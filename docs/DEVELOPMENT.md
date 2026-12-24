# MWOB 源码导读、构建和验证

[项目首页](../README.md) · [使用与部署](GUIDE.md)

## 架构和运行边界

```text
Windows A                                         Windows B
R4 自动穿屏 或 R7 手动控制  ←── 直连 TCP ──→  同款客户端
         │                                           │
         └─ 出站 TLS ─→ TCP TLS 代理 ←─ 出站 TLS ────┘
                             │
                   单节点直接接入中继
                   多节点先经过 gateway ── Redis
                             │              │
                      C++17 relay ───── 节点注册
                             └─ 可选 Kafka 统计
```

直连和中继是互斥的配置。直连时两个客户端自行握手并收发输入事件。中继模式先配对双端连接，随后两台电脑使用双机密钥建立应用会话。控制权、屏幕坐标和输入注入都在客户端处理。TLS 在代理终止，中继不需要双机密钥。

## 从一次鼠标移动读代码

1. [launcher.py](../launcher.py) 启动 [R4 GUI](../mwob/gui.py)，负责配置、后台线程和停止逻辑。[agent.py](../mwob/agent.py) 组织监听、拨号、发现、对端和延迟测量。
2. [平台层](../mwob/platform/) 对接 Windows 输入。[controller.py](../mwob/controller.py) 判断本地与远程控制状态，[layout.py](../mwob/layout.py) 处理屏幕相邻关系和坐标换算。排查越界和速度时先读这一层。
3. [outbox.py](../mwob/outbox.py) 在钩子线程和 asyncio 之间交接消息。相邻移动可合并，控制消息优先于剪贴板，队列有上限。网络阻塞时减少过期位置积压，同时需关注过载时的事件丢弃。
4. [net.py](../mwob/net.py) 管理网络连接，[protocol.py](../mwob/protocol.py) 定义应用帧。对端 [executor.py](../mwob/executor.py) 执行输入，[clipboard.py](../mwob/clipboard.py) 处理剪贴板。排查掉线先按时间对齐两端日志。
5. Go 版走独立路径。[窗口](../native/cmd/client/main_windows.go) → [输入处理](../native/cmd/client/input_windows.go) → [连接管理](../native/cmd/client/transport.go) → [链路库](../native/link/link.go)。它不会调用 Python 的自动穿屏逻辑。

## C++17 服务端阅读顺序

| 问题 | 文件和职责 |
|---|---|
| 怎么接收连接 | [main.cpp](../relay/main.cpp) 管理启动和监听，[rooms.hpp](../relay/rooms.hpp) 加载房间配置 |
| 怎么识别连接 | [registrar.hpp](../relay/registrar.hpp)、[rpc.hpp](../relay/rpc.hpp)、[mwob_rpc.proto](../relay/mwob_rpc.proto) 处理接入、基础配对及可选 RPC。MW01 为基础入口，MR04 支持 Status、Ping、Join，配对成功后转入字节转发 |
| 慢接收方如何影响内存 | [worker.hpp](../relay/worker.hpp)、[session.hpp](../relay/session.hpp) 实现 epoll 工作循环和双向转发。R8 每线程复用 16 KiB 暂存区，先尝试直写，部分写入时只保留剩余字节。每方向预留 64 字节，较大积压按需分配，排空释放 |
| 两端怎么落到同一节点 | [gateway.cpp](../relay/gateway.cpp) 使用 Asio 接收首帧并转发连接，[registry.hpp](../relay/registry.hpp) 管理 Redis 房间归属、心跳和租约。网络分区期间无法保证全局排他，恢复后检测冲突并收敛 |
| 统计在哪里 | [events.cpp](../relay/events.cpp) 通过 librdkafka 异步发送会话统计到 `mwob.session.v1`。Kafka 不负责传递键鼠事件 |

## 从源码启动或构建

以下各段从项目根目录分别执行。使用发行包无需这些步骤。构建示例输出到 `build/`，便于与已发布的 `dist/` 对照。

### Windows 自动穿屏版

需要带 Tk 的 Python 3.11 或更新版本。推荐在独立虚拟环境安装 RPC 依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-rpc.txt
.\.venv\Scripts\python.exe launcher.py
```

### Go 客户端和压测器

使用 Go 1.24 或更新版本，以下在 Linux 或 WSL 的 Bash 中执行。Windows 客户端需复制回 Windows 运行。

```bash
mkdir -p build/native
cd native
go test ./...
GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -ldflags="-H=windowsgui -s -w" -o ../build/native/mwob-native.exe ./cmd/client
go build -trimpath -o ../build/native/mwob-bench ./cmd/bench
```

### Linux 中继与网关

基础构建需要 CMake、g++、protobuf-compiler 和 libprotobuf-dev。完整构建另需 libasio-dev、libssl-dev、libhiredis-dev、librdkafka-dev。两个扩展开关默认关闭。以下在 Ubuntu 24.04 下使用两个独立构建目录。

```bash
cmake -S relay -B build/standalone -DCMAKE_BUILD_TYPE=Release
cmake --build build/standalone -j2

cmake -S relay -B build/r8 -DCMAKE_BUILD_TYPE=Release -DMWOB_CLUSTER=ON -DMWOB_KAFKA=ON
cmake --build build/r8 -j2
cmake --build build/r8 --target mwob-kafka-test
```

### 回归与性能

在 Linux 完整构建后，准备 Python Protobuf、redis-server、redis-tools。下列环境变量让集成测试找到 Linux 可执行文件。检查输出中跳过的用例，Windows 专属行为需另测。

```bash
export MWOB_CLUSTER_BIN="$PWD/build/r8"
export MWOB_RELAY_BIN="$MWOB_CLUSTER_BIN/mwob-relay"
python3 -B -m unittest discover -s tests -t .
./build/r8/mwob-kafka-test
```

Kafka 测试使用模拟环境。真实部署还应核对主题、消费结果和断连恢复。单中继性能测试使用发行包里的 Go 工具 [bench](../native/cmd/bench/main.go)，它会启动临时中继。先进入 Linux 包解压后的 `mwob-r8/`，检查文件描述符上限，再小规模试跑。

```bash
ulimit -Sn
GOMAXPROCS=4 ./mwob-bench -rooms 128 -rounds 64
```

[R8 压测报告](perf-r8/README.md) 记录了 WSL 本机回环测试。5 万个房间对应 10 万条 TCP 连接。500 个活跃房间时 P99 为 8.713 ms，全部活跃时约 89,255 次往返/秒，P99 为 775.877 ms。每次往返为 32 字节请求和 32 字节响应。这组数据不含 TLS、网关、Redis、Kafka 和桌面输入，不能推算真实双机操作延迟。集群场景另见 [R6 审查和实测](review-r6/README.md)。

**发布前双机验收**　分别验证 R4 穿屏、R7 手动控制、双向收回、按键释放、断网重连、停止后重新绑定和中继证书校验。记录版本、网络、分辨率、端口及两端日志时间。单机单元测试无法覆盖这些行为。
