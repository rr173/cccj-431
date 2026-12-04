#!/usr/bin/env python3
"""显式路径启动器：可在隔离模式下运行，不依赖当前目录的模块搜索。

    python3 -I run_server.py --port 8000 --db data/council.db
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from council.__main__ import main  # noqa: E402

if __name__ == "__main__":
    # 重新解析参数（__main__.main 自带 argparse）
    sys.argv[0] = "run_server.py"
    main()
