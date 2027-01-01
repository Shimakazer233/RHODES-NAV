"""PyInstaller entrypoint for RHODES NAV and its out-of-tree updater."""

from __future__ import annotations

import multiprocessing
from pathlib import Path
import sys
import traceback


def _run() -> int:
    multiprocessing.freeze_support()
    # Ensure src/ is importable when run un-frozen during testing
    if not getattr(sys, "frozen", False):
        src_dir = Path(__file__).resolve().parents[1] / "src"
        if str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))

    if getattr(sys, "frozen", False) and Path(sys.executable).name.casefold() == "rhodes_updater.exe":
        from ets2_greenlight.update_install import helper
        return helper(sys.argv[1:])

    from ets2_greenlight.cli import main

    return main()


if __name__ == "__main__":
    try:
        raise SystemExit(_run())
    except SystemExit:
        raise
    except Exception:
        tb = traceback.format_exc()
        try:
            from ets2_greenlight.diagnostics import sanitize_text

            tb_safe = sanitize_text(tb)
        except Exception:
            tb_safe = "Startup failure (diagnostics unavailable)"
        try:
            app_root = (
                Path(sys.executable).resolve().parent
                if getattr(sys, "frozen", False)
                else Path(__file__).resolve().parents[1]
            )
            log_dir = app_root / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            err_file = log_dir / "startup_error.log"
            err_file.write_text(tb_safe, encoding="utf-8")
        except Exception:
            err_file = None
        if "--update-health" in sys.argv:
            raise SystemExit(1)
        try:
            import tkinter as tk
            from tkinter import messagebox

            r = tk.Tk()
            r.withdraw()
            msg = f"RHODES NAV 启动时发生意外错误。\n\n错误日志：{err_file.name if err_file else '无'}\n\n{tb_safe[-600:]}"
            messagebox.showerror("RHODES NAV 启动异常", msg)
            r.destroy()
        except Exception:
            pass
        raise SystemExit(1)
