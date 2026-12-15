"""Shared HTTP error responses for Gateway and CU."""
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


def install_http_errors(app):
    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        # Validation input and context can contain model credentials.
        errors = [{key: value for key, value in error.items() if key not in {"input", "ctx"}}
                  for error in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(ValueError)
    async def invalid_value(request, exc):
        return JSONResponse({"detail": str(exc)[:500]}, status_code=400)

    @app.exception_handler(PermissionError)
    async def forbidden(request, exc):
        return JSONResponse({"detail": "operation is not permitted"}, status_code=403)
