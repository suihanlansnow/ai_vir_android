# AVM — Android 虚拟机管理器

面向 Windows 的安卓模拟器管理框架：硬件自探测、按剩余资源自动推算规格、多开编排、状态对账、守护进程化与跨进程文件锁。目标是让「一台机器稳定跑十几开 Android 模拟器」成为可重复、可观测、可自动化的操作。

## 特性

- **硬件自配置**：读取 CPU 物理核/逻辑核、内存、GPU、显存、磁盘，按 `reserve` 预留值推算单实例可用规格与最大并行数量（CPU / 内存 / 磁盘 / 显存四维取最小值）。
- **免 avdmanager 创建 AVD**：直接写入 `config.ini`，不依赖 Java 与 `avdmanager`，创建耗时亚秒级。
- **镜像可选**：`aosp_atd`（自动化/多开首选，资源占用显著更低）与 `google_apis`（需要 GMS/Play 服务时使用）。
- **多开编排**：`up` / `down` 按数量并行创建与启停；`batch` 把多条设备命令合并为单次 adb 调用。
- **启动可靠性**：三段式就绪判定（`sys.boot_completed` → `window` 服务 → 桌面接管焦点）；带窗口启动会等到 `FallbackHome`（“Pixel is starting...” 占位屏）退出才算就绪，headless 跳过该段以免拖慢多开；脏关机自动跳过快照加载；快照损坏/不兼容自动冷启动重试。
- **状态一致性**：`state.json` 原子写入 + 跨进程字节区间锁；进程存活用「退出码 + 进程创建时间」双重校验，规避 PID 复用误判；端口分配与启动 intent 写入也在跨进程锁内完成；四方对账（进程 / AVD 目录 / 端口 / 状态字段）。
- **守护进程**：单实例常驻，串行化状态变更；读通道与写通道分离；写通道按命令优先级排队并可设置排队超时；巡检复用常驻 adb 会话、已就绪实例自动退避；启动时接管已在运行的实例；本地 token 认证。
- **可观测**：`events.jsonl` 生命周期事件（含轮转）、原生采样的 `stats`（宿主 CPU/内存 + 实例 CPU/RSS + GPU 利用率与显存）、实例日志按 20 MB × 3 轮转，`logs -f` 可持续跟踪。
- **AI 自动化友好**：`tap` / `swipe` / `text` / `key` / `install` / `screenshot` / `shell` / `batch` 全部走统一 CLI，且按命令懒导入模块（短命令不再加载采样/探测链）。
- **Web 控制台**：`web` 起一个本地网页，卡片式展示全部实例的实时画面与状态，并用一句中文批量下发操作（“1-10号设备打开 https://example.com”“给1-3号安装 D:\app\test.apk”），规则解析、无外部依赖。

## 环境要求

- Windows 10/11（依赖 WHPX / Hyper-V 硬件加速）
- Python 3.11+
- Android SDK：`emulator` + `platform-tools`（未配置 `sdk_root` 时会自动探测 `LOCALAPPDATA\Android\Sdk`）
- BIOS 中开启虚拟化；`python avm.py host` 可确认加速是否可用

## 快速开始

```bash
python avm.py init                      # 生成 avm.json
python avm.py host                      # 查看硬件与预算
python avm.py plan --profile atd-min    # 查看该预设的规格与可开数量
python avm.py create avm01 --preset atd-min
python avm.py start avm01               # 冷启动；有快照时走 quickboot
python avm.py health                    # 探活（进程 / adb / 引导完成）
```

多开：

```bash
python avm.py up 6 --preset atd-min      # 并行创建并启动 avm01..avm06
python avm.py health
python avm.py down                       # 并行优雅停止全部运行中实例
python avm.py delete avm01 avm02 -y      # 批量删除（运行中的先强停）
```

按目标开数反推规格（不再是固定的「总量 6%」）：

```bash
python avm.py plan --count 8             # 均分预算后每台 8 开可用的 RAM/核数
```

克隆与日志跟踪：

```bash
python avm.py clone avm02 avm10 --fresh  # 不复制数据分区，首启由引擎重建
python avm.py logs avm10 -f              # 持续跟踪，Ctrl+C 退出
```

开启守护进程（推荐长期使用时启用）：

```bash
python avm.py daemon start --heartbeat 10 --auto-heal
python avm.py daemon status
python avm.py daemon stop
```

守护进程在跑时，状态变更类命令会自动路由给它串行执行；调试想绕过时加 `--local`。

开启 Web 控制台（浏览器里管理并批量操作）：

```bash
python avm.py web --port 8080
```

打开 <http://127.0.0.1:8080>。页面顶部是设备卡片：每张卡上半部分是**实时画面**（后台每 5 秒并发抓屏并缓存，页面只拉缓存帧，所以多开也不会把浏览器拖慢），下半部分是序号、状态、分辨率、内存、运行时长。点画面可新窗口看大图，停止的实例显示“未运行”占位。

