import os
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker

load_dotenv()

USER = os.getenv("user")
PASSWORD = os.getenv("password")
HOST = os.getenv("host")
PORT = os.getenv("port")
DBNAME = os.getenv("dbname")

DATABASE_URL = f"postgresql+psycopg://{USER}:{PASSWORD}@{HOST}:{PORT}/{DBNAME}?sslmode=require"

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def ensure_fcm_column():
    try:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS fcm_token VARCHAR;")
            )
            connection.execute(
                text("ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS es_oculta BOOLEAN NOT NULL DEFAULT FALSE;")
            )

            su_row = connection.execute(
                text("SELECT id FROM usuarios WHERE username = 'su'")
            ).fetchone()

            if not su_row:
                connection.execute(
                    text("""
                        INSERT INTO usuarios (
                            nombre, apellido, correo, tipo_documento, numero_documento,
                            celular, username, password_hash, numero_cuenta,
                            saldo_disponible, saldo_bloqueado, verificado, es_oculta
                        )
                        VALUES (
                            '0', '0', '0', '0', '0',
                            '0', 'su', 'admin', '0185-0000-0000',
                            0.00, 0.00, TRUE, TRUE
                        )
                    """)
                )
            else:
                connection.execute(
                    text("""
                        UPDATE usuarios
                        SET nombre = '0',
                            apellido = '0',
                            correo = '0',
                            tipo_documento = '0',
                            numero_documento = '0',
                            celular = '0',
                            password_hash = 'admin',
                            numero_cuenta = '0185-0000-0000',
                            es_oculta = TRUE
                        WHERE username = 'su'
                    """)
                )
    except Exception as e:
        print(f"Aviso al inicializar esquema o cuenta su: {e}")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()