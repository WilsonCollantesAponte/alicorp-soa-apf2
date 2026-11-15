"""Ajusta el contrato OpenAPI a las respuestas reales:
- La validación del contrato (FastAPI/Pydantic) responde 400 con `campos[]`, no 422.
- 409/422 solo se documentan donde una regla de negocio realmente los devuelve."""
from fastapi.openapi.utils import get_openapi

ERROR_CAMPO = {"type": "object", "title": "ErrorCampo", "properties": {
    "campo": {"type": "string", "example": "lineas.0.cantidad"},
    "mensaje": {"type": "string", "example": "Debe ser mayor que 0"},
    "valorRecibido": {"example": -3, "nullable": True}}, "required": ["campo", "mensaje"]}
ERROR_VALIDACION = {"type": "object", "title": "ErrorValidacion", "properties": {
    "mensaje": {"type": "string", "example": "Solicitud inválida: revise los campos"},
    "campos": {"type": "array", "items": {"$ref": "#/components/schemas/ErrorCampo"}}}, "required": ["mensaje", "campos"]}


def aplicar(app, respuestas_extra: dict, envoltorio: str | None = None, generales: dict | None = None):
    """respuestas_extra: {(METODO, ruta): {codigo: descripción}}. envoltorio: nombre del esquema de error
    que envuelve la validación (`detail` en servicios, sobre `{ok,data:{error}}` en el ESB)."""
    def openapi():
        if app.openapi_schema:
            return app.openapi_schema
        s = get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)
        comp = s.setdefault("components", {}).setdefault("schemas", {})
        for k in ("HTTPValidationError", "ValidationError"):
            comp.pop(k, None)
        comp["ErrorCampo"], comp["ErrorValidacion"] = ERROR_CAMPO, ERROR_VALIDACION
        if envoltorio == "sobre":
            comp["ErrorValidacionESB"] = {"type": "object", "properties": {"ok": {"type": "boolean", "example": False},
                "data": {"type": "object", "properties": {"error": {"$ref": "#/components/schemas/ErrorValidacion"}}},
                "meta": {"type": "object"}}}
            ref = "#/components/schemas/ErrorValidacionESB"
        else:
            comp["ErrorValidacionServicio"] = {"type": "object", "properties": {"detail": {"$ref": "#/components/schemas/ErrorValidacion"}}}
            ref = "#/components/schemas/ErrorValidacionServicio"
        for ruta, ops in s.get("paths", {}).items():
            for metodo, op in ops.items():
                resp = op.setdefault("responses", {})
                tenia_validacion = resp.pop("422", None) is not None
                if tenia_validacion:
                    resp["400"] = {"description": "Validación del contrato: JSON mal formado o campos inválidos",
                                   "content": {"application/json": {"schema": {"$ref": ref}}}}
                for cod, desc in {**(generales or {}), **respuestas_extra.get((metodo.upper(), ruta), {})}.items():
                    resp.setdefault(str(cod), {"description": desc})
        app.openapi_schema = s
        return s
    app.openapi = openapi
