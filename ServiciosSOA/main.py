"""PROYECTO 3 – Servicios SOA (Alicorp S.A.A.). Expone SRV01..SRV06 como REST/JSON.
Ejecutar:  uvicorn main:app --port 8000   → Swagger en http://127.0.0.1:8000/docs
La BD (Postgres/Neon o SQLite) se crea y se siembra sola en la primera petición."""
import threading
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.concurrency import run_in_threadpool
from config import API_VERSION
from shared.persistence.seed import seed
from shared.persistence.db import motor
from services.pedidos.router import router as srv01
from services.inventario.router import router as srv02
from services.clientes_distribuidores.router import router as srv03
from services.despacho.router import router as srv04
from services.notificaciones.router import router as srv05
from services.catalogo_precios.router import router as srv06

app = FastAPI(
    title="Alicorp SOA – Proyecto 3: Servicios SOA",
    version=API_VERSION,
    description=("Servicios de negocio de la solución SOA de **gestión de pedidos y distribución** (prototipo académico APF3). "
                 "Los portales CON01 y CON02 no llaman aquí directamente: entran por el ESB (puerto 8080). "
                 "Datos de prueba ficticios."),
)
for r in (srv01, srv02, srv03, srv04, srv05, srv06):
    app.include_router(r, prefix="/api/v1")


_TRAD = {"missing": "Campo obligatorio", "greater_than": "Debe ser mayor que {gt}", "too_short": "Debe tener al menos {min_length} elemento(s)",
         "literal_error": "Valor no permitido; use uno de: {expected}", "string_type": "Debe ser texto", "int_parsing": "Debe ser un número entero",
         "json_invalid": "JSON mal formado", "date_from_datetime_parsing": "Fecha inválida (use AAAA-MM-DD)", "date_parsing": "Fecha inválida (use AAAA-MM-DD)"}


@app.exception_handler(RequestValidationError)
async def _validacion(request: Request, exc: RequestValidationError):
    """Errores de validación del contrato → HTTP 400 con mensaje legible por campo.
    (Las reglas de negocio rechazadas siguen respondiendo 409/422 desde cada servicio.)"""
    campos = []
    for e in exc.errors():
        loc = [str(x) for x in e.get("loc", []) if x != "body"]
        try:
            msg = _TRAD.get(e.get("type"), e.get("msg", "")).format(**(e.get("ctx") or {}))
        except (KeyError, IndexError):
            msg = e.get("msg", "")
        campos.append({"campo": ".".join(loc) or "body", "mensaje": msg, "valorRecibido": e.get("input") if not isinstance(e.get("input"), (dict, list)) else None})
    return JSONResponse(status_code=400, content={"detail": {"mensaje": "Solicitud inválida: revise los campos", "campos": campos}})


_bd_lista = False
_bd_lock = threading.Lock()


def asegurar_bd():
    """Crea el esquema y carga la semilla una sola vez por proceso (idempotente).
    Se hace en la primera petición porque en Vercel una app montada no recibe
    el evento de arranque."""
    global _bd_lista
    if _bd_lista:
        return
    with _bd_lock:
        if not _bd_lista:
            seed()
            _bd_lista = True


@app.middleware("http")
async def _bd_middleware(request: Request, call_next):
    if not _bd_lista:
        await run_in_threadpool(asegurar_bd)
    return await call_next(request)


from fastapi import Depends  # noqa: E402
from shared.security.seguridad import origen_confiable  # noqa: E402
from shared.audit.auditoria import listar as _listar_auditoria  # noqa: E402


@app.get("/api/v1/auditoria", tags=["Auditoría"], summary="Bitácora de operaciones (quién, cuándo, qué, resultado)",
         dependencies=[Depends(origen_confiable)])
def auditoria(n: int = 50, servicio: str | None = None, usuario: str | None = None):
    return _listar_auditoria(n, servicio, usuario)


@app.get("/health", tags=["Salud"])
def health():
    return {"estado": "UP", "proyecto": "ServiciosSOA", "servicios": ["SRV01", "SRV02", "SRV03", "SRV04", "SRV05", "SRV06"], "version": API_VERSION, "bd": motor()}


# Contrato OpenAPI = respuestas reales (validación 400; 404/409/422 donde corresponde)
from shared.openapi_doc import aplicar as _doc  # noqa: E402
V = "/api/v1"
_doc(app, {
    ("POST", V + "/pedidos"): {404: "Cliente no existe", 409: "Stock insuficiente: el pedido queda OBSERVADO_SIN_STOCK",
                               422: "Regla de negocio: cliente no habilitado (suspendido / sin línea de crédito) o SKU no disponible para el canal"},
    ("GET", V + "/pedidos/{pedidoId}"): {404: "Pedido no existe"},
    ("PATCH", V + "/pedidos/{pedidoId}/estado"): {404: "Pedido no existe", 409: "Transición de estado no permitida"},
    ("POST", V + "/inventario/reservas"): {409: "Stock insuficiente"},
    ("DELETE", V + "/inventario/reservas/{reservaId}"): {404: "Reserva no existe", 409: "La reserva ya no está activa"},
    ("GET", V + "/clientes/{clienteId}"): {404: "Cliente no existe"},
    ("GET", V + "/clientes/{clienteId}/validacion"): {404: "Cliente no existe"},
    ("POST", V + "/clientes"): {409: "El cliente ya existe"},
    ("POST", V + "/despachos"): {404: "Pedido no existe", 409: "Solo se despachan pedidos CONFIRMADOS"},
    ("GET", V + "/despachos/{despachoId}"): {404: "Despacho no existe"},
    ("PATCH", V + "/despachos/{despachoId}/estado"): {404: "Despacho no existe"},
    ("GET", V + "/catalogo/productos/{sku}"): {404: "SKU no existe"},
    ("POST", V + "/catalogo/cotizaciones"): {422: "Regla de negocio: SKU no disponible para el canal"},
}, generales={403: "Origen no autorizado (X-Origen distinto de ESB, SRVxx o SWAGGER)"})


@app.get("/api-docs", include_in_schema=False)
def api_docs(request: Request):
    """Alias de Swagger UI (funciona también montada en /srv)."""
    return RedirectResponse(request.scope.get("root_path", "") + "/docs")
