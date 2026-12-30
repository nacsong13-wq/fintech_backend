from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import os
import secrets
from typing import Any, Dict, List, Optional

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

    hot_wallet_resultado = None
    if hot_wallet_habilitada():
        try:
            hot_wallet_resultado = acreditar_recarga_hot_wallet(
                usuario_id=usuario_match.id,
                numero_cuenta=usuario_match.numero_cuenta,
                referencia=ref,
                monto_raw=monto,
                idempotency_key=f"RECARGA-{ref}",
                metadata={"cedula": ced_buscada, "telefono": tel_buscado, "transaccion_id": tx.id},
            )
        except Exception as e:
            print(f"[HOT_WALLET] Aviso acreditando recarga {ref}: {e}")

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

    hot_wallet_resultado = None
    if hot_wallet_habilitada():
        try:
            hot_wallet_resultado = acreditar_recarga_hot_wallet(
                usuario_id=usuario.id,
                numero_cuenta=usuario.numero_cuenta,
                referencia=reporte.referencia,
                monto_raw=monto,
                idempotency_key=f"RECARGA-{reporte.referencia}",
                metadata={"reporte_id": reporte.id, "transaccion_id": tx.id, "conciliacion": "MANUAL"},
            )
        except Exception as e:
            print(f"[HOT_WALLET] Aviso conciliando reporte {reporte.referencia}: {e}")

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

    if len(ult6_limpio) != 6 or not ced_limpia or not tel_limpio:
        raise HTTPException(
            status_code=400,
            detail="Datos inválidos: debe indicar los últimos 6 dígitos de cuenta, cédula y teléfono del destinatario.",
        )

    candidatos_destino = (
        db.query(Usuario)
        .filter(Usuario.numero_documento == ced_limpia, Usuario.es_oculta.is_(False))
        .all()
    )

    destino_candidato: Optional[Usuario] = None
    for u in candidatos_destino:
        if (
            _normalizar_telefono(u.celular) == tel_limpio
            and _ultimos_6_digitos_cuenta(u.numero_cuenta) == ult6_limpio
        ):
            destino_candidato = u
            break

    if not destino_candidato:
        raise HTTPException(
            status_code=400,
            detail="Datos del destinatario inválidos: verifique los últimos 6 dígitos de cuenta, cédula y teléfono.",
        )

    if usuario_origen_id == destino_candidato.id:
        raise HTTPException(status_code=400, detail="No puedes transferirte a ti mismo.")

    cuenta_comision_candidata = (
        db.query(Usuario)
        .filter(Usuario.username == CUENTA_COMISION_USERNAME)
        .first()
    )

    ids_a_bloquear = {usuario_origen_id, destino_candidato.id}
    if cuenta_comision_candidata:
        ids_a_bloquear.add(cuenta_comision_candidata.id)

    usuarios_bloqueados = (
        db.query(Usuario)
        .filter(Usuario.id.in_(sorted(ids_a_bloquear)))
        .order_by(Usuario.id.asc())
        .with_for_update()
        .all()
    )
    mapa_usuarios = {u.id: u for u in usuarios_bloqueados}

    origen = mapa_usuarios.get(usuario_origen_id)
    destino = mapa_usuarios.get(destino_candidato.id)
    cuenta_comision = mapa_usuarios.get(cuenta_comision_candidata.id) if cuenta_comision_candidata else None

    if not origen or not destino:
        raise HTTPException(status_code=404, detail="Usuario origen o destino no encontrado.")

    if origen.es_oculta:
        raise HTTPException(status_code=403, detail="Operación no permitida desde cuenta interna.")

    if (
        _normalizar_cedula(destino.numero_documento) != ced_limpia
        or _normalizar_telefono(destino.celular) != tel_limpio
        or _ultimos_6_digitos_cuenta(destino.numero_cuenta) != ult6_limpio
    ):
        raise HTTPException(
            status_code=400,
            detail="Datos del destinatario inválidos.",
        )

    saldo_origen = Decimal(str(origen.saldo_disponible or 0))
    if saldo_origen < total_debito_origen:
        raise HTTPException(
            status_code=400,
            detail="Saldo disponible insuficiente para realizar el envío.",
        )

    saldo_destino = Decimal(str(destino.saldo_disponible or 0))

    origen.saldo_disponible = saldo_origen - total_debito_origen
    destino.saldo_disponible = saldo_destino + monto

    referencia_trf = _generar_token_trf("TRF")
    while db.query(Transaccion).filter(Transaccion.referencia == referencia_trf).first():
        referencia_trf = _generar_token_trf("TRF")

    nombre_destino_completo = f"{destino.nombre or ''} {destino.apellido or ''}".strip() or destino.username
    nombre_origen_completo = f"{origen.nombre or ''} {origen.apellido or ''}".strip() or origen.username

    desc_limpia = (descripcion or "").strip()
    if not desc_limpia or "cuenta terminada en" in desc_limpia.lower():
        desc_limpia = f"Transferencia {referencia_trf}"

    tx = Transaccion(
        referencia=referencia_trf,
        tipo=tipo,
        estado="COMPLETADA",
        monto=monto,
        usuario_origen_id=origen.id,
        usuario_destino_id=destino.id,
        descripcion=desc_limpia,
    )
    db.add(tx)

    if cuenta_comision and comision > Decimal("0.00"):
        saldo_comision_actual = Decimal(str(cuenta_comision.saldo_disponible or 0))
        cuenta_comision.saldo_disponible = saldo_comision_actual + comision

        ref_comision = f"COM-{referencia_trf}"
        while db.query(Transaccion).filter(Transaccion.referencia == ref_comision).first():
            ref_comision = _generar_token_trf("COM")

        tx_comision = Transaccion(
            referencia=ref_comision,
            tipo="COMISION",
            estado="COMPLETADA",
            monto=comision,
            usuario_origen_id=origen.id,
            usuario_destino_id=cuenta_comision.id,
            descripcion=f"Comisión 8.00 Bs. por {referencia_trf}",
        )
        db.add(tx_comision)

    try:
        db.commit()
        db.refresh(origen)
        db.refresh(destino)
        db.refresh(tx)
        if cuenta_comision:
            db.refresh(cuenta_comision)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Conflicto al generar la referencia TRF.")

    fecha_str = (
        tx.fecha_hora.astimezone(timezone.utc).isoformat()
        if tx.fecha_hora
        else datetime.now(timezone.utc).isoformat()
    )

    enviar_notificacion_pago_fcm(
        fcm_token=destino.fcm_token,
        transaccion_id=tx.id,
        referencia=tx.referencia,
        monto=monto,
        remitente_nombre=nombre_origen_completo,
        descripcion=desc_limpia,
        fecha_hora=fecha_str,
        tipo=tx.tipo,
    )

    return {
        "status": "completada",
        "message": "Transferencia interna realizada con éxito.",
        "referencia": tx.referencia,
        "transaccion_id": tx.id,
        "tipo": tx.tipo,
        "estado": tx.estado,
        "monto": float(monto),
        "comision": float(comision),
        "total_debitado": float(total_debito_origen),
        "fecha_hora": fecha_str,
        "remitente_nombre": nombre_origen_completo,
        "destinatario_id": destino.id,
        "destinatario_nombre": nombre_destino_completo,
        "destinatario_ultimos_6": ult6_limpio,
        "saldo_disponible_origen": float(origen.saldo_disponible),
        "saldo_bloqueado_origen": float(origen.saldo_bloqueado),
    }


