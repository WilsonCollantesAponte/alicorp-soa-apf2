"""ESB ligero del Proyecto 3: enrutamiento, transformación, seguridad básica,
correlación y registro de mediaciones. Puerto 8080.
Ejecutar:  uvicorn esb.gateway:app --port 8080   → http://127.0.0.1:8080/docs
En Vercel corre dentro de la app unificada (app_unificada.py) y llega a los
servicios en modo "inproc" (misma interfaz REST, sin salir a la red)."""
import json, os, time, uuid
from datetime import datetime
from pathlib import Path
import httpx, yaml
from fastapi import FastAPI, Request, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import ESB_CONFIG, BASE_DIR, API_VERSION, ESB_DESTINO, ESB_LOG_PATH, SERVICES_TRANSPORT  # noqa: E402
from esb.transformaciones import REGISTRO  # noqa: E402

CFG = yaml.safe_load(Path(ESB_CONFIG).read_text(encoding="utf-8"))
INPROC = SERVICES_TRANSPORT == "inproc"
if INPROC:
    CFG["esb"]["destino_servicios"] = "http://servicios-soa.interno/api/v1"
elif ESB_DESTINO:
    CFG["esb"]["destino_servicios"] = ESB_DESTINO.rstrip("/")
# Las API keys de demo de routes.yaml se pueden reemplazar por variables de entorno
for _cid, _c in CFG["consumidores"].items():
    _c["api_key"] = os.getenv(f"ESB_API_KEY_{_cid}") or _c["api_key"]
RUTAS = {r["prefijo"]: r for r in CFG["rutas"]}
KEYS = {c["api_key"]: (cid, c) for cid, c in CFG["consumidores"].items()}
LOG = Path(ESB_LOG_PATH) if ESB_LOG_PATH else BASE_DIR / CFG["esb"]["log_mediaciones"]
try:
    LOG.parent.mkdir(parents=True, exist_ok=True)
except OSError:
    pass


def _cliente_http():
    """Cliente hacia los servicios: por red (local) o en el mismo proceso (Vercel)."""
    if INPROC:
        from main import app as servicios
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=servicios, raise_app_exceptions=False), timeout=CFG["esb"]["timeout_segundos"])
    return httpx.AsyncClient(timeout=CFG["esb"]["timeout_segundos"])

app = FastAPI(title="Alicorp SOA – ESB (Enterprise Service Bus ligero)", version=API_VERSION,
              description="Puerta única de CON01 y CON02 hacia SRV01–SRV06. Enruta, transforma, valida al consumidor, "
                          "agrega correlación y deja traza de cada mediación. Cabeceras: `X-Api-Key`, `X-Usuario`, `X-Cliente` (solo CON02).")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


def _sobre(ok, data, meta, status):
    return JSONResponse(status_code=status, content={"ok": ok, "data": data, "meta": meta})


@app.exception_handler(RequestValidationError)
async def _validacion(request: Request, exc: RequestValidationError):
    """Cabeceras/parámetros inválidos en el ESB (p. ej. falta X-Api-Key) → 400 en el sobre estándar."""
    campos = [{"campo": ".".join(str(x) for x in e.get("loc", []) if x not in ("body",)), "mensaje": "Campo obligatorio" if e.get("type") == "missing" else e.get("msg", "")}
              for e in exc.errors()]
    return JSONResponse(status_code=400, content={"ok": False, "data": {"error": {"mensaje": "Solicitud inválida: revise los campos", "campos": campos}},
                                                  "meta": {"esb": "ESB-Alicorp", "ruta": request.url.path}})


# ── Alcance del distribuidor (CON02): solo ve y registra recursos de SU cuenta (X-Cliente) ──
_NO_EXISTE = {"pedidos": "Pedido {} no existe", "despachos": "Despacho {} no existe", "clientes": "Cliente {} no existe"}


async def _srv_get(ruta, params=None, corr=""):
    """Consulta interna del ESB a un servicio (misma interfaz REST que usan los portales)."""
    async with _cliente_http() as cli:
        r = await cli.get(CFG["esb"]["destino_servicios"] + ruta, params=params or {}, headers={"X-Origen": "ESB", "X-Correlation-Id": corr})
    return r.status_code, (r.json() if r.content else None)


async def _pedidos_del_cliente(cliente, corr):
    st, data = await _srv_get("/pedidos", {"clienteId": cliente}, corr)
    return {p["pedidoId"] for p in data} if st == 200 and isinstance(data, list) else set()


