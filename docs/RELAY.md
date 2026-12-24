# MWOB 双机中继

两台 Windows 机器如果能互相建立 TCP 连接，建议先用直连。两个内网彼此不可达时，可用一台双方都能访问的 Linux 主机中继。中继增加一段网络路径，实际延迟取决于两端到服务器的路由。客户端不自动切换路径。

## 构建与启动

在 Linux 或 WSL 的项目根目录执行，使用 CMake、C++17 编译器、Linux 系统头文件和匹配的 Protobuf 编译器及开发库。Ubuntu 的构建依赖为 cmake、g++、protobuf-compiler、libprotobuf-dev。示例在 Ubuntu 24.04、GCC 13 上验证。

```sh
cmake -S relay -B build/r4 -DCMAKE_BUILD_TYPE=Release
cmake --build build/r4 -j2
export MWOB_ROOMS="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
# 仅在自己的终端查看，安全地交给两端，不要发到公开日志
printf '%s\n' "$MWOB_ROOMS"
build/r4/mwob-relay 45871 2
```

参数依次为回环端口和转发工作线程数（1 到 64）。多个房间码以英文逗号分隔，每个房间仅容纳两端。正式使用请把房间码保存在权限受限的服务环境配置中，重启时重新生成会导致旧客户端无法登录。

## R4 RPC

先升级服务端为 dist/mwob-relay-r4，再启动 Windows 客户端 dist/mwob-client-r4.exe。原有端口、房间码和双机安全密钥可沿用。中继地址和房间码填好后勾选 **R4 RPC**。未勾选时使用旧协议，便于连接旧服务端。新服务端允许同一房间一端使用旧协议，另一端使用 R4。连接旧服务端时需手动取消勾选，程序不会静默切换协议。直连模式不经过 RPC。

使用 Python 源码运行 R4 或测试时，先在自己的虚拟环境安装 `python -m pip install -r requirements-rpc.txt`。客户端生成代码已提交，修改 relay/mwob_rpc.proto 后用 `protoc -I relay --python_out=mwob relay/mwob_rpc.proto` 更新。CMake 构建时会生成 C++ 代码并静态链接 Protobuf Lite。此次构建使用 protoc 3.21.12。

命令行沿用 MWOB_ROOM 环境变量。以下命令应使用已部署的 TLS 地址，或本机测试地址 127.0.0.1:45871。

```sh
python -m mwob relay-status relay.example.org:45872 --rpc
python -m mwob run --config local.json --relay relay.example.org:45872 --rpc
```

配置文件提供本机标识和双机密钥，关闭 discover 并清空 peers。也可在配置文件中直接设置 `"relay": "relay.example.org:45872", "rpc": true`，此时执行 `python -m mwob run --config local.json`。

**两种延迟的含义不同。** relay-status --rpc 同时查询房间状态和客户端到中继的 Ping 往返时间，复用同一条已建立的控制连接。窗口里的「测延迟」测量两台电脑间应用层的完整往返，需等待 peer up。

### 帧格式与生命周期

- 每帧包含 ASCII 标识 MR04、2 字节大端长度和 1 至 512 字节 Protobuf 消息。请求 ID 必须非零。错误标识、非法长度或解码失败时关闭连接。
- Status 和 Ping 按房间码校验。控制连接可重复使用，客户端最多挂起 64 个请求，通过 ID 匹配响应。服务端按连接内到达顺序处理，每次只缓存一条回复。首次请求限时 5 秒，控制连接回复后空闲期限为 30 秒。超时或取消时移除对应等待项，迟到的回复会被忽略。断线后调用方应新建 Channel。
- Join 必须使用独立连接，成功匹配后分别返回 RESPONDER 和 INITIATOR。接下来的字节直接交给原有 Link 握手和加密帧处理。房间拒绝、已占用和不支持的方法有独立结果码。配对等待时限 60 秒。
- RPC 不提供传输层加密。跨网时必须保留下方的 TLS 入口。服务不接收双机安全密钥。

## 跨网部署

守护进程只监听 127.0.0.1。给服务器配置域名、对应的有效证书和 TCP TLS 入口。下面是 Nginx stream 模块的配置示例，放在主配置顶层，按实际证书路径、可用端口和防火墙规则调整。无需 HTTP 路由。不要把明文回环端口直接映射到公网。

```nginx
stream {
    server {
        listen 45872 ssl;
        ssl_certificate     /etc/nginx/tls/fullchain.pem;
        ssl_certificate_key /etc/nginx/tls/privkey.pem;
        ssl_protocols TLSv1.2 TLSv1.3;
        proxy_pass 127.0.0.1:45871;
        proxy_timeout 90s;
    }
}
```

1. 两台电脑使用不同机器名、相同的 MWOB 安全密钥。房间码必须独立生成，不能复用安全密钥。
2. 运行 mwob-client-r4.exe，清空「对端地址」，「中继地址」填写同一个域名和端口，如 relay.example.org:45872。两端填写同一房间码，点击启动。房间码不会保存到 GUI 设置。
3. 中继模式跳过本机 TCP 监听和 UDP 发现。出现 peer up 后测延迟。只在本机测试时可以用 127.0.0.1:45871 连接明文回环服务。其他地址一律校验 TLS 证书。
4. 恢复直连时清空中继地址和房间码，再按原来的方式填对端。直连模式仍需要可用的本地端口。

