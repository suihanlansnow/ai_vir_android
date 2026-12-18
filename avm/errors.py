"""统一错误类型与退出码：便于上层编排区分可重试与不可重试。"""
from __future__ import annotations


class AvmError(Exception):
    """所有可预期错误的基类。"""

    exit_code = 1


class UserError(AvmError):
    """参数或用法错误。"""

    exit_code = 2


class EnvError(AvmError):
    """环境缺失：SDK、镜像、权限等。"""

    exit_code = 3


class RuntimeFailure(AvmError):
    """运行期失败：启动超时、进程退出、adb 异常等。"""

    exit_code = 4