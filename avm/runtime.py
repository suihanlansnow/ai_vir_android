"""进程内共享运行时标志与命令分类。

用独立模块承载，避免 `-m avm.daemon` 以 __main__ 启动时
与 `import avm.daemon` 产生两个模块对象、标志互不可见。
命令分类放在这里，客户端就能在不导入 daemon 的情况下判断是否需要路由。
"""
INTERNAL = False

# 需要交给守护进程串行执行的状态变更命令
ROUTES = {"create", "start", "stop", "restart", "up", "down", "health",
          "delete", "snapshot", "clone"}

# 只读/轻量命令：走独立通道，不与长任务（如自愈重启）串行
READ_OPS = {"health", "list", "info", "events", "stats", "logs", "plan", "host"}