async def _alcance_previo(ctx, body, params, corr):
    """Antes de llamar al servicio. Devuelve (status, data) si hay que cortar la petición."""
    cli, pref, sub, met = ctx["cliente"], ctx["prefijo"], ctx["subruta"], ctx["metodo"]
    seg = sub.strip("/").split("/")[0] if sub else ""
    if met == "POST" and pref == "pedidos" and isinstance(body, dict) and body.get("clienteId") not in (None, cli):
        return 403, {"error": f"El distribuidor {cli} solo puede registrar pedidos de su propia cuenta"}
    if met == "POST" and pref == "pedidos" and isinstance(body, dict):
        body["clienteId"] = cli
    if met != "GET":
        return None
    if pref == "clientes" and seg and seg != cli:
        return 404, {"error": _NO_EXISTE["clientes"].format(seg)}
    if pref in ("despachos", "notificaciones") and params.get("pedidoId") and params["pedidoId"] not in await _pedidos_del_cliente(cli, corr):
        return 404, {"error": _NO_EXISTE["pedidos"].format(params["pedidoId"])}
    return None


async def _alcance_posterior(ctx, status, data, corr):
    """Después de la respuesta: oculta (404) o filtra lo que no es del distribuidor."""
    cli, pref, sub, met = ctx["cliente"], ctx["prefijo"], ctx["subruta"], ctx["metodo"]
    if met != "GET" or status >= 400:
        return status, data
    seg = sub.strip("/").split("/")[0] if sub else ""
    if pref == "pedidos" and seg and isinstance(data, dict) and data.get("clienteId") != cli:
        return 404, {"error": _NO_EXISTE["pedidos"].format(seg)}
    if pref == "despachos" and seg and isinstance(data, dict) and data.get("pedidoId") not in await _pedidos_del_cliente(cli, corr):
        return 404, {"error": _NO_EXISTE["despachos"].format(seg)}
    if pref in ("despachos", "notificaciones") and not seg and isinstance(data, list):
        mios = await _pedidos_del_cliente(cli, corr)
        email = None
        if pref == "notificaciones":
            st, c = await _srv_get(f"/clientes/{cli}", corr=corr)
            email = c.get("email") if st == 200 and isinstance(c, dict) else None
        data = [x for x in data if x.get("pedidoId") in mios or (email and x.get("destinatario") == email and not x.get("pedidoId"))]
    return status, data


@app.get("/health", tags=["ESB"])
def health():
    return {"estado": "UP", "componente": "ESB", "destino": CFG["esb"]["destino_servicios"],
            "transporte": "inproc" if INPROC else "http", "rutas": len(RUTAS)}


@app.get("/esb/v1/_registro", tags=["ESB"], summary="Registro de servicios y rutas publicadas (descubrimiento)")
def registro():
    return [{"id": r["id"], "rutaPublica": f"/esb/v1/{p}", "servicio": r["servicio"], "destino": r["destino"],
             "metodosPorConsumidor": r["metodos"], "transformaciones": r.get("transformaciones", {})} for p, r in RUTAS.items()]


@app.get("/esb/v1/_trazas", tags=["ESB"], summary="Últimas mediaciones registradas")
def trazas(n: int = 15):
    if not LOG.exists(): return []
    return [json.loads(l) for l in LOG.read_text(encoding="utf-8").splitlines()[-n:]][::-1]