下方是指令框。指令用中文写，解析走规则匹配，覆盖面：

| 指令示例 | 效果 |
| --- | --- |
| `1-10号设备打开 https://example.com` | 对 1-10 号执行 `am start -a VIEW -d <url>` |
| `给1-3号安装 D:\app\test.apk` | 对 1-3 号执行 `adb install -r` |
| `全部截图` | 对所有运行中实例截图，文件落在 `shots/` |
| `1号点击 540 1200` | 点击指定坐标 |
| `2号返回` / `全部回桌面` | 发送 BACK / HOME |
| `全部停止` / `启动` | 停止全部运行中 / 启动全部未运行 |

序号按实例名排序，从 1 开始。没写范围时，启动类默认挑未运行的实例，其余默认挑运行中的。指令解析不出来会直接提示支持的动作，不会误执行。

模拟器由 Web 进程托管，关闭控制台（Ctrl+C）会连带停止它们。注意：Web 服务目前没有登录认证，只监听 `127.0.0.1`，不要绑到对外地址。

## 命令一览

| 分类 | 命令 |
| --- | --- |
| 环境 | `init` `host` `plan` `images` `image-install` `install` |
| 实例 | `create` `delete`（支持多个）`list` `info` `clone --fresh` |
| 生命周期 | `start` `stop [--slim]` `restart` `up` `down` `wait` |
| 磁盘 | `slim <name...>` / `slim --all`（回收快照与缓存占用） |
| 观测 | `health` `events` `logs [-f]` `stats` `screenshot` |
| 快照 | `snapshot list/save/load/delete` |
| 设备 | `adb` `shell` `batch` `tap` `swipe` `text` `key` |
| 守护进程 | `daemon start/stop/status` |
| 网页 | `web [--host] [--port]`（浏览器管理 + 中文批量指令） |

常用参数：`--preset`、`--ram`、`--cores`、`--width/--height/--density`、`--gpu`、`--headless`、`--no-snapshot`、`--pin`、`--timeout`。

## 预设

| 预设 | 镜像 | 分辨率 | 规格 | 说明 |
| --- | --- | --- | --- | --- |
| `atd-min` | `aosp_atd` | 720x1600@320 | 2 核 / 3072 MB / 6 GB | 自动化与多开默认，headless + host GPU |
| `atd-2g` | `aosp_atd` | 720x1600@320 | 2 核 / 2048 MB / 3 GB | 更激进的内存档，单台稳态 RSS 约 2.46 GB |

`atd-min` 的取舍来自实测：`google_apis` → `aosp_atd` 后单实例内存下降约 75%、稳态 CPU 下降约 96%；headless 渲染由 SwiftShader 换成 host GPU 后启动时间缩短约 24%。

## 磁盘占用

单台 AVD 目录逻辑大小约 2.5 GB，但拆开看几乎没有浪费在 userdata 上：

| 文件 | 逻辑 | 实际占用 | 说明 |
| --- | --- | --- | --- |
| `userdata-qemu.img` | 3 GB（`disk.dataPartition.size`） | 6 MB | 稀疏基座，声明值不等于占用 |
| `userdata-qemu.img.qcow2` | 随使用增长 | 约 400 MB | 真实写入的增量层 |
| `snapshots/default_boot/ram.img` | 2048 MB | **2048 MB** | 按 `hw.ramSize` 预分配的 snapstorage |
| `cache.img` | 66 MB | 5 MB | 冷启动缓存，可重建 |

真正的浪费是 `ram.img`：实测 emulator 在启动后 3 秒内就按 `hw.ramSize` 把它预分配成实占文件，即使加了 `-no-snapshot` 也一样（内容全零，`Valid Data Length = 0`）。

`avm slim` 会对它做 NTFS 稀疏化（`fsutil sparse setflag` + `setzerodata`），逻辑大小不变、物理占用归零；之后 emulator 会复用这个稀疏文件而不再重新分配，冷启动耗时不变。一次处理后单台稳定在约 445 MB：

```bash
python avm.py slim --all --skip-running   # 批量回收（推荐）
python avm.py slim avm01                  # 单台
python avm.py stop avm01 --slim           # 停止后顺手回收
python avm.py slim avm01 --keep-snapshot  # 只清缓存，保留快速启动
python avm.py slim avm01 --purge          # 直接删快照目录
```

首次启动的新实例仍会预分配 2 GB，需要在该实例停止后执行一次 `slim` 才会收敛；预置稀疏占位文件无效，emulator 首次启动会重写它。

