#!/usr/bin/env python3
"""启动电子价签后台服务。

用法：
    python3 run.py [--db esl.db] [--host 127.0.0.1] [--port 8080]

- 事件日志持久化在 --db 指定的 SQLite 文件中，重启后自动重放恢复。
- 浏览器打开 http://host:port/ 可见演示前端（确定性模拟终端 + 逻辑时钟）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from esl_service.api import make_server          # noqa: E402
from esl_service.domain import ESLService        # noqa: E402
from esl_service.store import EventStore         # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="电子价签跨门店调拨后台服务")
    parser.add_argument("--db", default="esl.db", help="SQLite 事件日志文件（默认 esl.db）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    store = EventStore(args.db)
    service = ESLService(store, node_id="hq")
    server = make_server(service, host=args.host, port=args.port)
    print(f"事件日志: {args.db}（已重放 {len(store.load_all())} 条事件）")
    print(f"服务地址: http://{args.host}:{args.port}/  （Ctrl+C 停止）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
