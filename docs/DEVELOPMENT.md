# 从源码构建与验证

[项目首页](../README.md) · [客户端](GUIDE.md) · [协议](PROTOCOL.md) · [输入与转发](PRINCIPLES.md)

## 工具链

- Windows 客户端只需 Go 1.24+，目标平台 Windows amd64。Go 工具没有第三方模块。
- Linux / WSL 基础服务端使用 CMake 3.16+、GNU Make、C++17、Protobuf 编译器和开发库。建议 Ubuntu 24.04。构建 Protobuf Lite 时需要静态库。
- 集群另需 Asio、OpenSSL、hiredis、librdkafka。集成测试需要 redis-server 和 redis-cli。

在 Ubuntu 上按需安装依赖，Go 需单独准备满足版本要求的工具链。

```sh
sudo apt install build-essential cmake protobuf-compiler libprotobuf-dev
sudo apt install libasio-dev libssl-dev libhiredis-dev librdkafka-dev redis-server redis-tools
go version
```

## Windows 单独构建

```powershell
cd native
go test ./...
go build -trimpath -ldflags="-H=windowsgui -s -w" -o mwob.exe ./cmd/client
$p = Start-Process .\mwob.exe -ArgumentList '--self-test' -Wait -PassThru -WindowStyle Hidden
$p.ExitCode
```

隐藏窗口自检成功退出码为 0。它创建窗口并检查控件，不建立远程会话。真实双机验证见 [验收清单](NATIVE.md)。

## Linux / WSL

在项目根目录执行。基础构建不需要 Redis 或 Kafka。

```sh
make all
make test
# 需要集群扩展时
make cluster-test
```

| 目标 | 产物与验证 |
|---|---|
| `make server` | 根目录 CMake 构建，安装单节点 `build/release/mwob-relay` |
| `make client` | 交叉编译 `build/release/mwob.exe` |
| `make tools` | 在 `build/release/` 生成 mwob-bench、mwob-status、mwob-stats |
| `make test` | CTest 解码、回复、小缓冲和会话测试，Go 桌面、传输、统计与单中继测试 |
| `make cluster` | 服务端扩展和模拟代理位于 `build/cluster-release/` |
| `make cluster-test` | 启用扩展并运行基础和集群验证 |

检查竞态可在 Linux 安装 C 编译器后运行以下命令。未提供服务端路径时，Go 会跳过相应的集成测试。

```sh
export MWOB_CLUSTER_BIN="$PWD/build/cluster-release"
export MWOB_RELAY_BIN="$PWD/build/release/mwob-relay"
(cd native && go test -race -count=1 ./...)
```

## 压测

```sh
build/release/mwob-bench -relay build/release/mwob-relay -rooms 512 -rounds 64
build/release/mwob-bench -cluster build/cluster-release -rooms 128 -rounds 32
```

单中继使用临时房间文件和独立回环进程。集群模式启动临时 Redis、两个中继、两个网关和模拟 Kafka 代理。保持短测，模拟代理运行约 45 秒。集群模式的单中继 RSS 字段为 -1。每个房间两条连接，测量 JSON 里的 `rtt_ms` 按 P50、P95、P99 排列。更多条件见 [压测报告](benchmark/README.md)。

## 修改协议

服务端以 [mwob_rpc.proto](../relay/mwob_rpc.proto) 为准，由 CMake 调用 protoc。Go 的 [RPC 编解码](../native/link/rpc.go) 只实现当前三种空请求和响应中的两个整数。更改字段、枚举或帧头时需同步维护，并运行混合协议集成测试。
