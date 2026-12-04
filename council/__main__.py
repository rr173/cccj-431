"""本地启动：python3 -m council [--host 127.0.0.1] [--port 8000] [--db data/council.db]"""
from __future__ import annotations

import argparse
import os

from .app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="居民议事会表决后端（JSON HTTP，零依赖）")
    parser.add_argument("--host", default=os.environ.get("COUNCIL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("COUNCIL_PORT", "8000")))
    parser.add_argument(
        "--db",
        default=os.environ.get("COUNCIL_DB", os.path.join("data", "council.db")),
    )
    args = parser.parse_args()

    db_dir = os.path.dirname(os.path.abspath(args.db))
    os.makedirs(db_dir, exist_ok=True)

    server_cls, handler, _conn = create_app(args.db)
    server = server_cls((args.host, args.port), handler)
    print(f"居民议事会服务已启动: http://{args.host}:{args.port}  (db={args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
        server.shutdown()


if __name__ == "__main__":
    main()
