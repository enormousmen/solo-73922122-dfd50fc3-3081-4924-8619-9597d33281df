# 无线接入点雷达避让演练（DFS CAC 模拟）

基于 FastAPI 的 DFS（Dynamic Frequency Selection）雷达避让演练服务。三个信道中起初有
一个信道在发包，另有一台接收机对备用信道做预检（CAC，Channel Availability Check），
一次只听一个信道；按**逻辑秒**提交雷达告警与编号帧，引擎逐秒推进并返回每帧的发送信道
或停发原因、停发区间和各信道侦听时长。`/simulation/batch` 还可选**终端重连模式**：
提交终端编号、逐秒扫描信道与每帧目的终端，返回各终端的关联时刻、信道与逐帧收取结果。

## 一、规则与时间语义

所有时间都是离散的逻辑秒（整数），时间区间统一采用**半开区间 `[start, end)`**。

1. **同秒处理顺序**：雷达告警 → 侦听（CAC）→ 信道/停发决策 → 帧交付。
2. **雷达告警**：信道被封禁 10 秒，即在 `[t, t+10)` 内不可用；封禁期内再次告警不重置窗口。
   同时作废该信道上**正在进行的侦听**和**已取得但尚未使用的合格资格**。
3. **侦听通过条件**：备用信道必须在**未封禁**状态下被**连续**听满 3 秒。换听别的信道、
   听已封禁信道、该信道被封都会清零连续计数；接收机一秒最多听一个信道。
4. **切入窗口**：侦听通过后 8 秒内可切入（资格窗口 `[通过秒, 通过秒+8)`）；
   正在承载业务的信道不设资格过期，一旦切走，再切回需要重新侦听。
5. **切换与停发**：当前信道被封禁时，立即切换到编号最小的合格信道；没有合格信道则停发；
   停发期间某信道一通过侦听，当秒即恢复发送。
6. **输入校验**：逻辑秒必须从首个提交值开始连续递增，信道编号必须合法，非法请求返回 `400`。

默认参数（可在 reset/batch 时覆盖）：信道 `[1, 2, 3]`、起始信道 `1`、
封禁 10 秒、侦听 3 秒、资格窗口 8 秒。

### 终端重连模式（`/simulation/batch` 可选）

批量请求携带 `terminals`（终端编号列表）即启用终端重连模式，引擎本体行为不变，
在其逐秒结果之上叠加一层终端状态机：

1. **起始状态**：终端起初全部关联在接入点的起始信道。
2. **失效**：接入点停发或换频（业务信道相对上一秒变化）时，所有旧关联与
   发现记录**立即失效**（事件 `TERMINAL_ASSOC_LOST` / `TERMINAL_DISCOVERY_LOST`，
   原因 `AP_TX_STOPPED` / `AP_CHANNEL_CHANGED`）。
3. **信标**：接入点只在可发包的**偶数秒**发送信标。
4. **扫描发现**：未关联终端每秒最多扫一个信道（逐秒 `scans` 安排：
   终端编号 -> 信道）；扫到接入点信道且当秒有信标 -> 发现接入点，
   成为候选（驻留等候关联，事件 `TERMINAL_DISCOVERED`）。
5. **离开**：候选终端须继续被安排扫描接入点信道才保持候选；没安排扫描
   （`NO_SCAN_SCHEDULED`）或改扫别的信道（`SCANNED_OTHER_CHANNEL`）均视为离开，
   发现记录立即失效，之后须重新发现。
6. **关联**：每秒若有候选则关联**一台**，按终端编号字典序选取（分配可复现，
   与是否信标秒无关）；当秒关联成功当秒即可收帧（事件 `TERMINAL_ASSOCIATED`）；
   关联后留在接入点信道，直到再次失联。
7. **收帧**：每帧须带目的终端 `dest`；帧已发出且目的终端当秒已关联 ->
   `received=true`，否则 `received=false` 并给出 `not_received_reason`
   （停发原因或 `DEST_NOT_ASSOCIATED`，附 `dest_status`）。

终端编号在模式内统一归一化为字符串（如 `[2, 10]` 按 `"10" < "2"` 字典序关联）。
未启用该模式时，`scans`/`dest` 字段被忽略，响应结构与旧版完全一致。

## 二、目录结构

```
.
├── app/
│   ├── engine.py          # 纯逻辑模拟引擎（无框架依赖，便于单测）
│   ├── terminals.py       # 终端重连模拟层（发现/候选/关联状态机）
│   └── main.py            # FastAPI 路由、Pydantic 模型、异常映射
├── tests/
│   ├── test_engine.py     # 引擎规则单测（含同秒场景）
│   ├── test_api.py        # 接口测试（TestClient）
│   └── test_terminals.py  # 终端重连模式测试（争用/失效/校验）
├── scripts/demo.py        # 端到端演示脚本（httpx）
├── examples/api-examples.sh   # curl 调用示例
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── pytest.ini
```

