"""Consistent public error responses for all application routes.

将 ApiError、FastAPI 请求参数校验异常与未捕获内部异常统一映射为 `{"error": {"code", "message"}}`。
"""

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from backend.app.core.errors import ApiError


def install_error_handlers(app):
    def error_response(status, code, message):
        return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})

    @app.exception_handler(ApiError)
    async def failed_request(request, error):
        return error_response(error.status, error.code, str(error))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        fields = [".".join(str(part) for part in item["loc"]) for item in error.errors()]
        return error_response(422, "VALIDATION_ERROR", f"请检查请求字段：{'、'.join(fields)}。")

    @app.exception_handler(Exception)
    async def internal_error(request, error):
        return error_response(500, "INTERNAL_ERROR", "工作流执行异常，请刷新会话后重试。")
