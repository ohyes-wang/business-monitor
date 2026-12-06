from __future__ import annotations

import os
import sys

import uvicorn
from yaml import YAMLError


def _ensure_std_streams() -> None:
    """PyInstaller --noconsole 模式下 stdout/stderr 可能为 None，补充安全重定向避免日志库报错。"""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main() -> None:
    _ensure_std_streams()
    try:
        # ASGI 应用在导入时读取运行配置。
        from backend.main import app
    except (OSError, ValueError, TypeError, AttributeError, YAMLError):
        print("无法加载后端配置，请检查 YAML 格式、端口和 server.host（建议使用 127.0.0.1）。", file=sys.stderr)
        raise SystemExit(2) from None
    cfg = app.state.config
    log_level = os.environ.get("MONITOR_LOG_LEVEL", "warning")
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level=log_level, log_config=None)


if __name__ == "__main__":
    if sys.platform == "win32":
        import multiprocessing

        multiprocessing.freeze_support()
    main()
