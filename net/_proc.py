"""调用 ipconfig / netsh 时隐藏控制台窗口。

exe 以 windowed 模式（无控制台）启动时，子进程会各自新建一个黑框；
统一用 CREATE_NO_WINDOW + SW_HIDE 隐藏。
"""

import subprocess

# 非 Windows 上必须落到 0：POSIX 的 Popen 收到非零 creationflags 会直接抛 ValueError
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run(args, timeout=20):
    si = None
    if hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
    return subprocess.run(
        args,
        capture_output=True,
        timeout=timeout,
        creationflags=_CREATE_NO_WINDOW,
        startupinfo=si,
    )
