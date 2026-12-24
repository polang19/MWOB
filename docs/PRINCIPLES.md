# 原理细节：Windows 输入栈视角

这份文档记录复刻过程中真正卡住过的点，以及实测数据。想看整体架构先读
[README](../README.md)。

## 1. 一条鼠标输入从设备到程序

```
硬件中断 / USB 报告
   ↓
Raw Input Thread (RIT) —— 内核态把增量累加到"指针位置"
   ↓
调用 WH_MOUSE_LL 钩子链（用户态，安装线程的消息循环里）
   │   每个钩子返回 0 → 继续传；返回 1 → 这条输入被丢弃
   ↓ （没人吞）
更新光标位置（裁剪到虚拟桌面）→ 投递 WM_MOUSEMOVE / 生成 raw input 消息
```

三个结论直接决定了实现方式：

1. 钩子在"更新光标位置"**之前**被调用，所以回调里 `GetCursorPos()` 还是事件前的值，
   而 `MSLLHOOKSTRUCT.pt` 是事件后的目标值。两者之差 = 这一次的硬件增量。
2. 钩子返回 1 时，光标**不会**移动，那条输入也不会进任何窗口队列。这是"吞掉"事件的
   唯一用户态手段，也是边缘穿越的基础。
3. 钩子跑在安装线程上，回调慢于 `LowLevelHooksTimeout` 会被系统静默摘钩。

## 2. 实测：pt 不裁剪，GetCursorPos 裁剪

在一台 2560×1440、150% 缩放的机器上，把指针推到最右边再继续推：

| 事件 | `MSLLHOOKSTRUCT.pt.x` | `GetCursorPos().x` |
| --- | --- | --- |
| 第 1 次 | 2627 | 2559 |
| 第 2 次 | 2637 | 2559 |
| 第 3 次 | 2637 | 2559 |
| 第 4 次 | 2638 | 2559 |

（上面是 DPI-unaware 进程的数据，`GetCursorPos` 返回的是逻辑坐标 1706×1.5≈2559；
同一个进程里 pt 已经是物理像素——这本身就是坑 3 的证据。）

要点：

- `pt` 可以**超出桌面边界**。没有这个性质，"用户想把鼠标推出屏幕"这件事在钩子里
  根本不可见——这是整个程序成立的前提。
- `pt` 在事件被吞掉时**不会累积**：每次都是"当前指针位置 + 本次增量"。实测连续三次
  相同增量，pt 保持在 2627/2637/2638 附近而不是 2627/2654/2681。所以
  `delta = pt - GetCursorPos()` 在吞事件期间依然正确，不会越吞越快。
- `GetCursorPos()` 是被裁剪的，所以它天然就是"本机边界"。

## 3. DPI 虚拟化（最隐蔽的坑）

同一个 2560 宽的屏幕：

| 进程 DPI 感知 | `GetCursorPos().x` | 钩子 `pt.x` | 虚拟桌面宽度 |
| --- | --- | --- | --- |
| 不感知 | 1706 | 2627 | 1706（逻辑） |
| Per-Monitor V2 | 1920 | 2627 | 2560（物理） |

不感知时两个坐标系差 1.5 倍，做任何"增量 = pt - GetCursorPos"都会算出巨大偏移，
表现为鼠标一进远端就飞走。

`win32.enable_dpi_awareness()` 依次尝试：

1. `SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)`
2. `shcore.SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE)`
3. `SetProcessDPIAware()`

必须在创建任何窗口、读取任何显示器/光标信息之前调用。

## 4. 注入：SendInput 的两种写法

| 方式 | 是否产生真实输入事件 | 是否受指针加速影响 | 用途 |
| --- | --- | --- | --- |
| `SetCursorPos` | 否（只是摆指针） | 否 | 只想"摆位置"，例如本机回位 |
| `SendInput` + `MOVE|ABSOLUTE|VIRTUALDESK` | 是 | 否 | 远端光标移动（本复刻采用） |
| `SendInput` + `MOVE`（相对） | 是 | **是** | 不适用：会因加速而速度不一致 |

实测相对注入 10 个单位，指针实际走了 13/16/18 像素（指针加速），所以远端移动必须用
绝对坐标。归一化公式：

```
nx = (x - 虚拟桌面.left) * 65535 / (虚拟桌面.width  - 1)
ny = (y - 虚拟桌面.top ) * 65535 / (虚拟桌面.height - 1)
```

键盘用 `KEYEVENTF_SCANCODE`：扫描码是键盘硬件上报的，与目标机器的输入法/布局无关，
注入后走的是和物理键盘完全相同的路径（`wVk` 在 scancode 模式下被忽略）。

## 5. 为什么原版必须装服务

Windows 有三个"普通用户态进程进不去"的地方：

1. **UIPI**：完整性级别低于目标窗口的进程，`SendInput` 静默失败。管理员窗口
   （任务管理器等）需要程序本身提权。
2. **安全桌面 / Winlogon**：UAC 弹窗、锁屏、Ctrl+Alt+Del 在另一个桌面上。
3. **会话 0 隔离**：服务跑在 session 0，默认看不到用户会话的桌面。

原版（以及 Synergy 这类工具）的做法是装一个 **SYSTEM 服务**，需要时：

```c
HDESK desk = OpenInputDesktop(0, FALSE, GENERIC_ALL);
SetThreadDesktop(desk);          // 切到当前输入桌面（可能是 Winlogon）
SendInput(...);                  // 现在注入能被安全桌面收到
CloseDesktop(desk);
```

再加上 `WTSQueryUserToken` / `CreateProcessAsUser` 把交互进程拉进用户会话。
本复刻没有实现这部分（需要管理员安装服务 + 处理会话切换），所以 UAC/锁屏控制不了——
这是功能缺口，不是 bug。

## 6. 事件时序：一次穿越的完整消息流

```
A 机钩子:      pt=(2567,540)  cur=(2559,540)  → dx=8, 越界
A controller:  RIGHT 边对面是 B，落点 rel=0.5 → entry=(0,540)
               SetCursorPos(2559,540) 停住本机指针；隐藏指针
               → {"t":"enter","x":0,"y":540}
B executor:    SendInput 绝对移动到 (0,540)
A controller:  {"t":"move","x":100,"y":540}
B executor:    SendInput 到 (100,540)；若被自己桌面边界夹住 → {"t":"cursor","clamped":true}
...
B 机用户动了自己的鼠标（非注入事件）→ {"t":"reclaim"}
A controller:  发 leave、释放所有按下的键、恢复指针 → LOCAL
```

## 7. 错误处理清单（都是实际踩过的）

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 鼠标一进远端就飞 | DPI 虚拟化导致坐标系不一致 | Per-Monitor V2 |
| 两机之间事件无限循环 | 钩子没过滤 injected 事件 | `LLMHF_INJECTED` 过滤 |
| 回到本机后 Ctrl 一直按着 | 切回时没给对端补 key up | `_release_remote_keys()` |
| 远端推到边上回不来 | 对端桌面不是矩形，控制端不知道边界 | 对端回报 `cursor{clamped}` |
| 切屏后指针位置漂移 | 正反映射公式不对称 | 统一用共享边上的 `rel` |
| 钩子用一会儿就失效 | 回调里做了网络/IO，超时被摘钩 | 回调只做算术 + 入队 |
