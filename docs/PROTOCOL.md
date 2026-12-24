# 协议

## 1. 连接

```
A 机                                    B 机
  ├── TCP connect ──────────────────────►│  (默认 45870)
  │                                      │
  │◄──── hello_ack {nonce_s, layout} ────│
  │──── auth {HMAC(psk,"client"||nc||ns)}►│
  │◄──── auth_ok {HMAC(psk,"server"||ns||nc)} ─┤
  │                                      │
  │══════ 之后所有帧都是加密 + MAC ═══════│
```

握手帧是明文（还不信任对方），但带 HMAC 证明，能防中间人（前提是密钥没泄露）。
双方各自用 `(nonce_c, nonce_s)` 派生本方向的会话密钥，方向不同密钥不同。

## 2. 帧格式

### 握手阶段
```
u32 长度 | UTF-8 JSON
```

### 加密阶段
```
u32 密文长度 | u32 序号 | 密文 | 16 字节 tag
```

- `keystream = SHAKE-128(enc_key || u32be(seq))`，`密文 = 明文 XOR keystream`
- `tag = HMAC-SHA256(mac_key, "mwob1" || u32be(seq) || 密文)[:16]`
- `seq` 每方向独立、从 0 严格递增；收到重复/跳跃直接断开（防重放）
- 密钥分离：`enc_key = HMAC(session_key,"enc")`，`mac_key = HMAC(session_key,"mac")`

## 3. 握手报文

| 方向 | 字段 | 说明 |
| --- | --- | --- |
| C→S | `t=hello, v, id, name, nonce, layout` | 版本、机器 id、显示名、16 字节 nonce、显示器布局 |
| S→C | `t=hello_ack, v, id, name, nonce, layout` | 同上 |
| C→S | `t=auth, proof` | `HMAC(psk, "mwob-v1client-auth"+nc+ns)` 的 hex |
| S→C | `t=auth_ok, proof` / `t=auth_fail` | 服务端证明 |

`layout` 结构：

```json
{"id":"pc-a","name":"A","monitors":[
  {"x":0,"y":0,"w":2560,"h":1440,"name":"\\\\.\\DISPLAY1","primary":true}
]}
```

坐标为虚拟桌面坐标（多屏时可能为负）。

## 4. 运行期报文

| t | 字段 | 方向 | 含义 |
| --- | --- | --- | --- |
| `enter` | `x,y` | 控制端→被控端 | 开始接管，光标放到 (x,y)（对端虚拟桌面坐标） |
| `move` | `x,y` | 控制端→被控端 | 绝对坐标移动（不是增量） |
| `button` | `b, down` | 控制端→被控端 | `left/right/middle/x1/x2` |
| `wheel` | `d, h` | 控制端→被控端 | `d` 为原始滚轮增量（120 的倍数），`h` 横向 |
| `key` | `vk, scan, down, ext` | 控制端→被控端 | 扫描码优先；`ext` 为扩展键 |
| `leave` | `why` | 控制端→被控端 | 结束接管（`edge` / `hotkey` / `local` / …） |
| `cursor` | `x,y,clamped` | 被控端→控制端 | 光标被自身桌面边界夹住，请求修正 |
| `reclaim` | — | 被控端→控制端 | 本地用户动了鼠标，收回控制权 |
| `layout` | `layout` | 双向 | 显示器布局更新 |
| `clip` | `k=text, d` | 双向 | 剪贴板文本 |
| `ping` / `pong` | `n` | 双向 | 心跳（5 秒），20 秒无消息判死 |

## 5. 发现（可选）

UDP 广播到 `255.255.255.255:45875`，每 3 秒一次：

```json
{"t":"mwob-discover","id":"pc-a","name":"A","port":45870,"fp":"<密钥指纹12字节>"}
```

`fp` 是密钥的 SHA-256 前缀，用来保证只有同一"组"的机器互相连接（不同密钥的广播
直接丢弃）。它会泄露"这台机器在用哪个密钥组"，介意的话关掉 `--discover`。

## 6. 安全说明

- 这是**自研的、未审计的**协议，用于学习和内网。生产请用 Noise / TLS 1.3。
- 密钥只存在命令行参数或 JSON 配置里，不落盘（原版会明文写进 settings.json）。
- 握手失败会立即断开，不泄露任何信息。
- 重放、篡改、错密钥都有单测覆盖（`tests/test_protocol.py`）。
