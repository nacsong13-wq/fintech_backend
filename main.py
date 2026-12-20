from fastapi import FastAPI, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, List, Any, Dict
from datetime import datetime
from sqlalchemy import text
from sqlalchemy.orm import Session
from passlib.context import CryptContext
import random
import re

from database import engine, ensure_fcm_column, get_db
from models import Base
from ledger_service import (
    obtener_saldo_usuario,
    procesar_recarga_pasarela,
    transferir_saldo_interno,
    solicitar_retiro,
    resolver_retiro,
    obtener_historial_usuario,
    guardar_fcm_token_usuario,
)

app = FastAPI(title="Fintech API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


@app.on_event("startup")
def on_startup():
    try:
        Base.metadata.create_all(bind=engine)
    except Exception as e:
        print(f"Error creando tablas en startup: {e}")
    ensure_fcm_column()


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    if not hashed_password:
        return False
    if hashed_password.startswith("$"):
        try:
            return pwd_context.verify(plain_password, hashed_password)
        except Exception:
            return plain_password == hashed_password
    return plain_password == hashed_password


def _normalizar_numero_cuenta(numero_cuenta: Optional[str]) -> Optional[str]:
    if not numero_cuenta:
        return None
    limpio = numero_cuenta.strip()
    if re.match(r"^\d{4}-\d{4}-\d{4}$", limpio):
        return limpio
    solo_digitos = "".join(ch for ch in limpio if ch.isdigit())
    if len(solo_digitos) == 12:
        return f"{solo_digitos[0:4]}-{solo_digitos[4:8]}-{solo_digitos[8:12]}"
    return limpio


def _generar_numero_cuenta_unico(connection) -> str:
    while True:
        bloque1 = random.randint(1000, 9999)
        bloque2 = random.randint(1000, 9999)
        bloque3 = random.randint(1000, 9999)
        candidata = f"{bloque1}-{bloque2}-{bloque3}"
        existe = connection.execute(
            text("SELECT id FROM usuarios WHERE numero_cuenta = :nc"),
            {"nc": candidata},
        ).fetchone()
        if not existe:
            return candidata


class RegistroRequest(BaseModel):
    nombre: str
    apellido: Optional[str] = ""
    correo: Optional[str] = None
    tipo_documento: Optional[str] = "V"
    numero_documento: Optional[str] = None
    celular: Optional[str] = None
    username: Optional[str] = None
    password: str
    numero_cuenta: Optional[str] = None
    fcm_token: Optional[str] = None


class LoginRequest(BaseModel):
    username: str
    password: str
    fcm_token: Optional[str] = None


class FcmTokenRequest(BaseModel):
    usuario_id: int
    fcm_token: str


class RecargaPasarelaRequest(BaseModel):
    referencia: str
    cedula: str
    telefono: str
    monto: float
    descripcion: Optional[str] = None
    payload_crudo: Optional[Dict[str, Any]] = None


class TransferenciaInternaRequest(BaseModel):
    usuario_origen_id: int
    ultimos_6_cuenta: str
    cedula_destino: str
    telefono_destino: str
    monto: float
    tipo: Optional[str] = "TRANSFERENCIA"
    descripcion: Optional[str] = None


class RetiroSolicitarRequest(BaseModel):
    referencia: str
    usuario_id: int
    monto: float
    descripcion: Optional[str] = None


class RetiroResolverRequest(BaseModel):
    referencia: str
    aprobado: bool
    motivo: Optional[str] = None


class TarjetaResponse(BaseModel):
    id: int
    banco: Optional[str] = "Emy"
    numero_enmascarado: str
    fecha_exp: str
    nfc_habilitado: bool
    compras_web_habilitadas: bool


class LoginResponse(BaseModel):
    token: str
    message: str
    usuario_id: int
    nombre: str
    numero_documento: Optional[str] = None
    celular: Optional[str] = None
    numero_cuenta: Optional[str] = None
    saldo_disponible: float = 0.0
    saldo_bloqueado: float = 0.0
    tarjetas: List[TarjetaResponse] = []


class TransaccionItem(BaseModel):
    id: int
    tipo: str
    estado: str
    direccion: str
    descripcion: str
    monto: float
    fecha_hora: str
    referencia: str
    remitente_nombre: Optional[str] = ""


def logica_registro(datos: RegistroRequest):
    if not engine:
        raise HTTPException(status_code=500, detail="Base de datos no conectada.")

    username_limpio = (datos.username or "").strip()
    if not username_limpio:
        base_user = (datos.correo or datos.nombre or "usuario").split("@")[0]
        base_user = re.sub(r"[^a-zA-Z0-9_]", "", base_user).lower() or "usuario"
        username_limpio = f"{base_user}_{random.randint(100, 999)}"

    if username_limpio.lower() == "su":
        raise HTTPException(status_code=400, detail="Nombre de usuario reservado.")

    correo_limpio = (datos.correo or "").strip() or None

    with engine.connect() as connection:
        existing_user = connection.execute(
            text("SELECT id FROM usuarios WHERE username = :username"),
            {"username": username_limpio},
        ).fetchone()
        if existing_user:
            raise HTTPException(status_code=400, detail="El nombre de usuario ya existe.")

        if correo_limpio:
            existing_email = connection.execute(
                text("SELECT id FROM usuarios WHERE correo = :correo"),
                {"correo": correo_limpio},
            ).fetchone()
            if existing_email:
                raise HTTPException(status_code=400, detail="El correo ya está registrado.")

        numero_cuenta_final = _normalizar_numero_cuenta(datos.numero_cuenta)
        if not numero_cuenta_final:
            numero_cuenta_final = _generar_numero_cuenta_unico(connection)
        else:
            existe_nc = connection.execute(
                text("SELECT id FROM usuarios WHERE numero_cuenta = :nc"),
                {"nc": numero_cuenta_final},
            ).fetchone()
            if existe_nc:
                numero_cuenta_final = _generar_numero_cuenta_unico(connection)

        hashed_pwd = hash_password(datos.password)
        fcm_limpio = (datos.fcm_token or "").strip() or None

        insert_query = text("""
            INSERT INTO usuarios (
                nombre, apellido, correo, tipo_documento, numero_documento,
                celular, username, password_hash, numero_cuenta,
                saldo_disponible, saldo_bloqueado, verificado, es_oculta, fcm_token
            )
            VALUES (
                :nombre, :apellido, :correo, :tipo_documento, :numero_documento,
                :celular, :username, :password_hash, :numero_cuenta,
                0.00, 0.00, FALSE, FALSE, :fcm_token
            )
            RETURNING id, nombre, numero_documento, celular, numero_cuenta, saldo_disponible, saldo_bloqueado
        """)

        try:
            row = connection.execute(
                insert_query,
                {
                    "nombre": datos.nombre.strip(),
                    "apellido": (datos.apellido or "").strip(),
                    "correo": correo_limpio,
                    "tipo_documento": (datos.tipo_documento or "V").strip(),
                    "numero_documento": (datos.numero_documento or "").strip(),
                    "celular": (datos.celular or "").strip(),
                    "username": username_limpio,
                    "password_hash": hashed_pwd,
                    "numero_cuenta": numero_cuenta_final,
                    "fcm_token": fcm_limpio,
                },
            ).fetchone()
            connection.commit()
        except Exception as e:
            connection.rollback()
            raise HTTPException(status_code=400, detail=f"Error registrando usuario: {str(e)}")

        user_dict = dict(row._mapping)
        return LoginResponse(
            token="fake-jwt-token-active",
            message="Registro exitoso",
            usuario_id=user_dict["id"],
            nombre=user_dict["nombre"],
            numero_documento=user_dict.get("numero_documento"),
            celular=user_dict.get("celular"),
            numero_cuenta=user_dict.get("numero_cuenta"),
            saldo_disponible=float(user_dict.get("saldo_disponible") or 0.0),
            saldo_bloqueado=float(user_dict.get("saldo_bloqueado") or 0.0),
            tarjetas=[],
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


@app.post("/api/registro", response_model=LoginResponse)
def registro_api(datos: RegistroRequest):
    return logica_registro(datos)


@app.post("/api/auth/registro", response_model=LoginResponse)
def auth_registro_api(datos: RegistroRequest):
    return logica_registro(datos)


@app.post("/api/login", response_model=LoginResponse)
def login_api(credenciales: LoginRequest):
    return logica_login(credenciales)


@app.post("/api/auth/login", response_model=LoginResponse)
def auth_login_api(credenciales: LoginRequest):
    return logica_login(credenciales)


@app.post("/api/usuarios/fcm-token")
def registrar_fcm_token_api(datos: FcmTokenRequest, db: Session = Depends(get_db)):
    return guardar_fcm_token_usuario(
        db=db,
        usuario_id=datos.usuario_id,
        fcm_token=datos.fcm_token,
    )


@app.get("/api/usuarios/{usuario_id}/saldo")
def api_obtener_saldo(usuario_id: int, db: Session = Depends(get_db)):
    return obtener_saldo_usuario(db=db, usuario_id=usuario_id)


@app.get("/api/usuarios/{usuario_id}/historial", response_model=List[TransaccionItem])
def api_obtener_historial(usuario_id: int, db: Session = Depends(get_db)):
    return obtener_historial_usuario(db=db, usuario_id=usuario_id)


@app.post("/api/pasarela/recarga")
def api_pasarela_recarga(datos: RecargaPasarelaRequest, db: Session = Depends(get_db)):
    return procesar_recarga_pasarela(
        db=db,
        referencia=datos.referencia,
        cedula=datos.cedula,
        telefono=datos.telefono,
        monto_raw=datos.monto,
        descripcion=datos.descripcion,
        payload_crudo=datos.payload_crudo,
    )


@app.post("/api/transferencias/internas")
def api_transferencia_interna(datos: TransferenciaInternaRequest, db: Session = Depends(get_db)):
    return transferir_saldo_interno(
        db=db,
        usuario_origen_id=datos.usuario_origen_id,
        ultimos_6_cuenta=datos.ultimos_6_cuenta,
        cedula_destino=datos.cedula_destino,
        telefono_destino=datos.telefono_destino,
        monto_raw=datos.monto,
        tipo=datos.tipo or "TRANSFERENCIA",
        descripcion=datos.descripcion,
    )


@app.post("/api/retiros/solicitar")
def api_retiro_solicitar(datos: RetiroSolicitarRequest, db: Session = Depends(get_db)):
    return solicitar_retiro(
        db=db,
        referencia=datos.referencia,
        usuario_id=datos.usuario_id,
        monto_raw=datos.monto,
        descripcion=datos.descripcion,
    )


@app.post("/api/retiros/resolver")
def api_retiro_resolver(datos: RetiroResolverRequest, db: Session = Depends(get_db)):
    return resolver_retiro(
        db=db,
        referencia=datos.referencia,
        aprobado=datos.aprobado,
        motivo=datos.motivo,
    )


@app.get("/")
def root():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}