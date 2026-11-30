from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, Dict, Any
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException

from models import Usuario, Transaccion, ReporteNoConciliado


def a_monto(valor: float | int | str | Decimal) -> Decimal:
    monto = Decimal(str(valor)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if monto <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0.00.")
    return monto


def _normalizar_telefono(tel: Optional[str]) -> str:
    if not tel:
        return ""
    return "".join(ch for ch in tel if ch.isdigit())


def _normalizar_cedula(ced: Optional[str]) -> str:
    if not ced:
        return ""
    limpio = ced.strip().upper()
    if "-" in limpio:
        partes = limpio.split("-", 1)
        return partes[1].strip()
    return limpio


def procesar_recarga_pasarela(
    db: Session,
    referencia: str,
    cedula: str,
    telefono: str,
    monto_raw: float | int | str | Decimal,
    descripcion: Optional[str] = None,
    payload_crudo: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ref = referencia.strip()
    if not ref:
        raise HTTPException(status_code=400, detail="La referencia es obligatoria.")
    monto = a_monto(monto_raw)

    existente_tx = db.query(Transaccion).filter(Transaccion.referencia == ref).first()
    if existente_tx:
        return {
            "status": "duplicada",
            "message": "La referencia ya fue procesada anteriormente.",
            "transaccion_id": existente_tx.id,
            "estado": existente_tx.estado,
        }

    existente_rep = db.query(ReporteNoConciliado).filter(ReporteNoConciliado.referencia == ref).first()
    if existente_rep:
        return {
            "status": "ya_en_revision",
            "message": "La referencia ya se encuentra registrada en reportes no conciliados.",
            "reporte_id": existente_rep.id,
            "estado": existente_rep.estado,
        }

    ced_buscada = _normalizar_cedula(cedula)
    tel_buscado = _normalizar_telefono(telefono)

    candidatos = (
        db.query(Usuario)
        .filter(Usuario.numero_documento == ced_buscada)
        .with_for_update()
        .all()
    )

    usuario_match: Optional[Usuario] = None
    for u in candidatos:
        if _normalizar_telefono(u.celular) == tel_buscado and tel_buscado != "":
            usuario_match = u
            break

    if not usuario_match:
        reporte = ReporteNoConciliado(
            referencia=ref,
            cedula_reportada=cedula,
            telefono_reportado=telefono,
            monto=monto,
            payload_crudo=payload_crudo,
            estado="PENDIENTE_REVISION",
        )
        try:
            db.add(reporte)
            db.commit()
            db.refresh(reporte)
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=409, detail="Conflicto de referencia duplicada en reporte.")

        return {
            "status": "no_conciliado",
            "message": "No se encontró coincidencia exacta de cédula y teléfono; enviado a revisión (Plan B).",
            "reporte_id": reporte.id,
            "estado": reporte.estado,
        }

    saldo_actual = Decimal(str(usuario_match.saldo_disponible or 0))
    usuario_match.saldo_disponible = saldo_actual + monto

    tx = Transaccion(
        referencia=ref,
        tipo="RECARGA",
        estado="COMPLETADA",
        monto=monto,
        usuario_origen_id=None,
        usuario_destino_id=usuario_match.id,
        descripcion=descripcion or f"Recarga confirmada ref {ref}",
    )

    try:
        db.add(tx)
        db.commit()
        db.refresh(usuario_match)
        db.refresh(tx)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="La referencia ya fue registrada.")

    return {
        "status": "acreditado",
        "message": "Recarga acreditada exitosamente.",
        "transaccion_id": tx.id,
        "usuario_id": usuario_match.id,
        "saldo_disponible": float(usuario_match.saldo_disponible),
        "saldo_bloqueado": float(usuario_match.saldo_bloqueado),
    }


def transferir_saldo_interno(
    db: Session,
    referencia: str,
    usuario_origen_id: int,
    usuario_destino_id: int,
    monto_raw: float | int | str | Decimal,
    tipo: str = "TRANSFERENCIA",
    descripcion: Optional[str] = None,
) -> Dict[str, Any]:
    if usuario_origen_id == usuario_destino_id:
        raise HTTPException(status_code=400, detail="No puedes transferirte a ti mismo.")

    ref = referencia.strip()
    if not ref:
        raise HTTPException(status_code=400, detail="La referencia es obligatoria.")
    monto = a_monto(monto_raw)

    if db.query(Transaccion).filter(Transaccion.referencia == ref).first():
        raise HTTPException(status_code=409, detail="La referencia de transferencia ya existe.")

    ids_ordenados = sorted([usuario_origen_id, usuario_destino_id])
    usuarios_bloqueados = (
        db.query(Usuario)
        .filter(Usuario.id.in_(ids_ordenados))
        .order_by(Usuario.id.asc())
        .with_for_update()
        .all()
    )
    mapa_usuarios = {u.id: u for u in usuarios_bloqueados}

    origen = mapa_usuarios.get(usuario_origen_id)
    destino = mapa_usuarios.get(usuario_destino_id)

    if not origen or not destino:
        raise HTTPException(status_code=404, detail="Usuario origen o destino no encontrado.")

    saldo_origen = Decimal(str(origen.saldo_disponible or 0))
    if saldo_origen < monto:
        raise HTTPException(status_code=400, detail="Saldo disponible insuficiente.")

    saldo_destino = Decimal(str(destino.saldo_disponible or 0))

    origen.saldo_disponible = saldo_origen - monto
    destino.saldo_disponible = saldo_destino + monto

    tx = Transaccion(
        referencia=ref,
        tipo=tipo,
        estado="COMPLETADA",
        monto=monto,
        usuario_origen_id=origen.id,
        usuario_destino_id=destino.id,
        descripcion=descripcion or f"{tipo} ref {ref}",
    )

    try:
        db.add(tx)
        db.commit()
        db.refresh(origen)
        db.refresh(tx)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Referencia duplicada.")

    return {
        "status": "completada",
        "message": "Transferencia interna realizada con éxito.",
        "transaccion_id": tx.id,
        "saldo_disponible_origen": float(origen.saldo_disponible),
        "saldo_bloqueado_origen": float(origen.saldo_bloqueado),
    }