@app.api_route("/esb/v1/{prefijo}", methods=["GET", "POST", "PATCH", "DELETE"], tags=["ESB – mediación"])
@app.api_route("/esb/v1/{prefijo}/{resto:path}", methods=["GET", "POST", "PATCH", "DELETE"], tags=["ESB – mediación"])
async def mediar(prefijo: str, request: Request, resto: str = "",
                 x_api_key: str = Header(..., description="con01-demo-key | con02-demo-key"),
                 x_usuario: str = Header("anonimo"), x_cliente: str | None = Header(None)):
    t0 = time.perf_counter()
    corr = request.headers.get("x-correlation-id") or "COR-" + uuid.uuid4().hex[:10].upper()
    meta = {"correlationId": corr, "esb": "ESB-Alicorp", "ruta": f"/esb/v1/{prefijo}/{resto}".rstrip("/")}
    # 1) Seguridad: ¿consumidor registrado?
    if x_api_key not in KEYS:
        return _sobre(False, {"error": "Consumidor no registrado"}, meta, 401)
    cid, ccfg = KEYS[x_api_key]
    meta["consumidor"] = cid
    # 2) Enrutamiento
    ruta = RUTAS.get(prefijo)
    if not ruta:
        return _sobre(False, {"error": f"No existe ruta para '{prefijo}'"}, meta, 404)
    metodo = request.method
    if metodo not in ruta["metodos"].get(cid, []):
        return _sobre(False, {"error": f"{cid} no tiene permiso para {metodo} {prefijo}"}, meta, 403)
    meta["servicio"] = ruta["servicio"]
    # 3) Transformación de entrada
    body = None
    if metodo in ("POST", "PATCH"):
        raw = await request.body()
        try:
            body = json.loads(raw) if raw else {}
        except (ValueError, UnicodeDecodeError) as e:
            return _sobre(False, {"error": {"mensaje": "El cuerpo no es JSON válido", "detalle": str(e)}}, meta, 400)
        if not isinstance(body, dict):
            return _sobre(False, {"error": {"mensaje": "El cuerpo debe ser un objeto JSON {...}"}}, meta, 400)
    params = dict(request.query_params)
    ctx = {"metodo": metodo, "prefijo": prefijo, "subruta": ("/" + resto) if resto else "", "consumidor": cid,
           "canal": ccfg["canal_por_defecto"], "usuario": x_usuario, "cliente": x_cliente, "transformado": []}
    try:
        for nombre in ruta.get("transformaciones", {}).get(cid, []):
            body, params = REGISTRO[nombre](ctx, body, params)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        return _sobre(False, {"error": {"mensaje": "El mensaje no cumple el formato esperado por el ESB", "detalle": f"{type(e).__name__}: {e}"}}, meta, 400)
    distribuidor = cid == "CON02"
    if distribuidor:
        if not x_cliente:
            return _sobre(False, {"error": {"mensaje": "Falta la cabecera X-Cliente (código del distribuidor)"}}, meta, 400)
        corte = await _alcance_previo(ctx, body, params, corr)
        if corte:
            return _sobre(False, corte[1], meta, corte[0])
        ctx["transformado"].append("alcance_distribuidor")
    meta["transformaciones"] = ctx["transformado"]
    # 4) Comunicación con el servicio destino (REST/JSON)
    url = CFG["esb"]["destino_servicios"] + ruta["destino"] + ctx["subruta"]
    headers = {"X-Origen": "ESB", "X-Correlation-Id": corr, "X-Usuario": x_usuario, "X-Canal": ctx["canal"]}
    try:
        async with _cliente_http() as cli:
            r = await cli.request(metodo, url, params=params, json=body, headers=headers)
        status = r.status_code
        try:
            data = r.json() if r.content else None
        except ValueError:
            data = {"error": f"Respuesta no JSON del servicio {ruta['servicio']}"}
    except httpx.HTTPError as e:
        status, data = 503, {"error": f"Servicio {ruta['servicio']} no disponible", "detalle": str(e)}
    # 5) Transformación de salida: sobre estándar {ok, data, meta}
    if isinstance(data, dict) and "detail" in data and status >= 400:
        data = {"error": data["detail"]}
    if distribuidor:
        status, data = await _alcance_posterior(ctx, status, data, corr)
    meta["latenciaMs"] = round((time.perf_counter() - t0) * 1000, 1)
    meta["destino"] = url.replace(CFG["esb"]["destino_servicios"], "SRV:/api/v1")
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"fechaHora": datetime.now().isoformat(timespec="seconds"), "correlationId": corr, "consumidor": cid,
                                "usuario": x_usuario, "metodo": metodo, "servicio": ruta["servicio"], "destino": meta["destino"],
                                "status": status, "transformaciones": ctx["transformado"], "latenciaMs": meta["latenciaMs"]}, ensure_ascii=False) + "\n")
    except OSError:
        pass  # el registro de mediaciones nunca debe tumbar la petición
    return _sobre(status < 400, data, meta, status)


# Contrato OpenAPI del ESB = respuestas reales
from shared.openapi_doc import aplicar as _doc  # noqa: E402
_MEDIACION = {400: "Validación: JSON mal formado, campos inválidos, falta X-Api-Key o X-Cliente (CON02)",
              401: "Consumidor no registrado (X-Api-Key inválida)",
              403: "El consumidor no tiene permiso para ese método, o CON02 intenta registrar para otro cliente",
              404: "Ruta/recurso inexistente, o recurso de otro cliente (CON02 solo ve su cuenta)",
              409: "Conflicto de negocio devuelto por el servicio (stock insuficiente, transición no permitida)",
              422: "Regla de negocio devuelta por el servicio (cliente suspendido, SKU no disponible para el canal)",
              503: "Servicio destino no disponible"}
_POR_METODO = {"GET": (400, 401, 403, 404, 503), "POST": (400, 401, 403, 404, 409, 422, 503),
               "PATCH": (400, 401, 403, 404, 409, 503), "DELETE": (401, 403, 404, 409, 503)}
_doc(app, {(m, r): {c: _MEDIACION[c] for c in cods} for r in ("/esb/v1/{prefijo}", "/esb/v1/{prefijo}/{resto}") for m, cods in _POR_METODO.items()},
     envoltorio="sobre")