def solicitar_retiro(
    db: Session,
    referencia: str,
    usuario_id: int,
    monto_raw: float | int | str | Decimal,
    descripcion: Optional[str] = None,
    comision_raw: float | int | str | Decimal = COMISION_TRANSFERENCIA_BS,
) -> Dict[str, Any]:
    ref = (referencia or "").strip().upper()
    if not ref:
        raise HTTPException(status_code=400, detail="La referencia es obligatoria.")
    monto = a_monto(monto_raw)
    comision = Decimal(str(comision_raw or "0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total_requerido = (monto + comision).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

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

    if disponible < total_requerido:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Fondos insuficientes: necesitas {total_requerido:.2f} Bs. "
                f"({monto:.2f} Bs. de retiro + {comision:.2f} Bs. de comisión) "
                f"y tienes {disponible:.2f} Bs. disponibles."
            ),
        )

    usuario.saldo_disponible = (disponible - total_requerido).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    usuario.saldo_bloqueado = (bloqueado + total_requerido).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    desc_final = (descripcion or "").strip() or f"Solicitud de retiro por Pago Móvil ref {ref}"

    tx = Transaccion(
        referencia=ref,
        tipo="RETIRO",
        estado="PENDIENTE",
        monto=monto,
        usuario_origen_id=usuario.id,
        usuario_destino_id=None,
        descripcion=f"{desc_final} (Comisión: {comision:.2f} Bs.)",
    )

    try:
        db.add(tx)
        db.commit()
        db.refresh(usuario)
        db.refresh(tx)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Referencia duplicada.")

    hot_wallet_hold = None
    if hot_wallet_habilitada():
        try:
            hot_wallet_hold = crear_hold_salida(
                usuario_id=usuario.id,
                hold_ref=ref,
                monto_retiro_raw=monto,
                comision_raw=comision,
                canal="PAGO_MOVIL",
                idempotency_key=f"HOLD-{ref}",
            )
        except Exception as e:
            print(f"[HOT_WALLET] Aviso creando HOLD {ref}: {e}")

    return {
        "status": "pendiente",
        "message": "Solicitud de retiro enviada; monto y comisión bloqueados mientras se procesa.",
        "transaccion_id": tx.id,
        "referencia": tx.referencia,
        "monto_retiro": float(monto),
        "comision": float(comision),
        "total_bloqueado": float(total_requerido),
        "saldo_disponible": float(usuario.saldo_disponible),
        "saldo_bloqueado": float(usuario.saldo_bloqueado),
        "hot_wallet": hot_wallet_hold,
    }


