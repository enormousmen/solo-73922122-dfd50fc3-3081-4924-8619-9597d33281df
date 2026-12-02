# 无线接入点雷达避让演练（DFS CAC 模拟）

基于 FastAPI 的 DFS（Dynamic Frequency Selection）雷达避让演练服务。三个信道中起初有
一个信道在发包，另有一台接收机对备用信道做预检（CAC，Channel Availability Check），
一次只听一个信道；按**逻辑秒**提交雷达告警与编号帧，引擎逐秒推进并返回每帧的发送信道
或停发原因、停发区间和各信道侦听时长。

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

## 二、目录结构

```
.
├── app/
│   ├── engine.py          # 纯逻辑模拟引擎（无框架依赖，便于单测）
│   └── main.py            # FastAPI 路由、Pydantic 模型、异常映射
├── tests/
│   ├── test_engine.py     # 引擎规则单测（含同秒场景）
│   └── test_api.py        # 接口测试（TestClient）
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
| POST | `/simulation/batch` | 独立引擎一次跑完多秒，返回逐秒结果与汇总 |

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

### 响应关键字段

- `frame_results[]`：每帧的 `frame_id`、`channel`（停发时为 `null`）、
  `transmitted` 与 `stop_reason`（`CURRENT_BANNED_NO_QUALIFIED_CHANNEL` /
  `STILL_NO_QUALIFIED_CHANNEL`）。
- `events[]`：按发生顺序记录的事件（`RADAR_BAN`、`LISTEN_PROGRESS`、
  `LISTEN_QUALIFIED`、`LISTEN_RESET`、`CHANNEL_SWITCH`、`TX_STOPPED`、`TX_RESUMED` 等）。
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

## 六、实测结果（本环境实际运行）

环境无 Docker 守护进程，因此使用本地 uvicorn + pytest 实测，容器配置已随交付提供。

### 1. 单元/接口测试：18 项全部通过

```
$ python3 -m pytest -q
..................                                                       [100%]
18 passed, 1 warning in 0.97s
```

覆盖：初始发包、封禁切换、无合格信道停发、停发后恢复、停发区间记账、
同秒告警优先、资格 8 秒过期、换侦听目标清零、封禁期重复告警不重置窗口、
非法信道/跳秒 400、自定义时长、batch 汇总。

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
```

## 七、余项与边界说明

1. 本环境没有 Docker 守护进程，`Dockerfile`/`docker-compose.yml` 仅做了 YAML 与
   Python 语法校验，未执行实际构建；在有 Docker 的机器上 `docker compose up --build` 即可。
2. 服务为单进程内存状态机，重启即丢失演练进度；未做多实例共享状态与持久化。
3. 帧在停发期间只返回 hold 结果与原因，不排队、不补发；如需补发可在响应基础上扩展。
4. 自动侦听策略是确定性的“编号最小优先”，便于复现；也可每秒显式传 `listen_channel` 完全接管。
5. 逻辑秒由调用方驱动（演练/仿真口径），服务不挂墙钟；同一秒内的事件顺序由引擎固定，
   不依赖请求内字段排列。