## 排障

在项目根目录运行命令行工具。将单个房间码放入客户端环境变量 MWOB_ROOM，执行下列命令。探测不占用配对名额。

```sh
python -m mwob relay-status relay.example.org:45872
```

| 结果 | 含义 |
| --- | --- |
| idle | 服务可达，房间没有客户端 |
| waiting | 只有一端已加入，检查另一端地址和房间码 |
| paired | TCP 转发已建立，仍需等双机密钥握手和 peer up |
| room rejected | 房间码未在当前服务注册 |

CLI 启动用 run --relay HOST:PORT，或在现有 JSON 配置增加 relay 字段并设置 MWOB_ROOM。两种方式都要关闭 discover 并清空 peers。密钥可沿用现有本地配置。中继能看到房间码、连接时序和流量大小。原有应用层握手及帧保护保持不变，未做独立安全审计。

## 实现与验证

- 主线程用 epoll 处理已就绪的连接，通过有序集合定位最近的超时时刻。等待配对时更新期限，连接移交或关闭时删除对应计时项。每个请求使用独立递增编号，避免文件描述符复用导致旧事件误操作新连接。Join 请求为 MW01 加 32 个小写十六进制字符，返回 0 或 1 指定握手角色。RoomStatus 请求为 MS01 加房间码，返回 I、W、A。X 表示拒绝。以上为旧版协议，每条旧版连接只有一个控制请求。R4 协议见上文。
- 主线程用有界 Unix socketpair 轮询分发完整连接对。移交前从主线程 epoll 注销，某工作线程队列满时尝试其他线程。每个工作线程独享 epoll 和 PMR 内存池。每个会话两个 16 KiB 缓冲，暂停读取实现背压。会话 ID 避免文件描述符复用时误处理旧事件。
- 注册限时 5 秒，等候配对 60 秒，转发空闲 30 秒回收。正常收到 FIN 后先转发剩余字节，再对另一端执行写半关闭。反向数据仍可发送，双方结束或空闲超时后释放房间。连接重置等硬错误会中止会话。注册房间上限 4096，实际容量受进程文件描述符上限、内存及网络影响。

```sh
MWOB_RELAY_BIN=build/r4/mwob-relay python3 -B -m unittest discover -s tests -t .
```

集成测试启动临时回环服务和模拟屏幕，验证分段注册、未完成请求超时、连续 25 次房间复用、房间状态、错误房间、取消等待、重复接入、跨屏移动、RTT、重连和 64 房间双向数据一致性。每个房间每方向传输 256 KiB。这个测试不代表公网延迟或最大吞吐量。

## 本地性能对比

在 WSL 的项目根目录运行以下命令。第一个参数为保留的上一版二进制文件，可省略，只测当前版本。

```sh
python3 -B tools/bench_relay.py dist/mwob-relay-cpp17 build/r4/mwob-relay
```

基准脚本沿用旧协议以便跨版本比较，不衡量 MR04 编解码速度。程序自动创建和释放临时回环服务。每次启用两个转发线程和一对已配对连接，分别测试空载和 384 个其他房间各有一个等待者时的延迟。每轮预热 25 次，再取 500 个样本，交替执行版本，输出三轮分位数的中位数，单位为微秒。可通过 --idle、--samples、--rounds 调整规模。等待连接数量需低于系统允许的文件描述符上限。

- status 包括新建 TCP 连接、查询已配对房间状态和关闭查询连接。
- echo 通过已配对的连接往返 32 字节，校验两个方向的内容。该测试不经过 TLS、键鼠钩子或桌面注入。

### R3 实测记录

WSL 本机回环，单位为微秒。下表按 P50 / P95 / P99 展示。复测命令为 `python3 -B tools/bench_relay.py dist/mwob-relay-r3 dist/mwob-relay-cpp17 --rounds 5 --samples 1000`。

| 等待房间 | 类型 | 上一版 | R3 |
|---:|---|---|---|
| 0 | status | 124.2 / 276.0 / 387.7 | 112.3 / 244.4 / 326.5 |
| 0 | echo | 129.9 / 236.8 / 299.8 | 129.7 / 183.2 / 278.5 |
| 384 | status | 264.4 / 486.0 / 663.1 | 128.2 / 318.3 / 416.5 |
| 384 | echo | 132.0 / 238.9 / 344.8 | 113.7 / 180.4 / 245.6 |

首轮默认参数测试中，384 个等待房间时 status P95 从 456.8 降至 271.6，但空载 status P95 从 194.5 升至 255.3。复测反转了空载尾延迟的变化方向，尚无稳定的空载尾延迟结论。已配对连接沿用原有工作线程，echo 的差异也可能受系统调度影响。不要将该结果换算成实际鼠标延迟改善幅度。

## 多节点与统计

参见 [R5 Redis 网关与 R6 Kafka 统计](CLUSTER.md)。
