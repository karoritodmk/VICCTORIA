import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from typing import List

from db.database import get_db
from models.usuario import Usuario
from models.rol import Rol
from schemas.usuario import UsuarioCreate, UsuarioUpdate, UsuarioResponse
from services import usuario_service as services
from core.security import get_current_active_user, require_coordinador, hash_password
from services.gestion_coordinadores_service import MSG_PRINCIPAL_PROTEGIDO
from services import usuario_service as services, carga_masiva_service
router = APIRouter()


def _es_coordinador(usuario: Usuario) -> bool:
    return (usuario.rol.nombre_rol or "").strip().lower() == "coordinador" if usuario.rol else False


def _exigir_principal(usuario_actual: Usuario, detalle: str) -> None:
    """Gestionar coordinadores (crear / editar / desactivar) es exclusivo de
    los coordinadores principales. Se valida AQUÍ, y no solo en la pantalla,
    porque estos endpoints se pueden llamar directo, sin pasar por la app."""
    if not usuario_actual.es_coordinador_principal:
        raise HTTPException(status_code=403, detail=detalle)


@router.get("/", response_model=List[UsuarioResponse], tags=["Usuarios"])
def listar_usuarios(
    db: Session = Depends(get_db),
    usuario_actual: Usuario = Depends(get_current_active_user),
):
    return services.obtener_usuarios(db)


@router.post("/", response_model=UsuarioResponse, status_code=status.HTTP_201_CREATED, tags=["Usuarios"])
def guardar_usuario(
    usuario: UsuarioCreate,
    db: Session = Depends(get_db),
    usuario_actual: Usuario = Depends(require_coordinador),
):
    # Crear una cuenta con rol "coordinador" solo lo puede hacer un
    # coordinador principal. (Instructores y aprendices: igual que antes.)
    rol_destino = db.query(Rol).filter(Rol.id_rol == usuario.id_rol).first()
    if rol_destino and (rol_destino.nombre_rol or "").strip().lower() == "coordinador":
        _exigir_principal(usuario_actual, "Solo un coordinador principal puede crear coordinadores.")
    try:
        return services.crear_usuario(db, usuario)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail="Error de Integridad: el número de documento o alguno de los correos ya existe, o alguna de las llaves foráneas no es válida.",
        )


@router.put("/{id_usuario}", response_model=UsuarioResponse, tags=["Usuarios"])
def modificar_usuario(
    id_usuario: int,
    usuario_actualizado: UsuarioUpdate,
    db: Session = Depends(get_db),
    usuario_actual: Usuario = Depends(get_current_active_user),
):
    # Un usuario puede editar su propia información; solo un coordinador
    # puede editar a otros.
    es_coordinador = _es_coordinador(usuario_actual)
    if not es_coordinador and usuario_actual.id_usuario != id_usuario:
        raise HTTPException(status_code=403, detail="No tienes permisos para editar este usuario.")

    objetivo = db.query(Usuario).filter(Usuario.id_usuario == id_usuario).first()
    if not objetivo:
        raise HTTPException(status_code=404, detail="No se encontró el Usuario que deseas modificar")
    es_propio = objetivo.id_usuario == usuario_actual.id_usuario
    objetivo_es_coordinador = _es_coordinador(objetivo)

    # Editar a OTRO coordinador (incluido desactivarlo) es solo de un principal.
    if objetivo_es_coordinador and not es_propio:
        _exigir_principal(usuario_actual, "Solo un coordinador principal puede editar a otros coordinadores.")

    datos_actualizados = usuario_actualizado.model_dump(exclude_unset=True)
    if not es_coordinador or es_propio:
        # Un usuario normal no puede reactivarse/desactivarse a sí mismo, y
        # nadie se desactiva a sí mismo (así nunca nos quedamos sin
        # coordinador principal activo).
        datos_actualizados.pop("estado", None)

    # Un coordinador principal está protegido: no se desactiva por esta vía
    # (misma regla que en gestion_coordinadores_service). Primero se le quita
    # el permiso desde Gestión > Coordinadores.
    nuevo_estado = (datos_actualizados.get("estado") or "").strip().lower()
    if objetivo_es_coordinador and nuevo_estado and nuevo_estado != "activo":
        if objetivo.es_coordinador_principal:
            raise HTTPException(status_code=409, detail=MSG_PRINCIPAL_PROTEGIDO)
        datos_actualizados["es_coordinador_principal"] = False

    db_usuario = services.actualizar_usuario(db, id_usuario, datos_actualizados)
    return db_usuario


@router.delete("/{id_usuario}", tags=["Usuarios"])
def borrar_usuario(
    id_usuario: int,
    db: Session = Depends(get_db),
    usuario_actual: Usuario = Depends(require_coordinador),
):
    objetivo = db.query(Usuario).filter(Usuario.id_usuario == id_usuario).first()
    if not objetivo:
        raise HTTPException(status_code=404, detail="No se encontró el Usuario que deseas eliminar")

    if objetivo.id_usuario == usuario_actual.id_usuario:
        raise HTTPException(status_code=400, detail="No puedes eliminar tu propia cuenta.")

    # Desde estas pantallas solo se eliminan aprendices e instructores. Las
    # cuentas de coordinador no se borran por aquí.
    rol = (objetivo.rol.nombre_rol or "").strip().lower() if objetivo.rol else ""
    if rol not in ("aprendiz", "instructor"):
        raise HTTPException(status_code=403, detail="Solo se pueden eliminar cuentas de aprendices e instructores.")

    try:
        services.eliminar_usuario(db, id_usuario)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail="No se puede eliminar: la cuenta todavía tiene información que depende de ella.",
        )
    return {"message": f"Usuario con ID {id_usuario} eliminado correctamente"}


def generar_password_temporal(numero_documento: str) -> str:
    """Contraseña temporal para aprendices cargados por CSV: cumple la
    política de seguridad (mayúscula, minúscula, número, especial) sin
    dejar de ser fácil de comunicar. El aprendiz debe cambiarla luego."""
    return f"Sena@{numero_documento}"

def require_coordinador_o_instructor(
    usuario_actual: Usuario = Depends(get_current_active_user),
) -> Usuario:
    rol = (usuario_actual.rol.nombre_rol or "").strip().lower() if usuario_actual.rol else ""
    if rol not in ("coordinador", "instructor"):
        raise HTTPException(status_code=403, detail="No tienes permisos para cargar aprendices.")
    return usuario_actual


@router.post("/carga-masiva", tags=["Usuarios"])
def cargar_aprendices_desde_archivo(
    id_ficha: int = Form(...),
    archivo: UploadFile = File(...),
    db: Session = Depends(get_db),
    usuario_actual: Usuario = Depends(require_coordinador_o_instructor),
):
    return carga_masiva_service.procesar_archivo(db, id_ficha, archivo)

