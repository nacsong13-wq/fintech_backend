from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import os
from typing import Any, Dict, Optional

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

HOT_WALLET_DATABASE_URL = os.getenv("HOT_WALLET_DATABASE_URL", "").strip()
HOT_WALLET_API_KEY = os.getenv("HOT_WALLET_API_KEY", "").strip()

_hot_engine: Optional[Engine] = None
_HotSessionLocal = None

if HOT_WALLET_DATABASE_URL:
    url_norm = HOT_WALLET_DATABASE_URL
    if url_norm.startswith("postgres://"):
        url_norm = url_norm.replace("postgres://", "postgresql+psycopg://", 1)
    elif url_norm.startswith("postgresql://") and "+psycopg" not in url_norm:
        url_norm = url_norm.replace("postgresql://", "postgresql+psycopg://", 1)
    if "sslmode=" not in url_norm:
        sep = "&" if "?" in url_norm else "?"
        url_norm = f"{url_norm}{sep}sslmode=require"

    _hot_engine = create_engine(
        url_norm,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
    )
    _HotSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_hot_engine)


def hot_wallet_habilitada() -> bool:
    return _HotSessionLocal is not None


def verificar_api_key_interna(api_key: Optional[str]) -> None:
    if not HOT_WALLET_API_KEY:
        raise HTTPException(status_code=503, detail="HOT_WALLET_API_KEY no configurada.")
    if (api_key or "").strip() != HOT_WALLET_API_KEY:
        raise HTTPException(status_code=401, detail="Clave interna de tesorería inválida.")


