import os
import random
from typing import Any, Dict, List, Optional

from bs4 import BeautifulSoup
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from passlib.context import CryptContext
from pydantic import BaseModel
import requests
from sqlalchemy import text
from sqlalchemy.orm import Session
from supabase import Client, create_client
import urllib3

from database import engine, ensure_fcm_column, get_db
from hot_wallet_service import (
    acreditar_recarga_hot_wallet,
    crear_hold_salida,
    hot_wallet_habilitada,
    resolver_hold_salida,
    verificar_api_key_interna,
)
from ledger_service import (
    conciliar_reporte_manual,
    guardar_fcm_token_usuario,
    listar_reportes_no_conciliados,
    obtener_historial_usuario,
    obtener_saldo_usuario,
    procesar_recarga_pasarela,
    resolver_retiro,
    solicitar_retiro,
    transferir_saldo_interno,
)
from models import Base

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

app = FastAPI(title="Fintech App Backend", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")

supabase: Optional[Client] = None
if SUPABASE_URL and SUPABASE_KEY:
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


@app.on_event("startup")
def on_startup():
    try:
        Base.metadata.create_all(bind=engine)
    except Exception as e:
        print(f"Error creando tablas en startup: {e}")
    ensure_fcm_column()


class RegisterRequest(BaseModel):
    nombre: str
    apellido: str
    correo: str
    cedula: str
    celular: Optional[str] = ""
    username: str
    password: str


class LoginRequest(BaseModel):
    username: str
    password: str
    fcm_token: Optional[str] = None


class FcmTokenRequest(BaseModel):
    usuario_id: int
    fcm_token: str


class GenericResponse(BaseModel):
    message: str
    success: bool


class TarjetaDataResponse(BaseModel):
    id: int
    banco: str
    numero_enmascarado: str
    fecha_exp: str
    nfc_habilitado: bool = True
    compras_web_habilitadas: bool = True


class LoginResponse(BaseModel):
    token: Optional[str] = None
    message: Optional[str] = None
    usuario_id: Optional[int] = None
    nombre: Optional[str] = None
    numero_documento: Optional[str] = None
    celular: Optional[str] = None
    numero_cuenta: Optional[str] = None
    saldo_disponible: Optional[float] = 0.0
    saldo_bloqueado: Optional[float] = 0.0
    tarjetas: Optional[List[TarjetaDataResponse]] = []


class RegisterResponse(BaseModel):
    success: bool
    message: str
    numero_cuenta: Optional[str] = None


class TasasBcvResponseModel(BaseModel):
    dolar: float
    euro: float
    fecha: Optional[str] = ""


class DatosPagoMovilResponse(BaseModel):
    banco: str
    codigo_banco: str
    cedula: str
    telefono: str
    titular_instruccion: str


class RecargaWebhookRequest(BaseModel):
    referencia: str
    cedula: str
    telefono: str
    monto: float
    descripcion: Optional[str] = None
    payload_crudo: Optional[Dict[str, Any]] = None


class ConciliarReporteRequest(BaseModel):
    reporte_id: int
    usuario_id: int


class TransferenciaInternaRequest(BaseModel):
    usuario_origen_id: int
    ultimos_6_cuenta: str
    cedula_destino: str
    telefono_destino: str
    monto: float
    tipo: str = "TRANSFERENCIA"
    descripcion: Optional[str] = None


class SolicitudRetiroRequest(BaseModel):
    referencia: str
    usuario_id: int
    monto: float
    comision: Optional[float] = 8.0
    descripcion: Optional[str] = None


class ResolucionRetiroRequest(BaseModel):
    referencia: str
    aprobado: bool
    motivo: Optional[str] = None


class HotWalletCreditoRequest(BaseModel):
    usuario_id: int
    numero_cuenta: Optional[str] = None
    referencia: str
    monto: float
    idempotency_key: str
    metadata: Optional[Dict[str, Any]] = None


class HotWalletHoldRequest(BaseModel):
    usuario_id: int
    hold_ref: str
    monto_retiro: float
    comision: float = 8.0
    canal: str = "PAGO_MOVIL"
    idempotency_key: str


class HotWalletResolverHoldRequest(BaseModel):
    hold_ref: str
    aprobado: bool
    motivo: Optional[str] = None


def generar_numero_cuenta() -> str:
    sufijo = "".join([str(random.randint(0, 9)) for _ in range(8)])
    return f"0185-{sufijo[:4]}-{sufijo[4:]}"


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        if not hashed_password.startswith("$"):
            return plain_password == hashed_password
        return pwd_context.verify(plain_password, hashed_password)
    except Exception:
        return plain_password == hashed_password


@app.get("/")
def read_root():
    return {
        "status": "online",
        "message": "API Fintech operando correctamente con SQLAlchemy",
        "hot_wallet_habilitada": hot_wallet_habilitada(),
    }


@app.get("/api/test-db")
def test_db_connection():
    if not engine:
        return {"status": "error", "message": "Motor de SQLAlchemy no inicializado."}
    try:
        with engine.connect() as connection:
            result = connection.execute(text("SELECT id, username, correo FROM usuarios LIMIT 5;"))
            rows = [dict(row._mapping) for row in result]
        return {
            "status": "success",
            "message": "¡Comunicación exitosa con PostgreSQL usando SQLAlchemy!",
            "registros_encontrados": rows,
        }
    except Exception as e:
        return {
            "status": "error",
            "message": f"Error al consultar la base de datos: {str(e)}",
        }


@app.get("/api/tasas-bcv", response_model=TasasBcvResponseModel)
def obtener_tasas_bcv():
    url = "https://www.bcv.org.ve/"
    dolar_val = 36.50
    euro_val = 39.80
    fecha_val = ""
    obtenido_bcv = False

    def limpiar_monto_bcv(texto: str) -> float:
        limpio = texto.strip().replace(".", "").replace(",", ".")
        return float(limpio)

    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        response = requests.get(url, headers=headers, timeout=10, verify=False)
        if response.status_code == 200:
            soup = BeautifulSoup(response.text, "html.parser")

            div_dolar = soup.find("div", id="dolar")
            if div_dolar:
                strong_dolar = div_dolar.find("strong")
                if strong_dolar:
                    dolar_val = limpiar_monto_bcv(strong_dolar.text)
                    obtenido_bcv = True

            div_euro = soup.find("div", id="euro")
            if div_euro:
                strong_euro = div_euro.find("strong")
                if strong_euro:
                    euro_val = limpiar_monto_bcv(strong_euro.text)
                    obtenido_bcv = True

            div_fecha = soup.find("span", class_="date-display-single")
            if div_fecha:
                fecha_val = div_fecha.text.strip()

    except Exception as e:
        print(f"Error al conectar con la web del BCV: {e}")

    if not obtenido_bcv:
        try:
            resp_usd = requests.get(
                "https://ve.dolarapi.com/v1/dolares/oficial",
                timeout=8,
                verify=False,
            )
            if resp_usd.status_code == 200:
                data_usd = resp_usd.json()
                for k in ("promedio", "venta", "compra"):
                    if data_usd.get(k) is not None:
                        dolar_val = float(str(data_usd[k]).replace(",", "."))
                        break

            resp_eur = requests.get(
                "https://ve.dolarapi.com/v1/dolares/euro",
                timeout=8,
                verify=False,
            )
            if resp_eur.status_code == 200:
                data_eur = resp_eur.json()
                for k in ("promedio", "venta", "compra"):
                    if data_eur.get(k) is not None:
                        euro_val = float(str(data_eur[k]).replace(",", "."))
                        break
        except Exception as e:
            print(f"Error al consultar respaldo de tasa BCV: {e}")

    return {
        "dolar": dolar_val,
        "euro": euro_val,
        "fecha": fecha_val,
    }


def logica_registro(user: RegisterRequest):
    if not engine:
        raise HTTPException(status_code=500, detail="Base de datos no conectada.")

    if (user.username or "").strip().lower() in {"su", "suadmin", "admin", "root", "sistema"}:
        raise HTTPException(status_code=400, detail="El nombre de usuario está reservado.")

    with engine.connect() as connection:
        check_user = connection.execute(
            text("SELECT id FROM usuarios WHERE username = :username"),
            {"username": user.username},
        ).fetchone()

        if check_user:
            raise HTTPException(status_code=400, detail="El nombre de usuario ya se encuentra registrado.")

        check_email = connection.execute(
            text("SELECT id FROM usuarios WHERE correo = :correo"),
            {"correo": user.correo},
        ).fetchone()

        if check_email:
            raise HTTPException(status_code=400, detail="El correo electrónico ya se encuentra registrado.")

        nuevo_numero_cuenta = generar_numero_cuenta()
        hashed_pwd = hash_password(user.password)

        partes_cedula = user.cedula.split("-")
        tipo_doc = partes_cedula[0] if len(partes_cedula) > 1 else "V"
        num_doc = partes_cedula[1] if len(partes_cedula) > 1 else user.cedula

        insert_query = text("""
            INSERT INTO usuarios (nombre, apellido, correo, tipo_documento, numero_documento, celular, username, password_hash, numero_cuenta, saldo_disponible, saldo_bloqueado, verificado, es_oculta)
            VALUES (:nombre, :apellido, :correo, :tipo_doc, :num_doc, :celular, :username, :password_hash, :numero_cuenta, :saldo_disponible, :saldo_bloqueado, :verificado, FALSE)
        """)

        connection.execute(
            insert_query,
            {
                "nombre": user.nombre,
                "apellido": user.apellido,
                "correo": user.correo,
                "tipo_doc": tipo_doc,
                "num_doc": num_doc,
                "celular": user.celular or "",
                "username": user.username,
                "password_hash": hashed_pwd,
                "numero_cuenta": nuevo_numero_cuenta,
                "saldo_disponible": 0.0,
                "saldo_bloqueado": 0.0,
                "verificado": False,
            },
        )
        connection.commit()

    return RegisterResponse(
        success=True,
        message="Usuario registrado exitosamente.",
        numero_cuenta=nuevo_numero_cuenta,
    )


def logica_login(credenciales: LoginRequest):
    if not engine:
        raise HTTPException(status_code=500, detail="Base de datos no conectada.")

    with engine.connect() as connection:
        query = text("""
            SELECT id, nombre, username, password_hash, numero_documento, celular, numero_cuenta, saldo_disponible, saldo_bloqueado
            FROM usuarios
            WHERE username = :username
        """)
        result = connection.execute(query, {"username": credenciales.username}).fetchone()

        if not result:
            raise HTTPException(status_code=400, detail="Usuario o contraseña incorrectos.")

        user_dict = dict(result._mapping)

        if not verify_password(credenciales.password, user_dict["password_hash"]):
            raise HTTPException(status_code=400, detail="Usuario o contraseña incorrectos.")

        token_fcm = (credenciales.fcm_token or "").strip()
        if token_fcm:
            try:
                connection.execute(
                    text("UPDATE usuarios SET fcm_token = :fcm_token WHERE id = :usuario_id"),
                    {"fcm_token": token_fcm, "usuario_id": user_dict["id"]},
                )
                connection.commit()
            except Exception as e:
                print(f"Error guardando fcm_token en login: {e}")

        return LoginResponse(
            token="fake-jwt-token-active",
            message="Login exitoso",
            usuario_id=user_dict["id"],
            nombre=user_dict["nombre"],
            numero_documento=user_dict.get("numero_documento"),
            celular=user_dict.get("celular"),
            numero_cuenta=user_dict.get("numero_cuenta"),
            saldo_disponible=float(user_dict.get("saldo_disponible") or 0.0),
            saldo_bloqueado=float(user_dict.get("saldo_bloqueado") or 0.0),
            tarjetas=[],
        )


@app.post("/api/register", response_model=RegisterResponse)
def registrar_usuario_1(user: RegisterRequest):
    return logica_registro(user)


@app.post("/api/auth/register", response_model=RegisterResponse)
def registrar_usuario_2(user: RegisterRequest):
    return logica_registro(user)


@app.post("/api/login", response_model=LoginResponse)
def iniciar_sesion_1(credenciales: LoginRequest):
    return logica_login(credenciales)


@app.post("/api/auth/login", response_model=LoginResponse)
def iniciar_sesion_2(credenciales: LoginRequest):
    return logica_login(credenciales)


@app.post("/api/usuarios/fcm-token", response_model=GenericResponse)
def endpoint_registrar_fcm_token(data: FcmTokenRequest, db: Session = Depends(get_db)):
    res = guardar_fcm_token_usuario(db=db, usuario_id=data.usuario_id, fcm_token=data.fcm_token)
    return GenericResponse(success=res["success"], message=res["message"])


@app.get("/api/usuarios/{usuario_id}/saldo")
def endpoint_obtener_saldo_usuario(usuario_id: int, db: Session = Depends(get_db)):
    return obtener_saldo_usuario(db=db, usuario_id=usuario_id)


@app.get("/api/recargas/datos-pago-movil", response_model=DatosPagoMovilResponse)
def obtener_datos_pago_movil():
    return DatosPagoMovilResponse(
        banco="Bancaribe",
        codigo_banco="0114",
        cedula="V30712545",
        telefono="04242754819",
        titular_instruccion="Realiza el Pago Móvil con estos datos y luego ingresa el monto y la referencia.",
    )


@app.post("/api/recargas/webhook")
def endpoint_recarga_webhook(data: RecargaWebhookRequest, db: Session = Depends(get_db)):
    return procesar_recarga_pasarela(
        db=db,
        referencia=data.referencia,
        cedula=data.cedula,
        telefono=data.telefono,
        monto_raw=data.monto,
        descripcion=data.descripcion,
        payload_crudo=data.payload_crudo,
    )


@app.post("/api/pasarela/recarga")
def endpoint_pasarela_recarga(data: RecargaWebhookRequest, db: Session = Depends(get_db)):
    return procesar_recarga_pasarela(
        db=db,
        referencia=data.referencia,
        cedula=data.cedula,
        telefono=data.telefono,
        monto_raw=data.monto,
        descripcion=data.descripcion,
        payload_crudo=data.payload_crudo,
    )


@app.get("/api/recargas/no-conciliadas")
def endpoint_listar_no_conciliadas(estado: Optional[str] = None, db: Session = Depends(get_db)):
    return listar_reportes_no_conciliados(db=db, estado=estado)


@app.post("/api/recargas/conciliar")
def endpoint_conciliar_reporte(data: ConciliarReporteRequest, db: Session = Depends(get_db)):
    return conciliar_reporte_manual(db=db, reporte_id=data.reporte_id, usuario_id=data.usuario_id)


@app.post("/api/transferencias/internas")
def endpoint_transferencia_interna(data: TransferenciaInternaRequest, db: Session = Depends(get_db)):
    return transferir_saldo_interno(
        db=db,
        usuario_origen_id=data.usuario_origen_id,
        ultimos_6_cuenta=data.ultimos_6_cuenta,
        cedula_destino=data.cedula_destino,
        telefono_destino=data.telefono_destino,
        monto_raw=data.monto,
        tipo=data.tipo,
        descripcion=data.descripcion,
    )


@app.post("/api/retiros/solicitar")
def endpoint_solicitar_retiro(data: SolicitudRetiroRequest, db: Session = Depends(get_db)):
    return solicitar_retiro(
        db=db,
        referencia=data.referencia,
        usuario_id=data.usuario_id,
        monto_raw=data.monto,
        descripcion=data.descripcion,
        comision_raw=data.comision if data.comision is not None else 8.0,
    )


@app.post("/api/retiros/resolver")
def endpoint_resolver_retiro(data: ResolucionRetiroRequest, db: Session = Depends(get_db)):
    return resolver_retiro(
        db=db,
        referencia=data.referencia,
        aprobado=data.aprobado,
        motivo=data.motivo,
    )


@app.post("/internal/hot-wallet/credits")
def endpoint_hot_wallet_credit(
    data: HotWalletCreditoRequest,
    x_internal_api_key: Optional[str] = Header(default=None),
):
    verificar_api_key_interna(x_internal_api_key)
    return acreditar_recarga_hot_wallet(
        usuario_id=data.usuario_id,
        numero_cuenta=data.numero_cuenta,
        referencia=data.referencia,
        monto_raw=data.monto,
        idempotency_key=data.idempotency_key,
        metadata=data.metadata,
    )


@app.post("/internal/hot-wallet/holds/create")
def endpoint_hot_wallet_hold_create(
    data: HotWalletHoldRequest,
    x_internal_api_key: Optional[str] = Header(default=None),
):
    verificar_api_key_interna(x_internal_api_key)
    return crear_hold_salida(
        usuario_id=data.usuario_id,
        hold_ref=data.hold_ref,
        monto_retiro_raw=data.monto_retiro,
        comision_raw=data.comision,
        canal=data.canal,
        idempotency_key=data.idempotency_key,
    )


@app.post("/internal/hot-wallet/holds/resolve")
def endpoint_hot_wallet_hold_resolve(
    data: HotWalletResolverHoldRequest,
    x_internal_api_key: Optional[str] = Header(default=None),
):
    verificar_api_key_interna(x_internal_api_key)
    return resolver_hold_salida(
        hold_ref=data.hold_ref,
        aprobado=data.aprobado,
        motivo=data.motivo,
    )


@app.get("/api/historial/{usuario_id}")
def endpoint_historial_usuario(usuario_id: int, db: Session = Depends(get_db)):
    return obtener_historial_usuario(db=db, usuario_id=usuario_id)


@app.get("/api/usuarios/{usuario_id}/historial")
def endpoint_historial_usuario_alias(usuario_id: int, db: Session = Depends(get_db)):
    return obtener_historial_usuario(db=db, usuario_id=usuario_id)