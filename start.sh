#!/bin/bash
# 容器啟動腳本 (Railway / 任何 Docker 平台)
#
# 交易程式放在「前景」：它一旦當掉，容器就會結束，平台的重啟機制會把它拉起來。
# (過去交易程式在背景、Streamlit 在前景，交易程式死掉時容器仍顯示正常，沒人會發現。)

echo "🗄️ [start.sh] Ensuring database tables exist..."
python init_db.py || echo "⚠️ [start.sh] init_db.py failed, continuing anyway"

echo "🚀 [start.sh] Starting Streamlit dashboard in background (port ${PORT:-8080})..."
streamlit run app.py --server.port "${PORT:-8080}" --server.address 0.0.0.0 \
    --server.headless true --server.enableCORS false &

echo "🚀 [start.sh] Starting trading engine in foreground..."
exec python -u src/main.py
