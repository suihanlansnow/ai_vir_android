"""进程内共享运行时标志。

用独立模块承载，避免 `-m avm.daemon` 以 __main__ 启动时
与 `import avm.daemon` 产生两个模块对象、标志互不可见。
"""
INTERNAL = False