def solicitar_retiro(
    db: Session,
    referencia: str,
    usuario_id: int,
    monto_raw: float | int | str | Decimal,
    descripcion: Optional[str] = None,
) -> Dict[str, Any]:
    ref = referencia.strip()
    if not ref:
        raise HTTPException(status_code=400, detail="La referencia es obligatoria.")
    monto = a_monto(monto_raw)

    if db.query(Transaccion).filter(Transaccion.referencia == ref).first():
        raise HTTPException(status_code=409, detail="La referencia de retiro ya existe.")

    usuario = (
        db.query(Usuario)
        .filter(Usuario.id == usuario_id)
        .with_for_update()
        .first()
    )
    if not usuario:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")

    disponible = Decimal(str(usuario.saldo_disponible or 0))
    bloqueado = Decimal(str(usuario.saldo_bloqueado or 0))

    if disponible < monto:
        raise HTTPException(status_code=400, detail="Saldo disponible insuficiente para el retiro.")

    usuario.saldo_disponible = disponible - monto
    usuario.saldo_bloqueado = bloqueado + monto

    tx = Transaccion(
        referencia=ref,
        tipo="RETIRO",
        estado="PENDIENTE",
        monto=monto,
        usuario_origen_id=usuario.id,
        usuario_destino_id=None,
        descripcion=descripcion or f"Solicitud de retiro ref {ref}",
    )

    try:
        db.add(tx)
        db.commit()
        db.refresh(usuario)
        db.refresh(tx)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Referencia duplicada.")

    return {
        "status": "pendiente",
        "message": "Retiro solicitado; monto bloqueado mientras se procesa la salida.",
        "transaccion_id": tx.id,
        "saldo_disponible": float(usuario.saldo_disponible),
        "saldo_bloqueado": float(usuario.saldo_bloqueado),
    }


def resolver_retiro(
    db: Session,
    referencia: str,
    aprobado: bool,
    motivo: Optional[str] = None,
) -> Dict[str, Any]:
    ref = referencia.strip()
    tx = (
        db.query(Transaccion)
        .filter(Transaccion.referencia == ref, Transaccion.tipo == "RETIRO")
        .with_for_update()
        .first()
    )
    if not tx:
        raise HTTPException(status_code=404, detail="Transacción de retiro no encontrada.")

    if tx.estado != "PENDIENTE":
        raise HTTPException(status_code=400, detail=f"El retiro ya está en estado {tx.estado}.")

    usuario = (
        db.query(Usuario)
        .filter(Usuario.id == tx.usuario_origen_id)
        .with_for_update()
        .first()
    )
    if not usuario:
        raise HTTPException(status_code=404, detail="Usuario del retiro no encontrado.")

    monto = Decimal(str(tx.monto))
    disponible = Decimal(str(usuario.saldo_disponible or 0))
    bloqueado = Decimal(str(usuario.saldo_bloqueado or 0))

    if bloqueado < monto:
        raise HTTPException(status_code=500, detail="Inconsistencia en saldo bloqueado para este retiro.")

    if aprobado:
        usuario.saldo_bloqueado = bloqueado - monto
        tx.estado = "COMPLETADA"
        if motivo:
            tx.descripcion = f"{tx.descripcion or ''} | Aprobado: {motivo}".strip(" |")
        estado_final = "COMPLETADA"
        mensaje = "Retiro aprobado y descontado del saldo bloqueado."
    else:
        usuario.saldo_bloqueado = bloqueado - monto
        usuario.saldo_disponible = disponible + monto
        tx.estado = "RECHAZADA"
        if motivo:
            tx.descripcion = f"{tx.descripcion or ''} | Rechazado: {motivo}".strip(" |")
        estado_final = "RECHAZADA"
        mensaje = "Retiro rechazado; monto devuelto al saldo disponible."

    db.commit()
    db.refresh(usuario)
    db.refresh(tx)

    return {
        "status": estado_final.lower(),
        "message": mensaje,
        "transaccion_id": tx.id,
        "estado": tx.estado,
        "saldo_disponible": float(usuario.saldo_disponible),
        "saldo_bloqueado": float(usuario.saldo_bloqueado),
    }