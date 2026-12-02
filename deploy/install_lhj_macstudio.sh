#!/bin/bash
# 在 Mac Studio 上装「李汉军机械确认播报」的 launchd 任务（可重复执行）。
# 前提：已 git pull 本仓库、deploy/install_macstudio.sh 已跑过（.venv、~/.config/telegram、OpenD 都在）。
# 本脚本只装一个任务；不动别的任务；不改 chat_id（播报只发群行）。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OLD="/Users/vock/Codes/tiger-review"
AGENTS="$HOME/Library/LaunchAgents"
NAME="com.vock.lhj-quant-alerts"
mkdir -p "$AGENTS" "$HOME/Library/Logs/tiger-review" "$ROOT/data/raw"
sed -e "s#$OLD#$ROOT#g" -e "s#/Users/vock/Library#$HOME/Library#g" "$ROOT/deploy/launchd/$NAME.plist" > "$AGENTS/$NAME.plist"
echo "人工名单：不会自动复制示例。要加个股/期货时，把 deploy/lhj_watchlist.example.json 复制成 data/lhj_watchlist.json，由人把 enabled 改成 true（默认只跟作战卡里带方向的非指数个股）"
echo "上线前先影子运行：先只跑 --dry-run（打印不发群），和人工对账满 20 个交易日再放开发群"
launchctl bootout "gui/$(id -u)/$NAME" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$AGENTS/$NAME.plist"
echo "已装：$NAME"
echo "时区：$(date +%Z)（必须是 EDT/EST）"
if nc -z -w 2 127.0.0.1 11111 2>/dev/null; then echo "富途 OpenD：在跑"; else echo "富途 OpenD：没在跑（个股会退回 Yahoo 免费线，延迟且可能被限流）"; fi
echo "试跑（只打印）：$ROOT/.venv/bin/python -m tiger_review lhj-alerts --dry-run --once"
echo "回放某天：$ROOT/.venv/bin/python -m tiger_review lhj-alerts --replay 2026-11-24"
echo "当前是影子模式（plist 带 --dry-run，只写日志不发群）；river 点头后删掉 plist 里的 --dry-run 再重跑本脚本才会发群"