## 三、Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000，交互式文档：
#   Swagger UI  http://127.0.0.1:8000/docs
#   ReDoc       http://127.0.0.1:8000/redoc
```

容器自带 healthcheck（`/health`）。停止：`docker compose down`。

本地无 Docker 时的等价启动方式：

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
python3 scripts/demo.py          # 端到端演示
python3 -m pytest -q             # 全部测试
```

## 四、API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/simulation/reset` | 重置演练，可携带新配置 |
| POST | `/simulation/ticks` | 提交一个逻辑秒的告警、编号帧和可选侦听信道 |
| GET | `/simulation/state` | 查询停发区间、在途停发区间、各信道累计侦听时长与当前状态 |
| POST | `/simulation/batch` | 独立引擎一次跑完多秒，返回逐秒结果与汇总；携带 `terminals` 启用终端重连模式 |

### 请求体（`/simulation/ticks`）

```json
{
  "t": 3,
  "radar_channels": [1],
  "frames": [{"frame_id": 103, "payload": "可选"}],
  "listen_channel": 2
}
```

`listen_channel` 不传时引擎自动选择：未封禁、未合格的备用信道中编号最小者；
若备用信道均已合格，则返回跳过事件（不重复 CAC），资格 8 秒过期后会自动重新侦听。

### 请求体（`/simulation/batch` 终端重连模式）

```json
{
  "terminals": ["T1", "T2"],
  "ticks": [
    {"t": 1, "radar_channels": [1], "frames": [{"frame_id": 3, "dest": "T1"}]},
    {"t": 2, "scans": {"T1": 2, "T2": 2}, "frames": [{"frame_id": 4, "dest": "T1"}]}
  ]
}
```

- `terminals`：终端编号列表（字符串或整型，模式内归一化为字符串）；提供即启用。
- `scans`：每个 tick 可选，本秒各未关联终端扫描的信道（每台每秒最多一个）；
  未安排的候选终端视为离开。
- `dest`：终端模式下每帧必填的目的终端编号；未知终端/缺 `dest`/非法扫描信道
  均返回 `400`。

### 响应关键字段

- `frame_results[]`：每帧的 `frame_id`、`channel`（停发时为 `null`）、
  `transmitted` 与 `stop_reason`（`CURRENT_BANNED_NO_QUALIFIED_CHANNEL` /
  `STILL_NO_QUALIFIED_CHANNEL`）。终端模式下补充 `dest`、`received`，
  未收时附 `not_received_reason`（停发原因或 `DEST_NOT_ASSOCIATED`）与
  `dest_status`。
- `events[]`：按发生顺序记录的事件（`RADAR_BAN`、`LISTEN_PROGRESS`、
  `LISTEN_QUALIFIED`、`LISTEN_RESET`、`CHANNEL_SWITCH`、`TX_STOPPED`、`TX_RESUMED` 等）。
- `terminal_events[]`（仅终端模式）：`TERMINAL_DISCOVERED`、`TERMINAL_ASSOCIATED`、
  `TERMINAL_ASSOC_LOST`、`TERMINAL_DISCOVERY_LOST`。
- `terminals`（仅终端模式）：tick 内为各终端当秒状态（`status`/`channel`/
  `associated_at`/`discovered_at`/`scan_channel`）；summary 内为各终端的
  关联时刻与信道历史（`associations`，含 `lost_at`/`lost_reason`）、
  当前状态与收帧统计（`frames_received`/`frames_missed`）。
- `stop_intervals`：已结束的停发区间 `[start, end)`；`open_stop_interval`：在途区间。
- `listen_seconds_by_channel`：每个信道累计被侦听的秒数（含未通过的尝试）。
- `state`：封禁剩余秒数、资格窗口及剩余秒数、在途侦听连续计数。

### curl 示例

```bash
BASE=http://127.0.0.1:8000

# t=0..2 自动连续侦听信道 2，t=2 通过
for t in 0 1 2; do
  curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
    -d "{\"t\":$t,\"frames\":[{\"frame_id\":$((100+t))}]}"
done

# t=3 信道 1 雷达告警，同秒封禁并切换到已合格的信道 2
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
  -d '{"t":3,"radar_channels":[1],"frames":[{"frame_id":103}]}'

# 同秒告警与检查通过：t=2 对信道 2 的第 3 秒侦听被同秒雷达告警作废
curl -s -X POST $BASE/simulation/reset -H 'Content-Type: application/json' -d '{}'
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' -d '{"t":0,"listen_channel":2}'
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' -d '{"t":1,"listen_channel":2}'
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
  -d '{"t":2,"radar_channels":[2],"listen_channel":2}'
```

