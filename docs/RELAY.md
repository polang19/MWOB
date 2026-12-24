# MWOB 双机中继

两台 Windows 机器如果能互相建立 TCP 连接，建议先用直连。两个内网彼此不可达时，可用一台双方都能访问的 Linux 主机中继。中继增加一段网络路径，实际延迟取决于两端到服务器的路由。客户端不自动切换路径。

## 构建与启动

在 Linux 或 WSL 的项目根目录执行，使用 CMake、C++17 编译器、Linux 系统头文件和匹配的 Protobuf 编译器及开发库。Ubuntu 的构建依赖为 cmake、g++、protobuf-compiler、libprotobuf-dev。示例在 Ubuntu 24.04、GCC 13 上验证。

```sh
cmake -S relay -B build/standalone -DCMAKE_BUILD_TYPE=Release
cmake --build build/standalone -j2
export MWOB_ROOMS="$(openssl rand -hex 16)"
# 仅在自己的终端查看，安全地交给两端，不要发到公开日志
printf '%s\n' "$MWOB_ROOMS"
build/standalone/mwob-relay 45871 2
```

参数依次为回环端口和转发工作线程数（1 到 64）。多个房间码以英文逗号分隔，每个房间仅容纳两端。正式使用请把房间码保存在权限受限的服务环境配置中，重启时重新生成会导致旧客户端无法登录。

还可以设置 `MWOB_ROOMS_FILE` 指向权限受限的房间文件。每行一个不重复的 32 位小写十六进制房间码。文件配置优先于 `MWOB_ROOMS`，在启动时读取。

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

在两台 Windows 设备按 [使用指南](GUIDE.md) 选择中继连接。明文调试只支持字面地址 `127.0.0.1`，任何其他中继地址均要求有效的 TLS 证书。双机安全密钥不发给中继。

## 检查房间

在客户端环境变量 `MWOB_ROOM` 中设置单个已登记的房间码。运行以下命令检查 Status 和 Ping。独立探测不占用配对名额。

```sh
make tools
build/release/mwob-status relay.example.org:45872
```

`idle` 表示房间空闲，`waiting` 表示一端等待配对，`paired` 表示转发已经建立。两个客户端还需单独完成双机握手。探测输出的 RTT 是到中继的延迟。Windows「测延迟」测量应用层双机往返。

[协议说明](PROTOCOL.md) · [多节点集群](CLUSTER.md) · [性能测试](benchmark/README.md)
