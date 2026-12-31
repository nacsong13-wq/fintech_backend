from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import os
import secrets
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

try:
    import firebase_admin
    from firebase_admin import credentials, messaging
except Exception:
    firebase_admin = None
    credentials = None
    messaging = None

from hot_wallet_service import (
    acreditar_recarga_hot_wallet,
    crear_hold_salida,
    hot_wallet_habilitada,
    resolver_hold_salida,
)
from models import ReporteNoConciliado, Transaccion, Usuario

COMISION_TRANSFERENCIA_BS = Decimal("8.00")
CUENTA_COMISION_USERNAME = "su"


def _asegurar_firebase_inicializado() -> bool:
    if firebase_admin is None or credentials is None or messaging is None:
        return False
    try:
        if firebase_admin._apps:
            return True

        cred_json = os.getenv("FIREBASE_CREDENTIALS_JSON", "").strip()
        cred_path = os.getenv("FIREBASE_CREDENTIALS_PATH", "").strip()

        if cred_json:
            cred_dict = json.loads(cred_json)
            cred = credentials.Certificate(cred_dict)
            firebase_admin.initialize_app(cred)
            return True

        if cred_path and os.path.exists(cred_path):
            cred = credentials.Certificate(cred_path)
            firebase_admin.initialize_app(cred)
            return True

        firebase_admin.initialize_app()
        return True
    except Exception as e:
        print(f"Error inicializando Firebase Admin: {e}")
        return False


def enviar_notificacion_pago_fcm(
    fcm_token: Optional[str],
    transaccion_id: int,
    referencia: str,
    monto: Decimal,
    remitente_nombre: str,
    descripcion: str,
    fecha_hora: str,
    tipo: str = "TRANSFERENCIA",
) -> None:
    token_limpio = (fcm_token or "").strip()
    if not token_limpio:
        return
    if not _asegurar_firebase_inicializado():
        return

    try:
        monto_str = f"{monto.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"
        payload_data = {
            "transaccion_id": str(transaccion_id),
            "referencia": str(referencia),
            "monto": monto_str,
            "remitente_nombre": str(remitente_nombre or ""),
            "descripcion": str(descripcion or "Pago recibido en Emy"),
            "fecha_hora": str(fecha_hora or ""),
            "tipo": str(tipo or "TRANSFERENCIA"),
            "direccion": "RECIBIDO",
            "estado": "COMPLETADA",
        }

        mensaje = messaging.Message(
            token=token_limpio,
            data=payload_data,
            android=messaging.AndroidConfig(
                priority="high",
                ttl=0,
            ),
        )
        messaging.send(mensaje)
    except Exception as e:
        print(f"Error enviando notificación FCM: {e}")


def guardar_fcm_token_usuario(db: Session, usuario_id: int, fcm_token: str) -> Dict[str, Any]:
    token_limpio = (fcm_token or "").strip()
    if not token_limpio:
        raise HTTPException(status_code=400, detail="El fcm_token es obligatorio.")

    usuario = db.query(Usuario).filter(Usuario.id == usuario_id).first()
    if not usuario:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")

    usuario.fcm_token = token_limpio
    db.commit()
    db.refresh(usuario)

    return {
        "success": True,
        "message": "Token FCM actualizado correctamente.",
    }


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


def _ultimos_6_digitos_cuenta(cuenta: Optional[str]) -> str:
    if not cuenta:
        return ""
    solo_digitos = "".join(ch for ch in cuenta if ch.isdigit())
    if len(solo_digitos) < 6:
        return ""
    return solo_digitos[-6:]


def _generar_token_trf(prefijo: str = "TRF") -> str:
    aleatorio = secrets.token_hex(4).upper()
    return f"{prefijo}-{aleatorio}"


