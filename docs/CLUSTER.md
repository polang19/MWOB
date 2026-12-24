# R5 Redis 网关与 R6 Kafka 统计

客户端沿用 Windows R4，地址改为网关的 TLS 入口。两个网关可以同时接入同一组节点。客户端只连接网关，业务流量经过网关和选中的中继。多一跳有延迟和带宽成本，两台能直连的机器可以继续直连。

## 构建与运行

Linux x86-64，C++17。完整构建需要 CMake、g++、protobuf-compiler、libprotobuf-dev、libasio-dev、libssl-dev、libhiredis-dev 和 librdkafka-dev。测试额外需要 redis-server、redis-tools 和 Python Protobuf。编译时可单独关闭任一扩展。两个开关默认关闭，保留轻量版中继。

```sh
cmake -S relay -B build/r6 -DCMAKE_BUILD_TYPE=Release -DMWOB_CLUSTER=ON -DMWOB_KAFKA=ON
cmake --build build/r6 -j2
cmake --install build/r6 --prefix dist/r6
```

已构建的 dist/r6 目录面向 Ubuntu 24.04，复制时保留 lib 子目录。自行构建需安装系统运行库 librdkafka1。Windows 客户端无需安装 Redis 或 Kafka。

## 两节点示例

先准备单实例 Redis，绑定回环地址。Kafka 可选，用已有集群创建 mwob.session.v1 主题。以下命令在项目根目录同一个 Bash 会话中运行。房间码是独立随机凭据，通过安全渠道交给双方。正式运行请从权限受限的环境文件加载固定房间码，所有网关和中继使用同一组码。

```bash
export MWOB_REDIS_PORT=6379
export MWOB_ROOMS="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
# Redis 使用密码时通过环境变量 MWOB_REDIS_PASSWORD 提供。
# 有可用的本机 Kafka 代理时取消下一行注释。
# export MWOB_KAFKA=127.0.0.1:9092
MWOB_NODE=east dist/r6/mwob-relay 45901 2 &
east_pid=$!
MWOB_NODE=west dist/r6/mwob-relay 45902 2 &
west_pid=$!
MWOB_NODES=east=45901,west=45902 dist/r6/mwob-gateway 45870
# Ctrl+C 停止前台网关后停止本次创建的两个节点
kill "$east_pid" "$west_pid"
wait
```

将 [TLS 代理示例](RELAY.md#跨网部署) 中的 proxy_pass 改为 127.0.0.1:45870。两个客户端清空对端地址，使用相同中继房间码、相同的双机安全密钥和不同机器名。网关兼容旧版和 R4 RPC。可用第二个网关进程监听另一个端口，两个网关的节点名和对应后端必须一致。

**部署边界** 网关和中继只监听回环地址。节点列表显式配置，在线状态自动注册。跨主机时需将远端节点和同一 Redis 实例通过受保护隧道映射到本机端口。Kafka 当前用明文客户端协议，仅适合受信任的隔离网络或安全隧道。服务未内置公网 TLS、Kafka SASL 或 Redis Cluster 分片支持。

## R5 分配规则

- 网关用独立的 Asio 事件循环接收连接，只解析首帧。Redis 操作由两个调度线程处理。网关同时最多保留 4096 条隧道，每方向固定 16 KiB 转发块。首次连接限时 5 秒，已连接隧道空闲 75 秒后关闭。
- 节点每秒用进程代次令牌刷新 mwob:node:<name>，有效期 5 秒。节点名必须唯一。退出时比较令牌再删除，防止旧进程误删新注册。
- Redis Lua 脚本按房间码的 SHA-256 摘要访问 mwob:route:<digest>。已分配且节点有效时复用该节点。首次 Join 在可用节点中选择未过期房间租约最少的节点。mwob:load:<token> 是按过期时间排序的集合。查询和 Ping 不创建房间租约。
- 路由租约 75 秒，覆盖 60 秒的配对等待期，活跃房间每秒批量续期。断开后短期保留路由，所以负载表示近期分配数。故障节点心跳过期后，双方重连时重新分配。原 TCP 流无法无缝迁移。
- Redis 中断时，已建立的隧道不依赖 Redis。新连接分配失败会关闭，客户端自动退避重试。Redis 数据丢失、长时间网络分区或重复节点名可能导致路由状态暂时不一致，当前没有跨分区强一致保证。

## R6 事件统计

设置 MWOB_KAFKA 后，中继通过本地有界 socketpair 非阻塞提交事件，独立线程调用 librdkafka。单个生产者队列最多 4096 条，消息超时 3 秒，退出时最多等待 1.2 秒刷新。主题为 mwob.session.v1，按随机会话标识分区。事件表示中继配对与释放，不代表应用层已完成密钥握手。

每条 JSON 含 v、node、session、event、reason、bytes、duration_ms、ts_ms。bytes 为双向成功转发的字节总量，排除配对角色回复，包含后续应用握手和加密帧。没有键鼠内容、剪贴板、双机密钥、房间码或客户端 IP。关闭原因包括 eof、io_error、idle 和 shutdown。队列满、投递超时和进程崩溃时事件可能丢失，正常退出时在 stderr 报告投递及丢弃计数。

用 kcat 消费并输出累计统计，或将现有 JSONL 文件重定向给同一个程序。统计工具在最近 65536 个会话和事件类型组合内去重，默认每 100 条输出一次。缺失关闭事件时不能据此推断精确在线数。

```sh
kcat -b 127.0.0.1:9092 -C -t mwob.session.v1 -o beginning -f '%s\n' | python3 tools/session_stats.py --every 10
```

## 验证

```sh
cmake --build build/r6 --target mwob-kafka-test
MWOB_CLUSTER_BIN=build/r6 MWOB_RELAY_BIN=build/r6/mwob-relay python3 -B -m unittest discover -s tests -t .
```

集成测试使用临时目录、随机端口、独立 Redis 和 librdkafka 的单 broker 模拟集群。测试两个入口、两个中继，覆盖混合协议、分配、租约、节点退出、依赖中断、事件消费和去重。生产 Kafka 的认证、持久化、副本切换以及跨主机延迟需在目标环境验证。