> `--keep-snapshot` 之外的模式都会把快速启动快照置零，依赖 quickboot 的场景请保留默认快照。userdata 也**不建议多实例共享**：emulator 的 `-read-only` 虽允许多实例挂同一 AVD，但不能保存快照且写入状态不落盘，并发写同一 userdata 镜像有损坏风险；需要批量一致环境请用 `clone --fresh`。

## 实测基线

| 场景 | 结果 |
| --- | --- |
| 单实例（atd-min, 720p） | 约 2.4 GB RSS，稳态 0.11 核，冷启动约 57 s |
| 单实例（google_apis, 1080p, 4C/4G） | 约 4.45 GB RSS，稳态 0.49 核，冷启动约 145 s |
| 快照恢复 | 约 10–13 s（冷启动的 1/5） |
| 13 开验证 | 13/13 就绪，稳态 CPU 23.1%，内存占用 49 GB，总 RSS 33.2 GB，adb 94–111 ms |
| 上限推算 | 约 17–18 开（受内存约束，显存约 59 MB/实例不构成瓶颈） |

CPU 绑核属于负优化（多开下启动时间 +41%、稳态 CPU +59%），因此默认关闭，仅在需要隔离抖动的少开场景使用 `--pin`。

## 架构

```
avm/
  cli.py        # argparse 命令树、守护进程路由、批量编排（按命令懒导入）
  daemon.py     # 常驻进程：JSON RPC、token 认证、单例锁、读/写通道、巡检与自愈
  instance.py   # 生命周期：端口编排、启动/停止、就绪判定、探活、对账
  store.py      # state.json 原子写入 + 跨进程锁
  locks.py      # Windows 字节区间文件锁
  avd.py        # 直接生成 AVD 目录与 config.ini、克隆、删除
  hostinfo.py   # 硬件探测与四维预算
  profiles.py   # 预设与规格解析、显存估算
  metrics.py    # 原生进程采样（CPU/RSS）+ nvidia-smi GPU 采样
  runtime.py    # 进程内共享标志与命令分类（路由判断不导入 daemon）
  events.py     # events.jsonl 事件流
  adb.py        # adb 封装、批量命令、常驻 shell 会话
  web.py        # 本地 HTTP 服务 + 中文指令解析 + 批量执行
  webui.html    # 单页控制台（原生 JS，无构建）
  sdk.py        # SDK 路径与镜像安装
  errors.py     # 错误类型与退出码
```

### 状态模型

`created → starting → running → (unhealthy) → stopped`，异常路径为 `crashed`（启动中进程消失）、`orphaned`（AVD 目录缺失）。所有状态写入都经过 `store`，跨进程由 `state.lock` 串行化。

### 守护进程协议

127.0.0.1 上的单行 JSON，端口与随机 token 由系统/启动时生成并写入 `.avm/avd/daemon.json`：

```json
{"op": "ping"}
{"op": "shutdown"}
{"op": "call", "argv": ["start", "avm01"], "timeout": 600}
```

- 单例：`.avm/avd/daemon.lock` 在进程生命周期内持有，重复启动直接拒绝。
- 本地认证：启动时生成 32 位随机 token 写入 `daemon.json`，客户端每次请求必须携带；缺失或错误直接返回 403 并记 `auth_reject` 事件，避免本机其他进程误操作。
- 读通道：`health` / `list` / `info` / `events` / `stats` / `logs` / `plan` / `host` 不与长任务互斥。
- 写通道：按优先级排队（`stop`/`delete`/`restart`/`snapshot`/`clone` 高于 `start`/`create`/`up`/`down`，自愈最低），排队默认 600 s 超时。
- 巡检：复用每实例常驻的 adb shell 会话（不再每轮 spawn 一次 adb），已就绪实例退避到 `max(interval, 30)s`，未就绪仍按 interval 探查；结果一次性批量回写状态。
- 自愈：巡检发现不可恢复实例时重启，重启前二次校验 pid 与状态，避免误杀人工刚重启的实例。

## 测试

```bash
python -m unittest discover -s tests     # 纯逻辑单测：写通道优先级/超时、预算、规格推算、批量回写、快照失败识别
```

## 目录结构

```
avm.json            # 配置（sdk_root、预设默认值、资源预留）
avm.py              # 入口
tests/              # 纯逻辑单测（unittest）
.avm/avd/           # AVD 文件、state.json、锁、日志（不入库）
shots/              # 截图输出（不入库）
```

## 已知限制

- 仅支持 Windows（依赖 `msvcrt` 文件锁与 `taskkill`）。
- 快照与 AVD 身份/版本强绑定，无法跨实例复制复用，克隆实例仍需冷启动。
- `--pin` 绑核仅影响模拟器主进程，其子进程继承亲和性但不做单独调度。
- 守护进程被强杀后，其巡检与自愈能力随之失效；实例进程本身不受影响，重新启动守护进程会自动接管。