def resolver_retiro(
    db: Session,
    referencia: str,
    aprobado: bool,
    motivo: Optional[str] = None,
) -> Dict[str, Any]:
    ref = referencia.strip().upper()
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

    hot_wallet_res = None
    if hot_wallet_habilitada():
        try:
            hot_wallet_res = resolver_hold_salida(hold_ref=ref, aprobado=aprobado, motivo=motivo)
        except Exception as e:
            print(f"[HOT_WALLET] Aviso resolviendo HOLD {ref}: {e}")

    return {
        "status": estado_final.lower(),
        "message": mensaje,
        "transaccion_id": tx.id,
        "referencia": tx.referencia,
        "estado": tx.estado,
        "saldo_disponible": float(usuario.saldo_disponible),
        "saldo_bloqueado": float(usuario.saldo_bloqueado),
        "hot_wallet": hot_wallet_res,
    }


def obtener_historial_usuario(db: Session, usuario_id: int) -> List[Dict[str, Any]]:
    usuario = db.query(Usuario).filter(Usuario.id == usuario_id).first()
    es_cuenta_comision = bool(usuario and usuario.username == CUENTA_COMISION_USERNAME)

    if es_cuenta_comision:
        movimientos = (
            db.query(Transaccion)
            .filter(Transaccion.usuario_destino_id == usuario_id)
            .order_by(Transaccion.id.desc())
            .all()
        )
    else:
        movimientos = (
            db.query(Transaccion)
            .filter(
                Transaccion.tipo != "COMISION",
                (Transaccion.usuario_origen_id == usuario_id)
                | (Transaccion.usuario_destino_id == usuario_id),
            )
            .order_by(Transaccion.id.desc())
            .all()
        )

    origen_ids = {m.usuario_origen_id for m in movimientos if m.usuario_origen_id is not None}
    mapa_origenes: Dict[int, str] = {}
    if origen_ids:
        for u in