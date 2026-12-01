# -*- coding: utf-8 -*-
"""小说写作框架入口。

用法:
    python run.py
然后在浏览器打开 http://127.0.0.1:8765
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.server import main  # noqa: E402

if __name__ == "__main__":
    main()
