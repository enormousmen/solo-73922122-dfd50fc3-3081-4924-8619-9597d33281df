# 雷达避让演练 API 调用示例（服务启动后直接执行）

BASE=http://127.0.0.1:8000

## 1. 健康检查
curl -s $BASE/health

## 2. 重置演练（默认三信道 1/2/3，起始在信道 1 发包）
curl -s -X POST $BASE/simulation/reset \
  -H 'Content-Type: application/json' -d '{}'

## 3. t=0/1/2：发送编号帧，接收机自动连续侦听信道 2
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
  -d '{"t":0,"frames":[{"frame_id":100}]}'
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
  -d '{"t":1,"frames":[{"frame_id":101}]}'
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
  -d '{"t":2,"frames":[{"frame_id":102}]}'

## 4. t=3：信道 1 雷达告警，同秒封禁并切换到已合格的信道 2
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
  -d '{"t":3,"radar_channels":[1],"frames":[{"frame_id":103}]}'

## 5. 同秒告警与检查通过（先重置；t=2 对信道 2 的第 3 秒侦听被同秒告警作废）
curl -s -X POST $BASE/simulation/reset -H 'Content-Type: application/json' -d '{}'
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
  -d '{"t":0,"listen_channel":2}'
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
  -d '{"t":1,"listen_channel":2}'
curl -s -X POST $BASE/simulation/ticks -H 'Content-Type: application/json' \
  -d '{"t":2,"radar_channels":[2],"listen_channel":2}'

## 6. 无合格信道 -> 停发，听满 3 秒后恢复（batch 一次跑完）
curl -s -X POST $BASE/simulation/batch -H 'Content-Type: application/json' -d '{
  "ticks": [
    {"t":0,"radar_channels":[1],"frames":[{"frame_id":1}]},
    {"t":1,"frames":[{"frame_id":2}]},
    {"t":2,"frames":[{"frame_id":3}]},
    {"t":3,"frames":[{"frame_id":4}]}
  ]
}'

## 7. 查询停发区间与各信道累计侦听时长
curl -s $BASE/simulation/state