def _q2(valor: float | int | str | Decimal) -> Decimal:
    return Decimal(str(valor)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _hash_payload(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _asegurar_cuenta_tesoreria(conn, usuario_id: int, numero_cuenta: Optional[str] = None) -> Dict[str, Any]:
    row = conn.execute(
        text("""
            SELECT id, usuario_id, numero_cuenta, saldo_disponible, saldo_bloqueado, activa
            FROM cuentas_tesoreria
            WHERE usuario_id = :uid
            FOR UPDATE
        """),
        {"uid": usuario_id},
    ).fetchone()

    if row:
        return dict(row._mapping)

    inserted = conn.execute(
        text("""
            INSERT INTO cuentas_tesoreria (usuario_id, numero_cuenta, moneda, saldo_disponible, saldo_bloqueado, activa)
            VALUES (:uid, :nc, 'VES', 0.00, 0.00, TRUE)
            RETURNING id, usuario_id, numero_cuenta, saldo_disponible, saldo_bloqueado, activa
        """),
        {"uid": usuario_id, "nc": numero_cuenta},
    ).fetchone()
    return dict(inserted._mapping)


def acreditar_recarga_hot_wallet(
    usuario_id: int,
    numero_cuenta: Optional[str],
    referencia: str,
    monto_raw: float | int | str | Decimal,
    idempotency_key: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if not _HotSessionLocal or not _hot_engine:
        raise HTTPException(status_code=503, detail="HOT_WALLET_DATABASE_URL no configurada.")

    monto = _q2(monto_raw)
    if monto <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Monto de recarga inválido.")

    ref_limpia = referencia.strip().upper()
    idem_key = (idempotency_key or "").strip() or f"RECARGA-{ref_limpia}"
    req_hash = _hash_payload({"usuario_id": usuario_id, "referencia": ref_limpia, "monto": str(monto)})

    with _hot_engine.begin() as conn:
        prev = conn.execute(
            text("SELECT response_json FROM idempotency_keys WHERE idempotency_key = :k"),
            {"k": idem_key},
        ).fetchone()
        if prev:
            data = prev._mapping["response_json"]
            return data if isinstance(data, dict) else json.loads(data)

        cuenta = _asegurar_cuenta_tesoreria(conn, usuario_id=usuario_id, numero_cuenta=numero_cuenta)
        if not cuenta["activa"]:
            raise HTTPException(status_code=403, detail="Cuenta de tesorería inactiva.")

        nuevo_disp = _q2(Decimal(str(cuenta["saldo_disponible"])) + monto)
        conn.execute(
            text("""
                UPDATE cuentas_tesoreria
                SET saldo_disponible = :disp, actualizado_en = NOW()
                WHERE id = :cid
            """),
            {"disp": nuevo_disp, "cid": cuenta["id"]},
        )

        mov = conn.execute(
            text("""
                INSERT INTO movimientos_tesoreria (cuenta_id, tipo, direccion, monto, referencia_externa, estado, metadata)
                VALUES (:cid, 'RECARGA', 'CREDITO', :monto, :ref, 'CONFIRMADO', CAST(:meta AS jsonb))
                RETURNING id
            """),
            {
                "cid": cuenta["id"],
                "monto": monto,
                "ref": ref_limpia,
                "meta": json.dumps(metadata or {}),
            },
        ).fetchone()

        resp = {
            "status": "acreditado_hot_wallet",
            "movimiento_id": mov._mapping["id"],
            "cuenta_tesoreria_id": cuenta["id"],
            "usuario_id": usuario_id,
            "referencia": ref_limpia,
            "monto": float(monto),
            "saldo_disponible_real": float(nuevo_disp),
            "saldo_bloqueado_real": float(cuenta["saldo_bloqueado"]),
        }

        conn.execute(
            text("""
                INSERT INTO idempotency_keys (idempotency_key, operacion, request_hash, response_json)
                VALUES (:k, 'HOT_WALLET_CREDIT', :h, CAST(:resp AS jsonb))
            """),
            {"k": idem_key, "h": req_hash, "resp": json.dumps(resp)},
        )
        return resp


def crear_hold_salida(
    usuario_id: int,
    hold_ref: str,
    monto_retiro_raw: float | int | str | Decimal,
    comision_raw: float | int | str | Decimal,
    canal: str,
    idempotency_key: str,
) -> Dict[str, Any]:
    if not _HotSessionLocal or not _hot_engine:
        raise HTTPException(status_code=503, detail="HOT_WALLET_DATABASE_URL no configurada.")

    monto_retiro = _q2(monto_retiro_raw)
    comision = _q2(comision_raw)
    total = _q2(monto_retiro + comision)
    ref_limpia = hold_ref.strip().upper()
    idem_key = (idempotency_key or "").strip() or f"HOLD-{ref_limpia}"
    req_hash = _hash_payload({"usuario_id": usuario_id, "hold_ref": ref_limpia, "total": str(total), "canal": canal})

    with _hot_engine.begin() as conn:
        prev = conn.execute(
            text("SELECT response_json FROM idempotency_keys WHERE idempotency_key = :k"),
            {"k": idem_key},
        ).fetchone()
        if prev:
            data = prev._mapping["response_json"]
            return data if isinstance(data, dict) else json.loads(data)

        cuenta = _asegurar_cuenta_tesoreria(conn, usuario_id=usuario_id)
        disp = _q2(cuenta["saldo_disponible"])
        bloq = _q2(cuenta["saldo_bloqueado"])

        if disp < total:
            raise HTTPException(
                status_code=400,
                detail=f"Fondos insuficientes en billetera caliente: requiere {total:.2f} Bs., disponible {disp:.2f} Bs.",
            )

        conn.execute(
            text("""
                UPDATE cuentas_tesoreria
                SET saldo_disponible = :disp, saldo_bloqueado = :bloq, actualizado_en = NOW()
                WHERE id = :cid
            """),
            {"disp": _q2(disp - total), "bloq": _q2(bloq + total), "cid": cuenta["id"]},
        )

        conn.execute(
            text("""
                INSERT INTO retenciones_hold (hold_ref, cuenta_id, monto_retiro, comision, total_bloqueado, canal, estado)
                VALUES (:ref, :cid, :monto, :com, :total, :canal, 'PENDIENTE')
            """),
            {
                "ref": ref_limpia,
                "cid": cuenta["id"],
                "monto": monto_retiro,
                "com": comision,
                "total": total,
                "canal": canal.strip().upper(),
            },
        )

        resp = {
            "status": "hold_pendiente",
            "hold_ref": ref_limpia,
            "total_bloqueado": float(total),
            "saldo_disponible_real": float(_q2(disp - total)),
            "saldo_bloqueado_real": float(_q2(bloq + total)),
        }

        conn.execute(
            text("""
                INSERT INTO idempotency_keys (idempotency_key, operacion, request_hash, response_json)
                VALUES (:k, 'HOT_WALLET_HOLD', :h, CAST(:resp AS jsonb))
            """),
            {"k": idem_key, "h": req_hash, "resp": json.dumps(resp)},
        )
        return resp


def resolver_hold_salida(hold_ref: str, aprobado: bool, motivo: Optional[str] = None) -> Dict[str, Any]:
    if not _HotSessionLocal or not _hot_engine:
        raise HTTPException(status_code=503, detail="HOT_WALLET_DATABASE_URL no configurada.")

    ref = hold_ref.strip().upper()
    with _hot_engine.begin() as conn:
        hold = conn.execute(
            text("""
                SELECT id, hold_ref, cuenta_id, monto_retiro, comision, total_bloqueado, estado
                FROM retenciones_hold
                WHERE hold_ref = :ref
                FOR UPDATE
            """),
            {"ref": ref},
        ).fetchone()
        if not hold:
            raise HTTPException(status_code=404, detail="Retención HOLD no encontrada.")

        h = dict(hold._mapping)
        if h["estado"] != "PENDIENTE":
            raise HTTPException(status_code=400, detail=f"HOLD ya resuelto en estado {h['estado']}.")

        cuenta = conn.execute(
            text("SELECT id, saldo_disponible, saldo_bloqueado FROM cuentas_tesoreria WHERE id = :cid FOR UPDATE"),
            {"cid": h["cuenta_id"]},
        ).fetchone()
        c = dict(cuenta._mapping)

        total = _q2(h["total_bloqueado"])
        disp = _q2(c["saldo_disponible"])
        bloq = _q2(c["saldo_bloqueado"])

        if bloq < total:
            raise HTTPException(status_code=500, detail="Inconsistencia de saldo bloqueado en tesorería.")

        if aprobado:
            nuevo_bloq = _q2(bloq - total)
            conn.execute(
                text("UPDATE cuentas_tesoreria SET saldo_bloqueado = :bloq, actualizado_en = NOW() WHERE id = :cid"),
                {"bloq": nuevo_bloq, "cid": c["id"]},
            )
            conn.execute(
                text("""
                    INSERT INTO movimientos_tesoreria (cuenta_id, tipo, direccion, monto, referencia_externa, estado, metadata)
                    VALUES (:cid, 'RETIRO_CAPTURA', 'DEBITO', :monto, :ref, 'CONFIRMADO', CAST(:meta AS jsonb))
                """),
                {"cid": c["id"], "monto": total, "ref": ref, "meta": json.dumps({"motivo": motivo or ""})},
            )
            conn.execute(
                text("UPDATE retenciones_hold SET estado = 'CAPTURADO', motivo = :motivo, resuelto_en = NOW() WHERE id = :hid"),
                {"motivo": motivo, "hid": h["id"]},
            )
            estado_final = "CAPTURADO"
            nuevo_disp = disp
        else:
            nuevo_bloq = _q2(bloq - total)
            nuevo_disp = _q2(disp + total)
            conn.execute(
                text("""
                    UPDATE cuentas_tesoreria
                    SET saldo_disponible = :disp, saldo_bloqueado = :bloq, actualizado_en = NOW()
                    WHERE id = :cid
                """),
                {"disp": nuevo_disp, "bloq": nuevo_bloq, "cid": c["id"]},
            )
            conn.execute(
                text("UPDATE retenciones_hold SET estado = 'LIBERADO', motivo = :motivo, resuelto_en = NOW() WHERE id = :hid"),
                {"motivo": motivo, "hid": h["id"]},
            )
            estado_final = "LIBERADO"

        return {
            "status": estado_final.lower(),
            "hold_ref": ref,
            "estado": estado_final,
            "saldo_disponible_real": float(nuevo_disp),
            "saldo_bloqueado_real": float(nuevo_bloq),
        }