更多示例见 `examples/api-examples.sh`，一键演示见 `scripts/demo.py`。

## 五、实现要点

- 引擎与 Web 框架解耦：`app/engine.py` 是纯 Python 状态机，FastAPI 只负责序列化、
  线程锁与 `EngineError → HTTP 400` 映射；`/simulation/batch` 使用独立引擎，
  不污染逐秒接口的状态。
- 同秒优先级由 `tick()` 内固定的步骤顺序保证（告警 → 资格过期清理 → 侦听 → 决策），
  事件数组保留真实发生顺序，可直接用于断言和审计。
- 封禁/资格窗口均以“解除/失效的逻辑秒”为右界存储，用 `at < boundary` 判定，
  避免闭区间差一错误。
- 停发区间在信道决策步骤内开启与闭合，`stop_reason` 按“停发起点是否等于当前秒”
  区分“本秒刚停发”和“持续停发”。
- 帧对象只要求 `frame_id`；停发帧返回 `channel=null` 与原因，不做排队补发。
- 终端重连层（`app/terminals.py`）与引擎解耦：只消费引擎逐秒输出
  （业务信道、停发原因），用“业务信道相对上一秒是否变化”判定停发/换频失效，
  因此旧批量请求的行为与响应结构完全不受影响；终端事件挂在 tick 结果的
  独立键 `terminal_events` 上，与引擎事件互不干扰。

## 六、实测结果（本环境实际运行）

环境无 Docker 守护进程，因此使用本地 uvicorn + pytest 实测，容器配置已随交付提供。

### 1. 单元/接口测试：33 项全部通过

```
$ python3 -m pytest -q
.................................                                      [100%]
33 passed, 1 warning in 1.15s
```

覆盖：初始发包、封禁切换、无合格信道停发、停发后恢复、停发区间记账、
同秒告警优先、资格 8 秒过期、换侦听目标清零、封禁期重复告警不重置窗口、
非法信道/跳秒 400、自定义时长、batch 汇总；终端重连模式的起始关联、
停发/换频失效、两台终端争用关联、分配可复现、发现记录等待中失效
（未安排扫描/改扫他信道）、奇数秒无信标、旧批量请求结构不变、
终端模式输入校验（重复编号/未知终端/非法信道/缺 dest/未知 dest）。

### 2. 同秒场景实测（真实 HTTP 请求）

**情形 A：同秒雷达告警作废正在做的检查（第 3 秒）**

```
t=2 事件顺序: ['RADAR_BAN', 'LISTEN_RESET', 'LISTEN_ABORT_TARGET_BANNED']
t=2 在途侦听: None | 合格表: []
封禁信息: {'2': {'banned_until': 12, 'remaining_seconds': 10}}
t=3 事件: ['LISTEN_ABORT_TARGET_BANNED'] | 信道2累计侦听: 2   # 封禁期侦听不计数
t=14 事件: ['LISTEN_RESET', 'LISTEN_QUALIFIED']               # t=12 起重新听满 3 秒
t=14 资格: {'qualified_at': 14, 'qualified_until': 22, 'remaining_seconds': 8}
```

**情形 B：同秒备用信道通过 + 当前信道封禁 → 当秒切换，帧不中断**

```
t=2 事件顺序: ['RADAR_BAN', 'LISTEN_QUALIFIED', 'CHANNEL_SWITCH']
帧结果: [{'frame_id': 2, 't': 2, 'channel': 2, 'transmitted': True}]
停发区间: []
```

### 3. 停发/恢复全链路（batch 实测）

| 逻辑秒 | 侦听信道 | 业务信道 | 帧是否发出 | 关键事件 |
| --- | --- | --- | --- | --- |
| 0 | 2 | 1 | 是 | LISTEN_PROGRESS |
| 1 | 2 | 1 | 是 | LISTEN_PROGRESS |
| 2 | 2 | 1 | 是 | LISTEN_QUALIFIED |
| 3 | 3 | 2 | 是 | RADAR_BAN → CHANNEL_SWITCH |
| 4 | 3 | 停发 | **否** | RADAR_BAN → TX_STOPPED |
| 5 | 3 | 3 | 是 | LISTEN_QUALIFIED → TX_RESUMED |
| 6 | — | 3 | 是 | — |

