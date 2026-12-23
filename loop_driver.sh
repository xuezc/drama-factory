#!/bin/bash
# 外层守望循环：宏观计数盘上视频切片，未凑齐就反复调 rotate_video.py 补跑。
# rotate_video.py 崩溃退出后由本循环自动重启，实现断点续跑（见 README「多 Key 控频」）。
#
# 用法：
#   bash loop_driver.sh <project_id> <总镜数> [最大轮数]
# 示例：
#   nohup bash loop_driver.sh 3 24 >> output_driver_p3.log 2>&1 &
#
# 提示：
#   - 若所在网络需要代理访问 Agnes 接口，请先 export http_proxy / https_proxy；
#     并保持 NO_PROXY 为空（切勿设为 *，否则 DNS 劫持会导致 SSL 握手失败）。
#   - 重启前建议先按命令行查杀上一轮遗留进程（见 README「僵尸进程防范」）。

PID=${1:?用法: bash loop_driver.sh <project_id> <总镜数> [最大轮数]}
TOTAL=${2:?缺少总镜数}
ROUNDS=${3:-80}

for i in $(seq 1 "$ROUNDS"); do
  n=$(ls "projects/$PID/video/"sb_*.mp4 2>/dev/null | wc -l)
  echo "==== 循环第 $i 轮，盘上 $n/$TOTAL ===="
  if [ "$n" -ge "$TOTAL" ]; then
    echo "==== 分镜已凑齐，进入/等待渲染收尾 ===="
    break
  fi
  python rotate_video.py --project_id "$PID"
  sleep 15
done
echo "==== loop 结束 ===="