def _sincronizar_hot_wallet_seguro(
    etiqueta: str,
    accion: Callable[[], Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if not hot_wallet_habilitada():
        return {"status": "omitido", "motivo": "HOT_WALLET_DB no configurada"}
    try:
        return accion()
    except HTTPException as exc:
        print(f"[HOT_WALLET] HTTP {exc.status_code} en {etiqueta}: {exc.detail}")
        return {"status": "error_http", "detalle": exc.detail}
    except Exception as exc:
        print(f"[HOT_WALLET] Error en {etiqueta}: {exc}")
        return {"status": "error_interno", "detalle": str(exc)}


def obtener_saldo_usuario(db: Session, usuario_id: int) -> Dict[str, Any]:
    usuario = db.query(Usuario).filter(Usuario.id == usuario_id).first()
    if not usuario:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")

    return {
        "usuario_id": usuario.id,
        "saldo_disponible": float(usuario.saldo_disponible or 0.0),
        "saldo_bloqueado": float(usuario.saldo_bloqueado or 0.0),
    }


def procesar_recarga_pasarela(
    db: Session,
    referencia: str,
    cedula: str,
    telefono: str,
    monto_raw: float | int | str | Decimal,
    descripcion: Optional[str] = None,
    payload_crudo: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ref = (referencia or "").strip().upper()
    if not ref:
        raise HTTPException(status_code=400, detail="La referencia es obligatoria.")
    monto = a_monto(monto_raw)

    existente_tx = db.query(Transaccion).filter(Transaccion.referencia == ref).first()
    if existente_tx:
        return {
            "status": "duplicada",
            "message": "La referencia ya fue procesada anteriormente.",
            "transaccion_id": existente_tx.id,
            "referencia": existente_tx.referencia,
            "estado": existente_tx.estado,
        }

    existente_rep = db.query(ReporteNoConciliado).filter(ReporteNoConciliado.referencia == ref).first()
    if existente_rep:
        return {
            "status": "ya_en_revision",
            "message": "La referencia ya se encuentra registrada en reportes no conciliados.",
            "reporte_id": existente_rep.id,
            "referencia": existente_rep.referencia,
            "estado": existente_rep.estado,
        }

    ced_buscada = _normalizar_cedula(cedula)
    tel_buscado = _normalizar_telefono(telefono)

    candidatos = (
        db.query(Usuario)
        .filter(Usuario.numero_documento == ced_buscada, Usuario.es_oculta.is_(False))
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
            cedula_reportada=(cedula or "").strip(),
            telefono_reportado=(telefono or "").strip(),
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
            "referencia": reporte.referencia,
            "estado": reporte.estado,
        }

    saldo_actual = Decimal(str(usuario_match.saldo_disponible or 0))
    usuario_match.saldo_disponible = (saldo_actual + monto).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    desc_final = (descripcion or "").strip() or f"Recarga confirmada ref {ref}"

    tx = Transaccion(
        referencia=ref,
        tipo="RECARGA",
        estado="COMPLETADA",
        monto=monto,
        usuario_origen_id=None,
        usuario_destino_id=usuario_match.id,
        descripcion=desc_final,
    )

    try:
        db.add(tx)
        db.commit()
        db.refresh(usuario_match)
        db.refresh(tx)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="La referencia ya fue registrada.")

    hot_wallet_resultado = _sincronizar_hot_wallet_seguro(
        f"recarga:{ref}",
        lambda: acreditar_recarga_hot_wallet(
            usuario_id=usuario_match.id,
            numero_cuenta=usuario_match.numero_cuenta,
            referencia=ref,
            monto_raw=monto,
            idempotency_key=f"RECARGA-{ref}",
            metadata={
                "cedula": ced_buscada,
                "telefono": tel_buscado,
                "transaccion_id": tx.id,
                "origen": "PASARELA_WEBHOOK",
            },
        ),
    )

    fecha_str = (
        tx.fecha_hora.astimezone(timezone.utc).isoformat()
        if tx.fecha_hora
        else datetime.now(timezone.utc).isoformat()
    )
    enviar_notificacion_pago_fcm(
        fcm_token=usuario_match.fcm_token,
        transaccion_id=tx.id,
        referencia=tx.referencia,
        monto=monto,
        remitente_nombre="Emy",
        descripcion=desc_final,
        fecha_hora=fecha_str,
        tipo="RECARGA",
    )

    return {
        "status": "acreditado",
        "message": "Recarga acreditada exitosamente.",
        "transaccion_id": tx.id,
        "referencia": tx.referencia,
        "usuario_id": usuario_match.id,
        "monto": float(monto),
        "saldo_disponible": float(usuario_match.saldo_disponible),
        "saldo_bloqueado": float(usuario_match.saldo_bloqueado),
        "hot_wallet": hot_wallet_resultado,
    }


def listar_reportes_no_conciliados(db: Session, estado: Optional[str] = None) -> List[Dict[str, Any]]:
    query = db.query(ReporteNoConciliado)
    if estado:
        query = query.filter(ReporteNoConciliado.estado == estado.strip().upper())
    reportes = query.order_by(ReporteNoConciliado.id.desc()).all()

    return [
        {
            "id": r.id,
            "referencia": r.referencia,
            "cedula_reportada": r.cedula_reportada or "",
            "telefono_reportado": r.telefono_reportado or "",
            "monto": float(r.monto),
            "estado": r.estado,
            "usuario_asignado_id": r.usuario_asignado_id,
            "fecha_hora": r.fecha_hora.isoformat() if r.fecha_hora else "",
        }
        for r in reportes
    ]


def conciliar_reporte_manual(db: Session, reporte_id: int, usuario_id: int) -> Dict[str, Any]:
    reporte = (
        db.query(ReporteNoConciliado)
        .filter(ReporteNoConciliado.id == reporte_id)
        .with_for_update()
        .first()
    )
    if not reporte:
        raise HTTPException(status_code=404, detail="Reporte no conciliado no encontrado.")

    if reporte.estado == "CONCILIADO":
        raise HTTPException(status_code=400, detail="El reporte ya fue conciliado anteriormente.")

    if db.query(Transaccion).filter(Transaccion.referencia == reporte.referencia).first():
        raise HTTPException(status_code=409, detail="Ya existe una transacción con esa referencia.")

    usuario = (
        db.query(Usuario)
        .filter(Usuario.id == usuario_id, Usuario.es_oculta.is_(False))
        .with_for_update()
        .first()
    )
    if not usuario:
        raise HTTPException(status_code=404, detail="Usuario destino no encontrado o inválido.")

    monto = Decimal(str(reporte.monto)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    saldo_actual = Decimal(str(usuario.saldo_disponible or 0))
    usuario.saldo_disponible = (saldo_actual + monto).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    tx = Transaccion(
        referencia=reporte.referencia,
        tipo="RECARGA",
        estado="COMPLETADA",
        monto=monto,
        usuario_origen_id=None,
        usuario_destino_id=usuario.id,
        descripcion=f"Recarga conciliada manualmente ref {reporte.referencia}",
    )
    reporte.estado = "CONCILIADO"
    reporte.usuario_asignado_id = usuario.id

    try:
        db.add(tx)
        db.commit()
        db.refresh(usuario)
        db.refresh(tx)
        db.refresh(reporte)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Conflicto al conciliar la referencia.")

    hot_wallet_resultado = _sincronizar_hot_wallet_seguro(
        f"conciliacion:{reporte.referencia}",
        lambda: acreditar_recarga_hot_wallet(
            usuario_id=usuario.id,
            numero_cuenta=usuario.numero_cuenta,
            referencia=reporte.referencia,
            monto_raw=monto,
            idempotency_key=f"RECARGA-{reporte.referencia}",
            metadata={
                "reporte_id": reporte.id,
                "transaccion_id": tx.id,
                "conciliacion": "MANUAL",
            },
        ),
    )

    fecha_str = (
        tx.fecha_hora.astimezone(timezone.utc).isoformat()
        if tx.fecha_hora
        else datetime.now(timezone.utc).isoformat()
    )
    enviar_notificacion_pago_fcm(
        fcm_token=usuario.fcm_token,
        transaccion_id=tx.id,
        referencia=tx.referencia,
        monto=monto,
        remitente_nombre="Emy",
        descripcion=tx.descripcion or "",
        fecha_hora=fecha_str,
        tipo="RECARGA",
    )

    return {
        "status": "conciliado",
        "message": "Reporte conciliado y saldo acreditado correctamente.",
        "reporte_id": reporte.id,
        "transaccion_id": tx.id,
        "usuario_id": usuario.id,
        "saldo_disponible": float(usuario.saldo_disponible),
        "hot_wallet": hot_wallet_resultado,
    }


def transferir_saldo_interno(
    db: Session,
    usuario_origen_id: int,
    ultimos_6_cuenta: str,
    cedula_destino: str,
    telefono_destino: str,
    monto_raw: float | int | str | Decimal,
    tipo: str = "TRANSFERENCIA",
    descripcion: Optional[str] = None,
) -> Dict[str, Any]:
    monto = a_monto(monto_raw)
    comision = COMISION_TRANSFERENCIA_BS
    total_debito_origen = (monto + comision).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    ult6_limpio = "".join(ch for ch in (ultimos_6_cuenta or "") if ch.isdigit())
    ced_limpia = _normalizar_cedula(cedula_destino)
    tel_limpio = _normalizar_telefono(telefono_destino)

    if len(ult6_limpio) != 6 or not ced_limpia:
        raise HTTPException(status_code=400, detail="Referencia o cédula inválida.")

    usuario_origen = (
        db.query(Usuario)
        .filter(Usuario.id == usuario_origen_id, Usuario.es_oculta.is_(False))
        .with_for_update()
        .first()
    )
    if not usuario_origen:
        raise HTTPException(status_code=404, detail="Usuario origen no encontrado.")

    saldo_origen = Decimal(str(usuario_origen.saldo_disponible or 0))
    if saldo_origen < total_debito_origen:
        raise HTTPException(status_code=400, detail="Saldo insuficiente para cubrir monto y comisión.")

    candidatos_destino = (
        db.query(Usuario)
        .filter(Usuario.numero_documento == ced_limpia, Usuario.es_oculta.is_(False))
        .with_for_update()
        .all()
    )

    usuario_destino: Optional[Usuario] = None
    for u in candidatos_destino:
        if u.id == usuario_origen.id:
            continue
        if _ultimos_6_digitos_cuenta(u.numero_cuenta) == ult6_limpio:
            if not tel_limpio or _normalizar_telefono(u.celular) == tel_limpio:
                usuario_destino = u
                break

    if not usuario_destino:
        raise HTTPException(status_code=404, detail="Usuario destino no encontrado.")

    ref = _generar_token_trf("TRF")
    desc_final = (descripcion or "").strip() or f"Transferencia interna ref {ref}"

    hold_id: Optional[str] = None
    if hot_wallet_habilitada():
        hold_res = crear_hold_salida(
            usuario_id=usuario_origen.id,
            numero_cuenta=usuario_origen.numero_cuenta,
            referencia=ref,
            monto_raw=total_debito_origen,
            idempotency_key=f"HOLD-{ref}",
            metadata={
                "destino_usuario_id": usuario_destino.id,
                "monto": str(monto),
                "comision": str(comision),
            },
        )
        hold_id = hold_res.get("hold_id") if isinstance(hold_res, dict) else None

    usuario_origen.saldo_disponible = (saldo_origen - total_debito_origen).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    saldo_destino = Decimal(str(usuario_destino.saldo_disponible or 0))
    usuario_destino.saldo_disponible = (saldo_destino + monto).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    cuenta_comision = (
        db.query(Usuario)
        .filter(Usuario.username == CUENTA_COMISION_USERNAME)
        .with_for_update()
        .first()
    )
    if cuenta_comision and comision > Decimal("0.00"):
        saldo_com = Decimal(str(cuenta_comision.saldo_disponible or 0))
        cuenta_comision.saldo_disponible = (saldo_com + comision).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    tx = Transaccion(
        referencia=ref,
        tipo=(tipo or "TRANSFERENCIA").strip().upper(),
        estado="COMPLETADA",
        monto=monto,
        usuario_origen_id=usuario_origen.id,
        usuario_destino_id=usuario_destino.id,
        descripcion=desc_final,
    )

    try:
        db.add(tx)
        db.commit()
        db.refresh(usuario_origen)
        db.refresh(usuario_destino)
        db.refresh(tx)
    except IntegrityError:
        db.rollback()
        if hold_id:
            _sincronizar_hot_wallet_seguro(
                f"hold_cancelar:{ref}",
                lambda: resolver_hold_salida(hold_id=hold_id, accion="CANCELAR"),
            )
        raise HTTPException(status_code=409, detail="Conflicto al registrar la transferencia.")

    hot_wallet_resultado: Optional[Dict[str, Any]] = None
    if hold_id:
        hot_wallet_resultado = _sincronizar_hot_wallet_seguro(
            f"hold_confirmar:{ref}",
            lambda: resolver_hold_salida(hold_id=hold_id, accion="CONFIRMAR"),
        )

    fecha_str = (
        tx.fecha_hora.astimezone(timezone.utc).isoformat()
        if tx.fecha_hora
        else datetime.now(timezone.utc).isoformat()
    )
    remitente_nombre = (
        getattr(usuario_origen, "nombre_completo", None)
        or getattr(usuario_origen, "username", None)
        or "Usuario Emy"
    )
    enviar_notificacion_pago_fcm(
        fcm_token=usuario_destino.fcm_token,
        transaccion_id=tx.id,
        referencia=tx.referencia,
        monto=monto,
        remitente_nombre=remitente_nombre,
        descripcion=desc_final,
        fecha_hora=fecha_str,
        tipo=tx.tipo,
    )

    return {
        "status": "completada",
        "message": "Transferencia realizada exitosamente.",
        "transaccion_id": tx.id,
        "referencia": tx.referencia,
        "usuario_origen_id": usuario_origen.id,
        "usuario_destino_id": usuario_destino.id,
        "monto": float(monto),
        "comision": float(comision),
        "total_debito_origen": float(total_debito_origen),
        "saldo_origen_disponible": float(usuario_origen.saldo_disponible),
        "saldo_destino_disponible": float(usuario_destino.saldo_disponible),
        "hot_wallet": hot_wallet_resultado,
    }