汇总：停发区间 `[4, 6)` 共 2 秒（帧 5 被 hold），各信道侦听累计
`{1: 0, 2: 3, 3: 3}`。注意 t=3 切换后接收机已自动开始预听信道 3，
因此 t=4 停发时连续侦听不中断，t=5 即恢复——符合“连续听满 3 秒”的规则。

### 4. 8 秒资格窗口实测

信道 2 在 t=2 取得资格（窗口 `[2,10)`）：t=9 查询仍合格（剩余 1 秒），
t=10 资格过期并产生 `LISTEN_RESET(QUALIFICATION_EXPIRED)`，自动重新开始侦听。

### 5. 错误处理实测

```
跳秒提交 -> 400 {'error': '逻辑秒必须连续递增提交：期望 t=3，收到 t=99'}
非法信道 -> 400 {'error': 'radar_channels=9 非法，可选信道: [1, 2, 3]'}
缺目的终端 -> 400 {"error": "终端重连模式下每帧必须给出目的终端 dest"}
```

### 6. 终端重连模式实测（真实 HTTP 请求）

**两台终端争用关联机会**（`examples/api-examples.sh` 例 8）：

```
t=0 ap_ch=1  终端={T1: associated, T2: associated}            # 起始均关联，帧 1/2 收到
t=1 ap_ch=无 事件: TERMINAL_ASSOC_LOST(T1/T2, AP_TX_STOPPED)   # 停发，旧关联立即失效
   帧3 -> T1: transmitted=False, not_received=CURRENT_BANNED_NO_QUALIFIED_CHANNEL
t=2 ap_ch=2  事件: TERMINAL_DISCOVERED(T1), TERMINAL_DISCOVERED(T2), TERMINAL_ASSOCIATED(T1)
   帧4 -> T1: received=True        # 当秒关联当秒收帧
   帧5 -> T2: received=False, DEST_NOT_ASSOCIATED (dest_status=candidate)  # 争用失败，驻留等候
t=3 ap_ch=2  事件: TERMINAL_ASSOCIATED(T2)                     # 继续扫信道 2，本秒关联
   帧6 -> T2: received=True
t=4 ap_ch=2  帧7/8: 均 received=True
汇总: T1 关联时刻 [0(信道1,失效于1), 2(信道2)]；T2 [0(信道1,失效于1), 3(信道2)]
```

**发现记录在等待中失效**（例 9：t=3 不安排 T2 扫描）：

```
t=2  T2 TERMINAL_DISCOVERED（候选，驻留信道 2）
t=3  T2 TERMINAL_DISCOVERY_LOST reason=NO_SCAN_SCHEDULED discovered_at=2  # 没安排扫描 -> 离开
     帧3 -> T2: received=False, DEST_NOT_ASSOCIATED (dest_status=unassociated)
t=4  T2 TERMINAL_DISCOVERED -> TERMINAL_ASSOCIATED（重新发现后当秒关联）
     帧4 -> T2: received=True
```

**旧批量请求**：不带 `terminals` 时逐秒结果无 `terminals`/`terminal_events`，
帧结果无 `dest`/`received`，summary 键集合与旧版一致（实测确认）。

## 七、余项与边界说明

1. 本环境没有 Docker 守护进程，`Dockerfile`/`docker-compose.yml` 仅做了 YAML 与
   Python 语法校验，未执行实际构建；在有 Docker 的机器上 `docker compose up --build` 即可。
   本次改动同样以本地 uvicorn + pytest 实测（见第六节）。
2. 服务为单进程内存状态机，重启即丢失演练进度；未做多实例共享状态与持久化。
3. 帧在停发期间只返回 hold 结果与原因，不排队、不补发；如需补发可在响应基础上扩展。
4. 自动侦听策略是确定性的“编号最小优先”，便于复现；也可每秒显式传 `listen_channel` 完全接管。
5. 逻辑秒由调用方驱动（演练/仿真口径），服务不挂墙钟；同一秒内的事件顺序由引擎固定，
   不依赖请求内字段排列。
6. 终端重连模式仅挂在 `/simulation/batch`（`/simulation/ticks` 不涉及终端）；
   未启用时 `scans`/`dest` 被忽略，响应结构与旧版一致。
7. 终端关联分配策略为确定性的“每秒一台、编号字典序优先”（整型编号按字符串序，
   如 `"10" < "2"`）；如需按发现先后或优先级分配，可在 `app/terminals.py` 中替换排序键。
8. 候选终端必须每秒都被安排扫描接入点信道才能保持候选（包括无信标的奇数秒）；
   关联成功的终端不再消耗扫描安排。
9. 终端模式未建模信号强度/丢包概率：帧发出且目的终端已关联即视为收到。
