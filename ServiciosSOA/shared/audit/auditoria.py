"""Trazabilidad de operaciones (quién, cuándo, qué, resultado). RNF07."""
from datetime import datetime
from fastapi import Request
from shared.persistence.db import tx


def registrar(request: Request | None, servicio: str, operacion: str, recurso: str, resultado: str):
    h = request.headers if request else {}
    with tx() as con:
        con.execute(
            "INSERT INTO aud_operaciones (fecha_hora,usuario,canal,servicio,operacion,recurso,resultado,correlation_id) VALUES (?,?,?,?,?,?,?,?)",
            (datetime.now().isoformat(timespec="seconds"), h.get("x-usuario", "sistema"), h.get("x-canal", "INTERNO"),
             servicio, operacion, recurso, resultado, h.get("x-correlation-id", "-")))


def listar(n: int = 50, servicio: str | None = None, usuario: str | None = None):
    """Lectura de la bitácora (solo consulta, más reciente primero). Proyecto final 6.4."""
    from shared.persistence.db import rows
    sql, p = ("SELECT id, fecha_hora AS fechaHora, usuario, canal, servicio, operacion, recurso, resultado, "
              "correlation_id AS correlationId FROM aud_operaciones WHERE 1=1"), []
    if servicio: sql += " AND servicio=?"; p.append(servicio)
    if usuario: sql += " AND usuario=?"; p.append(usuario)
    with tx() as con:
        return rows(con.execute(sql + " ORDER BY id DESC LIMIT ?", (*p, max(1, min(n, 500)))))
