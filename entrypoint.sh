#!/bin/bash
set -e
# @input: /app/main_config.toml, /app/requirements.txt, /etc/redis/redis.conf
# @output: 启动容器内 Redis，并运行 /app/main.py
# @position: Docker 容器入口脚本（依赖校验 -> 启动 Redis -> 启动主程序）
# @auto-doc: Update header and related docs when startup flow changes

# 【关键修复】依赖已在镜像构建阶段预装；此处仅做兜底，仅在关键依赖确实缺失时才补装，
# 避免 ARM 每次启动都编译 psutil 导致反复重启。
if ! python3 -c "import psutil, fastapi, uvicorn, apscheduler, loguru" 2>/dev/null; then
  echo "检测到运行依赖缺失，尝试补装..."
  pip config set global.index-url https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple
  pip config set global.trusted-host mirrors.tuna.tsinghua.edu.cn
  pip install -r /app/requirements.txt
fi

cd /app
echo "启动 Python 运行环境...请确保 /app/main_config.toml 已按当前部署环境填写"

# 启动系统Redis服务（使用持久化目录）
echo "启动系统Redis服务..."
redis-server /etc/redis/redis.conf --daemonize yes --dir /data/redis

# 等待系统Redis服务启动
echo "等待系统Redis服务可用..."
sleep 2

echo "启动AllBot主应用..."
exec python3 ./main.py
