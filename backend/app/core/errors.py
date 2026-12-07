"""Domain errors translated at the HTTP boundary."""

class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def conflict(message):
    return ApiError(409, "STATE_CONFLICT", message)
