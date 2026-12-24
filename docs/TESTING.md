# 测试与双机验收

[开发环境](DEVELOPMENT.md) · [性能数据与复现](benchmark/README.md) · [双机配置](GUIDE.md)

## 自动化回归

在 Linux 或 WSL 的项目根目录运行。长测会等待 30 秒验证空闲连接回收。集群测试会自行启动临时 Redis 和 librdkafka 模拟代理。

```sh
make all
make test
MWOB_LONG_TESTS=1 make cluster-test
export MWOB_CLUSTER_BIN="$PWD/build/cluster-release"
export MWOB_RELAY_BIN="$PWD/build/release/mwob-relay"
(cd native && go vet ./... && go test -race -count=3 ./...)
```

未设置对应的可执行文件路径时，Go 会跳过相关的集成测试。检查输出中的 `SKIP`，确认覆盖了需要验证的场景。

| 测试入口 | 检查内容 |
|---|---|
| [C++ 单元测试](../relay/unit.cpp) | 分段解码、RPC 回复、缓冲区边界、会话资源释放 |
| [客户端](../native/cmd/client/reliability_test.go) · [连接生命周期](../native/cmd/client/transport_test.go) | 重复地址、超大文本、握手中停止、重连与端口复用 |
| [发现](../native/link/discovery_test.go) · [链路](../native/link/link_test.go) | 首个信标丢失、握手失败、双向消息传输 |
| [中继与网关](../native/cmd/bench/stream_test.go) | 等待取消、房间复用、慢接收端、8 MiB 数据完整性、半关闭和反向传输 |
| [集群](../native/cmd/bench/lab_test.go) | 房间调度、租约、节点退出和 Redis 故障恢复 |
| [传输协议](../native/transfer/file_test.go) · [并发输入](../native/cmd/client/files_test.go) | 空文件、同名保护、拒绝、取消、断点恢复、哈希校验与文件传输期间的 Ping |

## Windows 双机验收

以下项目需要两个独立 Windows 桌面。请先在普通记事本中测试，避免使用含敏感内容的剪贴板。

| 场景 | 操作与期望 |
|---|---|
| 基本直连 | A 监听，B 拨号。确认界面显示在线名称，主动测量显示 40 次平均 RTT |
| 手动控制 | 在控制区内点击、输入、滚动。切换焦点后停止转发 |
| 边缘模式 | 内部向边缘移动，确认控制浮窗出现。反向移动返回，Esc 和全局热键分别验证 |
| 物理收回 | 在接收端移动实体鼠标，确认对端退出控制 |
| 多屏 | 扩展屏放在主屏左侧并设置不同分辨率，检查负坐标、显示空隙和倍率 |
| 剪贴板 | 两端显式启用，复制中文和多行文本，检查不会反复回传。禁用后重试 |
| 文件复制 | 在资源管理器选中文件并按 Ctrl+C，发送、确认接收，检查 Ctrl+V、多文件同名保护以及期间复制其他内容后剪贴板是否保留 |
| 文件断点 | 传输中断开网络，重连后重发相同文件，核对进度及两端 Get-FileHash 输出 |
| 断网 | 远程按下普通按键后断开网络，检查按键释放和重连。停止后立刻尝试同端口启动 |
| 多机 | 直连两台以上设备，核对各方向与 Ctrl+Alt+F1～F4。非当前对端断开不应影响当前操作 |
| 发现与中继 | 独立测试同网段组播、有效 TLS 中继和错误房间码 |

记录系统版本、两端分辨率、网络和连接方式。隐藏窗口自检、模拟会话及回环压测无法覆盖真实窗口焦点、系统热键冲突、物理输入和跨机网络条件。
