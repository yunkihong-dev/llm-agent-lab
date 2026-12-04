from fastapi.responses import JSONResponse


class ApiError(Exception):
    """OpenAI 형식 에러 — 클라이언트 SDK가 그대로 해석할 수 있게."""

    def __init__(self, status: int, message: str, code: str, headers: dict | None = None):
        self.status, self.message, self.code, self.headers = status, message, code, headers or {}

    def response(self) -> JSONResponse:
        kind = {401: "authentication_error", 403: "permission_error",
                429: "rate_limit_error"}.get(self.status, "invalid_request_error")
        return JSONResponse({"error": {"message": self.message, "type": kind, "code": self.code}},
                            status_code=self.status, headers=self.headers)
