> 历史资料。本文保留早期打包路径、操作说明及原理分析。当前入口见 [项目首页](README.md)，使用前请按新版指南选择客户端。

# mwob — 从零复刻「无界鼠标」(Mouse Without Borders)

一套键盘鼠标控制多台 Windows 电脑：鼠标移到屏幕边缘就"走"到另一台机器上，
键盘、剪贴板跟着走。Windows 提供 Go 原生前台控制版和 Python 自动穿屏版。可选的 Linux 中继使用 C++17。R4 增加 Protobuf 异步 RPC，Windows 版已内置所需运行库。

- [R8 单中继十万连接压测与复现](docs/perf-r8/README.md)
- [R7 原生客户端、C++17 服务和 Go 压测器](docs/NATIVE.md)
- [R5 Redis 网关与 R6 Kafka 统计](docs/CLUSTER.md)
- [R4 升级与协议](docs/RELAY.md#r4-rpc)

- 跨网配对、部署与故障诊断：[C++ 中继使用说明](docs/RELAY.md)

- 原理分析：[README 下半部分](#二原理分析从屏幕边缘到另一台机器) / [docs/PRINCIPLES.md](docs/PRINCIPLES.md)
- 协议细节：[docs/PROTOCOL.md](docs/PROTOCOL.md)
- 5 分钟上手：[三快速开始](#三快速开始两台电脑)

```
mwob/
  mwob/layout.py        屏幕几何、机器排布、边缘穿越与比例映射
  mwob/controller.py    本机输入 -> 远端（发送端状态机）
  mwob/executor.py      远端输入 -> 本机注入（接收端）
  mwob/net.py           TCP 会话 + UDP 发现
  mwob/protocol.py      帧格式与消息
  mwob/crypto.py        预共享密钥握手 + 认证加密
  mwob/platform/win32.py 底层钩子、SendInput、多显示器、剪贴板
  mwob/platform/fake.py  内存里的假屏幕（测试用）
  mwob/agent.py         把上面这些接到一起
  mwob/cli.py           命令行
  mwob/gui.py           打包用的图形界面（Tkinter）
  mwob/outbox.py        发送队列（合并+优先级）
  launcher.py            PyInstaller 入口
  assets/mwob.ico        图标
  dist/mwob.exe          打包好的单文件程序
  scripts/verify_real.py 真机注入验证
  tests/                53 个单元 + 回环端到端测试
```

---

## 零、双击即用（已打包成 exe）

`dist/mwob.exe` 是单文件绿色版（约 10 MB，目标机器不需要装 Python）。

旧版界面截图仅在本地保留。

两台电脑：

1. 各自双击 `mwob.exe`；
2. 第一台点「生成」→「复制」，第二台粘贴到「安全密钥」；
3. 第二台在「对端地址」填第一台显示的「本机地址」，例如 `192.168.1.10:45870`；
4. 两台都点「启动」，状态变成「已连接」，日志里出现 `topology: right:XXX`；
5. 鼠标推到那一侧屏幕边缘就过去了，`Ctrl+Alt+F12` 立刻夺回。

第一次启动 Windows 会弹防火墙，务必勾选「专用网络 → 允许访问」，否则对方永远连不上。
exe 没有代码签名，SmartScreen 可能提示「未知发布者」，点「更多信息 → 仍要运行」。

到新机器先跑一次 `mwob.exe --selftest`：弹框报告显示器、输入钩子、注入坐标是否正常，
同时写进 `%LOCALAPPDATA%\mwob\selftest.txt`。

更细的步骤和排错见 [dist/使用说明.txt](dist/使用说明.txt)。

打包命令（改代码后重新生成）：

```powershell
python -m PyInstaller --noconfirm --onefile --windowed --name mwob ^
  --icon assets\mwob.ico --add-data "assets\mwob.ico;assets" ^
  --distpath dist --workpath build --specpath build launcher.py
```

## 一、先说结论：这个复刻能跑到什么程度

实测（本机 2560×1440，Windows 10）：

| 能力 | 状态 |
| --- | --- |
| 全局鼠标/键盘捕获并"吞掉"事件 | ✅ `selftest --exercise` 实测：钩子返回 1 时注入的移动被拦下，指针纹丝不动 |
| 走到边缘穿越到对端 | ✅ 回环集成测试 + 真机脚本 |
| 远端 1:1 还原光标位置 | ✅ 真机：转发 +700,+240 后指针精确落在 (700,540) |
| 键盘（扫描码）/ 按键 / 滚轮 | ✅ 集成测试 |
| 按对端实际位置回算、往返不漂移 | ✅ 单元测试 |
| 粘键清理、断线/被抢回自动回本地 | ✅ 单元测试 |
| 剪贴板文本双向同步、不回环 | ✅ 集成测试 |
| 身份认证 + 加密 + 防重放 | ✅ 单元测试（篡改/重放/错密钥全部拒绝） |
| UAC / 锁屏（安全桌面）里可控 | ❌ 需要 SYSTEM 服务，见 §2.6 |
| 注入到管理员权限窗口 | ❌ UIPI 限制，需以管理员身份运行本程序 |
| 文件拖放、4 机图形化布局面板 | ❌ 未实现（可用 `--pos` 手工排布） |

---

## 二、原理分析：从屏幕边缘到另一台机器

### 2.1 总体结构

```
   PC-A（正在用键盘的这台）                         PC-B
 ┌──────────────────────────────┐          ┌──────────────────────────┐
 │ 物理鼠标/键盘                 │          │                          │
 │   ↓                          │          │                          │
 │ WH_MOUSE_LL / WH_KEYBOARD_LL │          │  TCP 收帧                │
 │   ↓ 判断：越过边缘了吗？       │   TCP    │   ↓                      │
 │   ├─ 否 → 放行（return 0）    │ ───────► │  SendInput 注入           │
 │   └─ 是 → 吞掉（return 1）    │          │   ↓                      │
 │          + 打包成消息 ────────┼─────────►│  远端光标移动/按键         │
 └──────────────────────────────┘          └──────────────────────────┘
```

关键点：**没有"主机/从机"的固定角色**。谁的键盘被按，谁就是控制端；一条 TCP
连接双向使用，A 可以控制 B，B 也可以随时把鼠标走回 A。

原版 Mouse Without Borders（微软 Garage 2011，作者 Truong Do，2023 年并入
PowerToys）结构一模一样，只是它多了一个 Windows 服务，用来在安全桌面上注入。

### 2.2 捕获：为什么非得用底层钩子

要把"鼠标移到边缘之后继续移动的那部分位移"截下来，普通窗口消息（WM_MOUSEMOVE）
不行——消息到窗口时，光标已经被系统移动并裁剪到屏幕内了，越界的那一段位移丢失。
唯一的用户态办法是 `SetWindowsHookEx(WH_MOUSE_LL / WH_KEYBOARD_LL)`：

- 钩子回调在**安装它的那个线程**的消息循环里被调用（所以必须有一个 `GetMessage`
  循环，`platform/win32.py:HookSource`）。
- 回调返回 `1` 就是吞掉这条输入，系统不再把它投递给任何窗口、也不移动光标。
- 回调必须**极快**。系统有个 `LowLevelHooksTimeout`（默认 1 秒左右），超时会把钩子
  静默摘掉，输入就"漏"过去了。所以我们的回调只做算术，网络发送全丢给队列。

这里有两个坑，是实测出来的（`docs/PRINCIPLES.md` 有完整数据）：

**坑 1：`MSLLHOOKSTRUCT.pt` 不会被裁剪到桌面边界。**
在 2560 宽的屏幕上把指针推到最右边，回调里 `pt.x` 会给出 2627、2637 这种
越界值，而 `GetCursorPos()` 仍然停在 2559。正是因为这个"越界量"存在，程序才
知道用户是想往右走。如果 pt 被裁剪，边缘穿越根本无从判断。

**坑 2：`pt` 是"事件处理后的新位置"，`GetCursorPos()` 是"事件处理前的位置"。**
两者相减正好是一次硬件位移：

```python
dx = info.pt.x - GetCursorPos().x   # 一次真实的鼠标增量（像素）
```

**坑 3（最隐蔽）：DPI 虚拟化。**
进程如果不是 Per-Monitor DPI Aware，`GetCursorPos()` 返回的是**逻辑坐标**
（2560 的屏幕在 150% 缩放下返回 1706），而钩子里的 `pt` 是**物理像素**。
两者相差 1.5 倍，坐标全错。所以 `enable_dpi_awareness()` 必须在任何窗口/光标
API 之前调用。这个问题是在真机上对比 probe 数据才发现的。

**坑 4：钩子会看到自己注入的事件。**
`SendInput` 注入的事件同样会走 `WH_MOUSE_LL`，带 `LLMHF_INJECTED` 标志。
不过滤的话，B 注入 → B 的钩子看到 → 再转发给 A → A 注入 → …… 两机死循环。
`HookSource` 默认丢弃 injected 事件，这是**必须**的。

### 2.3 边缘判定与坐标映射（layout.py）

每台机器上报自己的显示器布局（`EnumDisplayMonitors`，虚拟桌面坐标，多屏时可能为负）。
机器按网格排布（`--pos ID=列,行`，不给就按 id 排序排成一行）——这就是原版那个
2×2 拖拽布局框的极简版。

两台机器"相邻"的定义：矩形**贴边**，且在该边上**投影有重叠**。

```
        ┌───────────┐
        │     A     │   A 的右边缘 = B 的左边缘
        │  1920×1080│   y 方向重叠区间 0..900
        └───────────┘┌──────────┐
                     │    B     │   900 高
                     │ 1600×900 │
                     └──────────┘
```

进入点的 y 是**按共享边比例映射**的：

```
rel      = (y_arr - 重叠区上沿) / 重叠区高度
B 的 y   = B.top + rel × B 的高度
```

反方向用同一个 `rel` 算回去，所以「A→B→A」往返不会漂移——这一点有单测
（`test_return_has_no_vertical_drift`）。不同分辨率、多显示器都在这一步处理。

### 2.4 控制权状态机（controller.py）

只有两个状态：`LOCAL` / `REMOTE`。

进入远端（`_local_move`）：
1. `nx, ny = 当前光标 + 增量`，若还在本机桌面内 → 放行（return 0），什么都不做。
2. 越界 → 算出从哪条边出去、夹回边界上的落点。
3. 查排布：这条边对面是谁、落点在不在共享边上。查不到 → 放行（系统自己处理）。
4. 找到 → 把本机光标停在边缘、隐藏本机指针、发 `enter(x,y)`、返回 1 吞掉事件。

在远端（`_remote_move`）：增量直接累加到"远端虚拟光标"上，逐条发 `move`；
一旦越过返回方向的边界，就发 `leave`、按对端当前位置反算本机落点、把光标放回去。

对端（executor.py）每收一条 `move` 就 `set_cursor`；如果目标超出自己的桌面
（多屏不是矩形，只有对端自己知道边界在哪），就夹住并回一条 `cursor{clamped:true}`，
控制端据此修正自己的虚拟坐标，避免"推了半天不回来"。

几个真实使用里必须处理的细节：

- **粘键**：按着 Ctrl 切回本机时，对端会一直以为 Ctrl 按着。所以切回时会给对端
  补发所有按下的键的 `key up`（`_release_remote_keys`）。
- **对端本地用户抢回**：远端正被人控制时，那台机器的物理鼠标一动，就发 `reclaim`
  并把控制权交还（`--policy reclaim`，默认）。也可以选 `block`（完全锁住，
  接近原版"一套键鼠"的体感）或 `ignore`。
- **断线**：心跳 20 秒收不到就断开，并强制回本地，否则用户会被"困"在远端。
- **热键**：`Ctrl+Alt+F12` 强制回本地；`Ctrl+Alt+F1..F4` 直接跳到第 N 台
  （不用走到边缘）。

### 2.5 注入（win32.py）

- **鼠标**：`SendInput` + `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK`，
  把坐标归一化到 0..65535。比 `SetCursorPos` 更"真"：它产生真正的鼠标输入事件，
  hover、拖拽、raw input 游戏都能看到；`SetCursorPos` 只是把指针摆过去。
- **键盘**：`KEYEVENTF_SCANCODE` 按**扫描码**注入，而不是虚拟键码。这样不管对端
  是什么键盘布局，物理键位都对得上（和真实键盘走同一条路径）。
- **按键**：左/右/中/X1/X2；**滚轮**：`MOUSEEVENTF_WHEEL/HWHEEL`，直接透传
  `mouseData` 的增量（支持高精度滚轮）。
- **隐藏本机指针**：Windows 没有"全局隐藏指针"的 API。用 1×1 全透明光标 +
  每 30ms 重新 `SetCursor` 一次（窗口重绘会把它改回去），只能算尽力而为。

### 2.6 为什么原版一定要装一个 Windows 服务

这是原版和普通"远程控制"程序最大的架构差异，也是它安装时要管理员权限的原因：

- **UIPI**：普通权限进程 `SendInput` 不到管理员权限的窗口（任务管理器、UAC 之后的
  程序）。所以 mwob 自己也需要以管理员运行才能覆盖这些窗口。
- **安全桌面**：UAC 弹窗、锁屏、Ctrl+Alt+Del 界面运行在另一个桌面（Winlogon /
  Secure Desktop）上。用户态进程看不见也注入不进去。原版的做法是装一个
  **SYSTEM 权限的 Windows 服务**，由它 `OpenInputDesktop` + `SetThreadDesktop`
  切到安全桌面，再 `SendInput`。

本复刻**没有做服务**：那需要管理员权限安装、还要处理会话隔离，属于另一个工程。
影响就是：UAC 弹窗和锁屏界面控制不了（文件在 `docs/PRINCIPLES.md` 里写了实现路径）。

### 2.7 传输与安全（net.py / crypto.py）

- TCP 长连接，一条连接双向；默认端口 45870，UDP 45875 用于广播发现。
- 预共享密钥（原版的"安全密钥"，形如 `ABCD-EFGH-IJKL-MNOP`）：
  `PSK = SHA256("mwob-psk:" + key)`，握手时双方用 nonce 互相 HMAC 证明持有密钥，
  之后每方向派生独立会话密钥。
- 每帧：`u32 长度 | u32 序号 | 密文 | 16 字节 HMAC`。密文 = 明文 XOR
  `SHAKE-128(密钥||序号)`（先加密后 MAC）。序号严格递增，重放/乱序直接拒。
- **这是自研的 demo 级协议，没经过审计**，生产环境请换 Noise/TLS。原版用的是
  AES，密钥同样明文存在 `%LOCALAPPDATA%\...\settings.json` 里（这一点还被安全
  研究者吐槽过）。

### 2.8 剪贴板

没有可靠的"剪贴板变了"事件（除非占一个窗口收 `WM_CLIPBOARDUPDATE`），所以轮询
`GetClipboardSequenceNumber()`——任何进程写剪贴板它都会变，不用读内容就能发现变化。
两个哈希（我发出去的 / 我从远端收下的）用来防止 A→B→A 的回声。

---

### 2.9 网络不稳时怎么自保

鼠标在别人手里时，最怕的不是卡，而是"卡死"——本机输入被吞、指针被藏，用户什么都做不了。
所以几个超时是刻意压得很短的：

| 场景 | 检测方式 | 结果 |
| --- | --- | --- |
| 控制中，对端 1.5 秒没有任何消息 | 控制器看门狗（每 0.5s 检查） | 立即收回控制权、恢复指针、补发按键释放 |
| 链路半开/静默 | 每 2 秒应用层 ping，8 秒收不到任何帧 | 断开并自动重连（1s 起，最长 15s 退避） |
| 对端不读数据、发送缓冲写满 | `drain()` 2 秒超时 | 断开并重连 |
| 网络拥塞 | 移动消息只保留最新一条（合并），点击/按键不丢 | 光标跟手，不会"追着跑" |
| 大段剪贴板 | 剪贴板帧低优先级，每批最多发 1 个 | 不会挡住鼠标 |
| 两端同时拨号（自动发现常见） | 约定"机器 id 小的那台负责拨号"，两端保留同一条连接 | 不会互相把对方的连接关掉 |
| 插拔显示器 / 改分辨率 | 每 6 秒比对一次显示器布局 | 自动重新同步，不用重启 |

对应实现：`outbox.py`（合并+优先级）、`net.py`（写超时）、`controller.py`（看门狗）、
`agent.py`（心跳/重连/布局轮询）。都有测试覆盖（`test_outbox.py`、
`test_controller.py` 的 stall 系列、`test_integration.py` 的 frozen network 用例）。

### 2.10 延迟到底花在哪

本机回环实测（没有任何网络参与）：

| 环节 | p50 | p99 |
| --- | --- | --- |
| 钩子判定 → 对端像素落下（加密 + TCP + 解码 + 注入 全链路） | 0.28 ms | 1.1 ms |
| SendInput 绝对移动 → 系统光标真的到了 | 0.46 ms | 1.6 ms |

软件本身不是瓶颈。真正决定手感的是下面四件事：

1. **发包频率**。Windows 钩子按硬件频率回调：1000Hz 鼠标就是 1000 事件/秒。一个事件一个 TCP
   段，在 Wi-Fi 上会被放大成几十毫秒的排队（省电模式更糟），对端也要每秒做 1000 次
   `SendInput`，把目标窗口的消息队列灌满。现在按 4ms 合并，线上约 **250 包/秒**，并且永远
   携带最新位置；停手时由兜底定时器补发最后一个位置。
2. **一个 Windows 计时器的坑**（这次真踩到了）。`time.monotonic()` 在 Windows 上是
   `GetTickCount64`，分辨率 **15.6ms**；asyncio 会把"落在当前时钟刻度内"的定时器当成已到期，
   于是 loop 一忙，`call_later(0.004)` 0.1ms 后就触发——250Hz 的限速直接变成 3000Hz。
   所以限速判断必须在钩子线程里用 `perf_counter` 做，asyncio 定时器只当兜底。
3. **网络**。局域网 0.3–2ms；Wi-Fi 2–20ms，省电模式会有 50–100ms 的突发；VPN/跨城 20–150ms。
   程序里点「测延迟」可以量出 min/avg/p95/max，`RTT` 每 10 秒也会写进日志。
4. **对端显示**。输入进消息队列 → 合成器 → 60/144Hz 刷新，通常 20–40ms，这部分任何软件
   都改不了。

## 三、快速开始（两台电脑）

两台都在同一局域网，装 Python 3.9+（Windows 自带即可），把 `mwob/` 目录拷过去。

**B 机（被控端也可以反过来控 A）：**

```powershell
python -m mwob run --id pc-b --name "B" --port 45870 --key "ABCD-EFGH-IJKL-MNOP"
```

**A 机：**

```powershell
python -m mwob run --id pc-a --name "A" --port 45870 --key "ABCD-EFGH-IJKL-MNOP" --peer 192.168.1.23:45870
```

- 两台机器的 `--key` 必须一致（不一致会握手失败，日志里能看到 `authentication failed`）。
- 排布默认按 id 排序排成一行：`pc-a` 在左，`pc-b` 在右。所以**在 A 上把鼠标推到
  屏幕最右边**就进 B 了；在 B 上往左推回来。
- 想换位置/四台机器：`--pos pc-a=0,0 --pos pc-b=1,0 --pos pc-c=0,1 --pos pc-d=1,1`
  （两台机器要给出一致的排布）。
- 想少打 IP：两边都加 `--discover`，同密钥的机器会通过 UDP 广播自动连上。
- 退出：`Ctrl+C`。被控时想立刻夺回鼠标：`Ctrl+Alt+F12`。

防火墙：第一次运行 Windows 会弹窗，允许"专用网络"即可；或者手动放行
`netsh advfirewall firewall add rule name=mwob dir=in action=allow program="C:\...\python.exe"`。

**同一台机器上演示（两个进程，会真的接管指针）：**

```powershell
.\scripts\demo-local.ps1
```

---

## 四、测试与验证

```powershell
python -m unittest discover -s tests -t .   # 73 个测试，约 12 秒
python -m mwob selftest                     # 显示器/钩子/注入/剪贴板自检
python -m mwob selftest --exercise          # 额外验证"钩子真的能吞掉输入"（指针会跳两下再复位）
python scripts\verify_real.py               # 真机全链路：穿越 -> 注入 -> 返回（指针会动几秒）
```

本机实测输出摘要：

```
virtual desktop: 2560x1440 at (0,0)
installing low level hooks ... ok
injection round trip: (1920,1050) -> (1920,1050)  drift=0px  ok
--exercise:  swallowed 1 move(s); pointer held at (60,60)  ok
             without the hook the same move reaches (360,260)  ok

scripts\verify_real.py:
  crossing at the right edge -> remote
  peer cursor after enter: (0, 300)
  after forwarding +700,+240 the real pointer is (700, 540)
  walking back -> local
```

集成测试用两块假屏幕 + 真 TCP 回环，跑的是和真机完全相同的代码路径
（controller → 握手 → 加密帧 → executor → 注入），只有操作系统那层被替换掉：

```
tests/test_layout.py       13  边缘判定/比例映射/多屏/负坐标
tests/test_protocol.py     13  帧格式、分片、篡改、重放、错密钥、会话密钥
tests/test_controller.py   18  穿越/转发/回退/夹取/热键/粘键/抢回
tests/test_integration.py   6  双 Agent 回环：布局交换、全链路、剪贴板、错密钥、断线
tests/test_config.py        3  配置文件解析与覆盖
tests/test_outbox.py        6  发送队列：合并、优先级、上限
tests/test_throttle.py      4  移动限速：立即发送/合并/上限/清空
```

---

## 五、已知限制

- 只有 Windows 后端（架构上 `platform/base.py` 可以接 Linux/macOS，未实现）。
- 不支持安全桌面（UAC/锁屏）、不支持拖放文件、不支持跨机窗口拖拽。
- 注入不到管理员窗口，除非本程序也用管理员运行。
- 加密是自研的，仅适合学习/内网；不要拿来传敏感数据。
- 同一列里显示器宽度不一致时，窄屏右侧会留出"够不着"的空隙（几何上确实不相邻）。

## 六、原版对照

| 原版 Mouse Without Borders | 本复刻 |
| --- | --- |
| `WH_MOUSE_LL` / `WH_KEYBOARD_LL` + 消息循环 | 同（`HookSource`） |
| 2×2 拖拽布局，最多 4 台 | 网格排布 + `--pos`，任意台数 |
| 预共享"安全密钥" + AES | 预共享密钥 + HMAC 互证 + SHAKE/HMAC 帧加密 |
| 一个 SYSTEM 服务处理安全桌面/Ctrl+Alt+Del | 未实现（文档给出实现路径） |
| 剪贴板/图片/文件拖放 | 剪贴板文本 |
| `Easy Mouse`、`Lock all`、`Block remote input` | `--policy reclaim/block/ignore`、`Ctrl+Alt+F1..F4` |
| 自动发现 | `--discover`（UDP 广播） |
