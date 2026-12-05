from __future__ import annotations

import os
import sys

import uvicorn

from backend.core.config import load_app_config
from backend.main import create_app


def _ensure_std_streams() -> None:
    """PyInstaller --noconsole 模式下 stdout/stderr 可能为 None，补充安全重定向避免日志库报错。"""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main() -> None:
    _ensure_std_streams()
    cfg = load_app_config()
    app = create_app(config=cfg)
    log_level = os.environ.get("MONITOR_LOG_LEVEL", "warning")
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level=log_level, log_config=None)


if __name__ == "__main__":
    if sys.platform == "win32":
        import multiprocessing

        multiprocessing.freeze_support()
    main()
