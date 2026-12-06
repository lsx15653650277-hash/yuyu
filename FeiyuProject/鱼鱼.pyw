from pathlib import Path
import os, runpy, sys
root = Path(__file__).resolve().parent
os.environ["FEIYU_HOME"] = str(root.parent)
os.environ["FEIYU_PROJECT"] = str(root)
sys.path.insert(0, str(root))
from feiyu.integration import prepare_environment
prepare_environment()
try:
    runpy.run_module("feiyu.gui", run_name="__main__")
except Exception:
    import traceback
    from tkinter import messagebox
    log = root / "logs" / "startup-error.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(traceback.format_exc(), "utf-8")
    messagebox.showerror("启动失败", "面板未能启动。请把安装目录里的 FeiyuProject/logs/startup-error.log 发给维护者（先确认没有私人信息）。")
