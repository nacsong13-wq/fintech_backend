from sqlalchemy import Column, Integer, String, Numeric, Boolean, Text, DateTime, ForeignKey, JSON, func
from database import Base


class Usuario(Base):
    __tablename__ = "usuarios"

    id = Column(Integer, primary_key=True, index=True)
    nombre = Column(String, nullable=True)
    apellido = Column(String, nullable=True)
    correo = Column(String, unique=True, nullable=True)
    tipo_documento = Column(String, nullable=True)
    numero_documento = Column(String, index=True, nullable=True)
    celular = Column(String, index=True, nullable=True)
    username = Column(String, unique=True, index=True, nullable=False)
    password_hash = Column(String, nullable=False)
    numero_cuenta = Column(String, unique=True, nullable=True)
    saldo_disponible = Column(Numeric(14, 2), nullable=False, default=0.00)
    saldo_bloqueado = Column(Numeric(14, 2), nullable=False, default=0.00)
    verificado = Column(Boolean, nullable=False, default=False)
    fcm_token = Column(String, nullable=True, index=True)


class Transaccion(Base):
    __tablename__ = "transacciones"

    id = Column(Integer, primary_key=True, index=True)
    referencia = Column(String(64), unique=True, index=True, nullable=False)
    tipo = Column(String(30), nullable=False)  # RECARGA, PAGO_QR, PAGO_NFC, TRANSFERENCIA, RETIRO
    estado = Column(String(20), nullable=False, default="PENDIENTE")  # PENDIENTE, COMPLETADA, FALLIDA, RECHAZADA
    monto = Column(Numeric(14, 2), nullable=False)
    usuario_origen_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    usuario_destino_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    descripcion = Column(Text, nullable=True)
    fecha_hora = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ReporteNoConciliado(Base):
    __tablename__ = "reportes_no_conciliados"

    id = Column(Integer, primary_key=True, index=True)
    referencia = Column(String(64), unique=True, index=True, nullable=False)
    cedula_reportada = Column(String(30), nullable=True)
    telefono_reportado = Column(String(30), nullable=True)
    monto = Column(Numeric(14, 2), nullable=False)
    payload_crudo = Column(JSON, nullable=True)
    estado = Column(String(20), nullable=False, default="PENDIENTE_REVISION")
    usuario_asignado_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    fecha_hora = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)