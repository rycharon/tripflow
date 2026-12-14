"""Domain errors translated at the HTTP boundary.

定义业务层可抛出的受控异常，由 API 统一异常处理器转为对应 HTTP 状态码与错误 JSON。
"""


class ApiError(Exception):
    """携带 HTTP 状态码与稳定错误码的业务异常。"""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def conflict(message):
    """构造 409 状态冲突异常（版本过期、并发写入或请求已消费）。"""
    return ApiError(409, "STATE_CONFLICT", message)
