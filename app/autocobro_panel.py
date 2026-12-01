"""Autocobro, F4: el panel del colaborador (spec autocobranza §3 pasos 1-2, §6 permisos, §7 techo).

Crear el plan, sacar la liga (copiarla o mandarla por WhatsApp), ver el estado y, ya con la tarjeta
registrada, pausar, reanudar, cancelar o ajustar DENTRO de lo que el cliente aceptó. Nada aquí habla con
Stripe ni cobra: el alta la cierra `app/autocobro_publico.py` y el cobro es del motor (F5).

Decisiones que sostienen el módulo:
- El token solo existe al crear o reenviar la liga: se pinta en esa respuesta (sin caché) y no se puede
  volver a leer, porque en la base solo vive su hash. ¿Se perdió? Se genera otra y la anterior muere.
- Alcance: un plan es de la oficina de su cliente. Lo ve y lo mueve quien lo creó, un titular de la
  cartera del cliente o un admin de esa oficina. De otra oficina responde igual que «no existe».
- El techo (§7): el colaborador puede BAJAR el monto por cargo y mover el día (1-28). Subir el monto,
  subir el total o cambiar la periodicidad exige que el cliente acepte otra vez: aquí no hay forma de
  hacerlo, se cancela y se crea un plan nuevo con su liga.
- Cada acción deja rastro en la bitácora con usuario y plan; ninguno lleva datos de tarjeta.
- Nace apagado (`AUTOCOBRO_PANEL=1` lo enciende): la liga pide la tarjeta bajo los términos v1, y la spec
  (§9) pide que un abogado los revise antes de la primera liga a un cliente real. Apagado, cada ruta
  contesta 404 antes de mirar la sesión, como si no existiera, y `/cobros/nuevo` no lo enlaza.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta
from uuid import uuid4

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlmodel import Session, select

from app import autocobro, cartera, messaging, ventana
from app.audit import log_admin
from app.auth import alcance, is_admin
from app.config import settings
from app.db import get_session
from app.dinero import MONTO_MIN_CENTAVOS, formato_monto, parse_monto
from app.models import Client, ConsentimientoCobro, Direction, Message, PlanCobro, utcnow
from app.stripe_client import llave_secreta_configurada
from app.templating import BUSINESS_TZ, templates
from app.utils import mask_phone, normalize_phone

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_CONCEPTO = 300
MAX_NOMBRE = 200
MAX_CARGOS = 60
MAX_LISTA = 100
HORIZONTE_INICIO = timedelta(days=366)
ESTADOS_VIVOS = ("borrador", "esperando_cliente", "activo", "pausado", "requiere_accion")
ESTADOS_CON_TARJETA = ("activo", "pausado", "requiere_accion")

# Código -> texto. La ruta devuelve códigos y la plantilla los traduce (mismo criterio que cobro_manual):
# nada del cliente llega al HTML sin pasar por aquí.
ERRORES = {
    "telefono": "Escribe un teléfono válido (10 dígitos o con lada).",
    "nombre": "Este cliente no está registrado: escribe su nombre para registrarlo.",
    "otra-oficina": "Ese teléfono ya pertenece a otra oficina. No se puede cobrar desde aquí.",
    "inhabilitado": "Ese cliente está bloqueado. Desbloquéalo en su ficha antes de cobrarle.",
    "ajeno": "Ese cliente está en la cartera de otro colaborador. Pídele que cree el plan, o hazlo un admin.",
    "concepto": "Escribe el servicio que se cobra: es lo que ve el cliente.",
    "monto": "El monto por cargo no es válido. Escríbelo así: 1,250.00",
    "monto-minimo": "El monto por cargo es menor al mínimo que acepta Stripe.",
    "monto-maximo": "El monto por cargo pasa del máximo permitido por cobro.",
    "total": "El monto total no es válido. Escríbelo así: 12,000.00",
    "total-menor": "El total no puede ser menor que un cargo.",
    "cargos": f"El plan no puede pasar de {MAX_CARGOS} cargos. Sube el monto por cargo o baja el total.",
    "periodicidad": "Elige mensual o quincenal.",
    "dia": "El día de cobro va del 1 al 28 (febrero no tiene 30).",
    "fecha": "La fecha de inicio debe ser de hoy a un año, con formato válido.",
    "sin-stripe": "Stripe no está configurado: no se generó nada.",
    "sin-llave-publica": "Falta STRIPE_PUBLISHABLE_KEY en la configuración: el cliente no vería el formulario. No se generó nada.",
    "sin-url-publica": "Falta PUBLIC_BASE_URL en la configuración: la liga saldría rota. No se generó nada.",
    "plan-vivo": "Este cliente ya tiene un plan vivo con ese servicio. Cancélalo antes de crear otro.",
    "no-aplica": "Esa acción no aplica al estado actual del plan.",
    "fuera-del-techo": "Eso sube lo que el cliente aceptó. Cancela el plan y crea uno nuevo para que lo acepte otra vez.",
    "sin-consentimiento": "El plan no tiene mandato vigente: no hay nada que ajustar.",
    "ventana": "La ventana de 24 h de WhatsApp está cerrada: el mensaje no salió. Copia la liga y mándala tú.",
    "whatsapp": "WhatsApp no aceptó el mensaje. Copia la liga y mándala tú.",
    "interno": "No se pudo guardar. Intenta de nuevo; si sigue, avisa al administrador.",
}
OK = {
    "pausado": "Plan pausado: no se generarán cobros hasta reanudarlo.",
    "reanudado": "Plan reanudado.",
    "cancelado": "Plan cancelado y mandato cerrado.",
    "ajustado": "Plan ajustado dentro de lo que el cliente aceptó.",
    "enviada": "Liga enviada por WhatsApp.",
}


def _current_user(request: Request) -> str | None:
    return request.session.get("user")


def _apagado() -> bool:
    """Perilla del panel (`settings.autocobro_panel`). Cada ruta la mira primero: apagado no hay nada
    que crear, ligar ni mover, ni siquiera para un admin."""
    return not settings.autocobro_panel


def _hoy() -> date:
    return datetime.now(BUSINESS_TZ).date()


def _no_store(respuesta: Response) -> Response:
    """La respuesta que trae el token no se guarda en caché ni en el historial compartido."""
    respuesta.headers["Cache-Control"] = "no-store"
    respuesta.headers["Pragma"] = "no-cache"
    return respuesta


def url_liga(request: Request, token: str) -> str:
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return f"{base}/autocobro/{token}"


def mensaje_liga(proveedor: str, plan: PlanCobro, url: str) -> str:
    cargos = math.ceil(plan.monto_total_centavos / plan.monto_centavos)
    return (
        f"💳 {proveedor} te manda la liga para registrar tu tarjeta y autorizar el cobro de {plan.concepto}.\n"
        f"{cargos} cargo(s) de {formato_monto(plan.monto_centavos)}, en total {formato_monto(plan.monto_total_centavos)}. "
        "Lee las condiciones en la liga: no se cobra nada hasta que las aceptes.\n"
        f"Vence en 72 horas: {url}"
    )


# ---------------------------------------------------------------------------
# Permisos y consultas: la oficina del cliente manda
# ---------------------------------------------------------------------------


def _puede_mover(session: Session, user: str, plan: PlanCobro, cliente: Client | None) -> bool:
    """El plan es de la oficina de su cliente; lo mueve su autor, un titular de la cartera o un admin."""
    if cliente is None or not alcance(user).alcanza(cliente.office_id):
        return False
    return is_admin(user) or plan.creado_por == user or cartera.es_mio(session, plan.phone, user)


def _puede_crear_para(user: str, duenos: set[str]) -> bool:
    """Cliente sin titular: cualquiera de la oficina. Con titular: sus titulares o un admin."""
    return not duenos or user in duenos or is_admin(user)


def _planes_visibles(session: Session, user: str) -> list[tuple[PlanCobro, Client]]:
    vista = alcance(user)
    consulta = vista.filtrar(
        select(PlanCobro, Client).join(Client, Client.phone == PlanCobro.phone), Client.office_id
    ).where(PlanCobro.habilitado == True)  # noqa: E712
    # Solo planes de autocobro: los demás PlanCobro (si algún día los hay) no llevan monto total.
    consulta = consulta.where(PlanCobro.monto_total_centavos.is_not(None))  # type: ignore[union-attr]
    if not is_admin(user):
        consulta = consulta.where(
            (PlanCobro.creado_por == user) | PlanCobro.phone.in_(cartera.telefonos_de(user))  # type: ignore[union-attr]
        )
    filas = session.exec(consulta.order_by(PlanCobro.created_at.desc()).limit(MAX_LISTA)).all()  # type: ignore[union-attr]
    return [(p, c) for p, c in filas]


def _plan_para_accion(session: Session, user: str, plan_id: int) -> tuple[PlanCobro, Client] | None:
    plan = session.get(PlanCobro, plan_id)
    if plan is None or plan.monto_total_centavos is None or not plan.habilitado:
        return None
    cliente = session.get(Client, plan.phone)
    if not _puede_mover(session, user, plan, cliente):
        logger.warning("Acción sobre el plan %s rechazada para %s", plan_id, user)
        return None
    return plan, cliente


def _consentimiento_vigente(session: Session, plan: PlanCobro) -> ConsentimientoCobro | None:
    if plan.consentimiento_id is None:
        return None
    c = session.get(ConsentimientoCobro, plan.consentimiento_id)
    return c if c is not None and c.revocado_at is None else None


def _fila(session: Session, plan: PlanCobro, cliente: Client) -> dict:
    c = _consentimiento_vigente(session, plan)
    return {
        "plan": plan, "cliente": cliente, "consentimiento": c,
        "cargos": math.ceil(plan.monto_total_centavos / plan.monto_centavos) if plan.monto_centavos else 0,
        "puede_ligar": plan.estado in autocobro.ESTADOS_PLAN_CON_LIGA,
        "con_tarjeta": plan.estado in ESTADOS_CON_TARJETA,
        "puede_cancelar": plan.estado in ESTADOS_VIVOS,
    }


def _contexto(request: Request, user: str, **extra) -> dict:
    with get_session() as session:
        filas = [_fila(session, p, c) for p, c in _planes_visibles(session, user)]
        session.expunge_all()
    contexto = {
        "request": request, "user": user, "errores": ERRORES, "oks": OK, "filas": filas,
        "formato_monto": formato_monto, "es_admin": is_admin(user), "hoy": _hoy().isoformat(),
        "token_form": uuid4().hex, "form": {}, "err": "", "ok": "", "liga": None,
    }
    contexto.update(extra)
    return contexto


def _pagina(request: Request, user: str, status: int = 200, **extra):
    return _no_store(templates.TemplateResponse(
        request, "autocobro_planes.html", _contexto(request, user, **extra), status_code=status))


def _volver(ok: str = "", err: str = "") -> RedirectResponse:
    destino = "/planes-autocobro"
    if ok:
        destino += f"?ok={ok}"
    elif err:
        destino += f"?err={err}"
    return RedirectResponse(destino, status_code=303)


def _problema_de_entorno() -> str | None:
    if not llave_secreta_configurada():
        return "sin-stripe"
    if not settings.stripe_publishable_key:
        return "sin-llave-publica"
    if not settings.public_base_url:
        return "sin-url-publica"
    return None


# ---------------------------------------------------------------------------
# Lista y alta del plan
# ---------------------------------------------------------------------------


@router.get("/planes-autocobro")
def lista(request: Request, ok: str = "", err: str = "", phone: str = ""):
    if _apagado():
        return Response(status_code=404)
    user = _current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    form = {"phone": normalize_phone(phone)} if phone else {}
    return _pagina(request, user, ok=ok if ok in OK else "", err=err if err in ERRORES else "", form=form)


def _validar_plan(monto: str, total: str, periodicidad: str, dia: str, inicio: str, concepto: str):
    """(datos, código de error). Todo se corta ANTES de escribir nada."""
    texto = concepto.strip()[:MAX_CONCEPTO]
    if not texto:
        return None, "concepto"
    try:
        cargo = parse_monto(monto)
    except ValueError:
        return None, "monto"
    if cargo < MONTO_MIN_CENTAVOS:
        return None, "monto-minimo"
    if cargo > settings.cobro_monto_maximo_centavos:
        return None, "monto-maximo"
    try:
        suma = parse_monto(total)
    except ValueError:
        return None, "total"
    if suma < cargo:
        return None, "total-menor"
    if math.ceil(suma / cargo) > MAX_CARGOS:
        return None, "cargos"
    if periodicidad not in autocobro.PERIODICIDADES:
        return None, "periodicidad"
    try:
        dia_n = int(dia)
    except ValueError:
        return None, "dia"
    if not 1 <= dia_n <= 28:
        return None, "dia"
    try:
        desde = date.fromisoformat(inicio)
    except ValueError:
        return None, "fecha"
    if desde < _hoy() or desde > _hoy() + HORIZONTE_INICIO:
        return None, "fecha"
    return {"concepto": texto, "cargo": cargo, "total": suma, "periodicidad": periodicidad,
            "dia": dia_n, "desde": desde}, None


@router.post("/planes-autocobro")
def crear(
    request: Request,
    phone: str = Form(""),
    name: str = Form(""),
    concepto: str = Form(""),
    monto: str = Form(""),
    total: str = Form(""),
    periodicidad: str = Form("mensual"),
    dia: str = Form(""),
    inicio: str = Form(""),
):
    if _apagado():
        return Response(status_code=404)
    user = _current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    form = {"phone": phone.strip(), "name": name.strip(), "concepto": concepto.strip(), "monto": monto.strip(),
            "total": total.strip(), "periodicidad": periodicidad, "dia": dia.strip(), "inicio": inicio.strip()}

    def error(codigo: str):
        # Se pinta en la misma página (no redirige) para no perder lo que el colaborador tecleó.
        return _pagina(request, user, 422, err=codigo, form=form)

    canonico = normalize_phone(phone)
    if not canonico:
        return error("telefono")
    form["phone"] = canonico
    datos, codigo = _validar_plan(monto, total, periodicidad, dia, inicio, concepto)
    if codigo:
        return error(codigo)
    entorno = _problema_de_entorno()
    if entorno:
        return error(entorno)

    vista = alcance(user)
    nombre = name.strip()[:MAX_NOMBRE]
    alta = False
    with get_session() as session:
        cliente = session.get(Client, canonico)
        if cliente is not None and not vista.alcanza(cliente.office_id):
            # El teléfono es la llave: un cliente es de UNA oficina; cobrarle desde otra mezclaría dos libros.
            return error("otra-oficina")
        if cliente is not None and not cliente.habilitado:
            return error("inhabilitado")
        if cliente is None:
            if not nombre:
                return error("nombre")
            cliente = Client(phone=canonico, name=nombre, office_id=vista.office_id, origen="autocobro")
            session.add(cliente)
            session.commit()
            alta = True
        duenos = cartera.duenos(session, canonico)
        if not _puede_crear_para(user, duenos):
            return error("ajeno")
        if session.exec(select(PlanCobro).where(
            PlanCobro.phone == canonico, PlanCobro.concepto == datos["concepto"],
            PlanCobro.estado.in_(ESTADOS_VIVOS), PlanCobro.habilitado == True,  # noqa: E712
        )).first() is not None:
            # También es el candado del doble clic: el segundo envío encuentra el plan del primero.
            return error("plan-vivo")
        if not duenos:
            # Cliente sin titular: entra a la cartera de quien lo da de alta (misma regla que el cobro manual).
            cartera.agregar(session, canonico, user, por=user)
        proveedor = autocobro.proveedor_de(session, PlanCobro(phone=canonico))
        plan = PlanCobro(
            phone=canonico, concepto=datos["concepto"], monto_centavos=datos["cargo"],
            monto_total_centavos=datos["total"], saldo_pendiente_centavos=datos["total"],
            cargos_previstos=math.ceil(datos["total"] / datos["cargo"]), periodicidad=datos["periodicidad"],
            dia_cobro=datos["dia"], fecha_inicio=datos["desde"], estado="borrador", creado_por=user,
        )
        session.add(plan)
        session.flush()
        try:
            _liga, token = autocobro.crear_liga(session, plan, user)
        except ValueError:
            session.rollback()
            return error("interno")
        session.commit()
        plan_id = plan.id
        session.refresh(plan)
        texto = mensaje_liga(proveedor, plan, url_liga(request, token))
        url = url_liga(request, token)
    if alta:
        log_admin(user, "cliente:alta", f"{canonico} · {nombre}")
    log_admin(user, "autocobro:plan-creado", f"#{plan_id} {mask_phone(canonico)} {datos['cargo']}/{datos['total']}")
    return _pagina(request, user, liga={"plan_id": plan_id, "url": url, "mensaje": texto, "phone": canonico,
                                        "concepto": datos["concepto"]})


# ---------------------------------------------------------------------------
# Liga: regenerar y enviar
# ---------------------------------------------------------------------------


def _regenerar(request: Request, user: str, plan_id: int):
    """(liga_dict, código de error). La liga anterior queda muerta por `crear_liga`."""
    with get_session() as session:
        hallado = _plan_para_accion(session, user, plan_id)
        if hallado is None:
            return None, "404"
        plan, _cliente = hallado
        if plan.estado not in autocobro.ESTADOS_PLAN_CON_LIGA:
            return None, "no-aplica"
        entorno = _problema_de_entorno()
        if entorno:
            return None, entorno
        try:
            _liga, token = autocobro.crear_liga(session, plan, user)
        except ValueError:
            session.rollback()
            return None, "no-aplica"
        session.commit()
        session.refresh(plan)
        url = url_liga(request, token)
        proveedor = autocobro.proveedor_de(session, plan)
        liga = {"plan_id": plan.id, "url": url, "mensaje": mensaje_liga(proveedor, plan, url),
                "phone": plan.phone, "concepto": plan.concepto}
    return liga, None


@router.post("/planes-autocobro/{plan_id}/liga")
def nueva_liga(request: Request, plan_id: int):
    if _apagado():
        return Response(status_code=404)
    user = _current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    liga, codigo = _regenerar(request, user, plan_id)
    if codigo == "404":
        return Response(status_code=404)
    if codigo:
        return _volver(err=codigo)
    log_admin(user, "autocobro:liga-nueva", f"#{plan_id}")
    return _pagina(request, user, liga=liga)


@router.post("/planes-autocobro/{plan_id}/enviar")
def enviar(request: Request, plan_id: int):
    """Genera la liga nueva y la manda por WhatsApp si la ventana de 24 h está abierta. Si no sale, la
    liga nueva ya existe: se muestra para copiarla, no se pierde."""
    if _apagado():
        return Response(status_code=404)
    user = _current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    liga, codigo = _regenerar(request, user, plan_id)
    if codigo == "404":
        return Response(status_code=404)
    if codigo:
        return _volver(err=codigo)
    log_admin(user, "autocobro:liga-nueva", f"#{plan_id}")

    with get_session() as session:
        abierta = ventana.abierta_para(session, liga["phone"])
    if not abierta:
        logger.info("Sin envío de la liga de autocobro a %s: ventana de 24h cerrada", mask_phone(liga["phone"]))
        return _pagina(request, user, liga=liga, err="ventana")
    wamid = messaging.send_text(liga["phone"], liga["mensaje"])
    if wamid is None:
        logger.warning("La liga del plan %s no salió: Meta rechazó el envío", plan_id)
        return _pagina(request, user, liga=liga, err="whatsapp")
    with get_session() as session:
        # El texto lleva el token: la conversación guarda el aviso sin la liga en claro.
        session.add(Message(phone=liga["phone"], direction=Direction.OUT, wa_message_id=wamid, sent_by=user,
                            body=f"💳 Liga de autocobro enviada ({liga['concepto']}). Vence en 72 horas."))
        session.commit()
    log_admin(user, "autocobro:liga-enviada", f"#{plan_id} {mask_phone(liga['phone'])}")
    return _pagina(request, user, ok="enviada")


@router.post("/planes-autocobro/{plan_id}/liga-copiada")
def liga_copiada(request: Request, plan_id: int):
    """El botón «Copiar» avisa aquí: queda en la bitácora quién sacó la liga. No prueba que se envió."""
    if _apagado():
        return Response(status_code=404)
    user = _current_user(request)
    if not user:
        return Response(status_code=401)
    with get_session() as session:
        if _plan_para_accion(session, user, plan_id) is None:
            return Response(status_code=404)
    log_admin(user, "autocobro:liga-copiada", f"#{plan_id}")
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Estado del plan: pausar, reanudar, cancelar, ajustar dentro del techo
# ---------------------------------------------------------------------------


def _transicion(request: Request, plan_id: int, desde: tuple[str, ...], hacia: str, accion: str, ok: str):
    if _apagado():
        return Response(status_code=404)
    user = _current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    with get_session() as session:
        hallado = _plan_para_accion(session, user, plan_id)
        if hallado is None:
            return Response(status_code=404)
        plan, _ = hallado
        if plan.estado not in desde:
            return _volver(err="no-aplica")
        plan.estado = hacia
        if hacia == "pausado":
            plan.intentos_fallidos_seguidos = 0
        if hacia == "cancelado":
            plan.fin_at = utcnow()
            for liga in session.exec(select(autocobro.LigaAutocobro).where(
                    autocobro.LigaAutocobro.plan_id == plan.id, autocobro.LigaAutocobro.habilitado == True)):  # noqa: E712
                liga.habilitado = False
                session.add(liga)
            vigente = _consentimiento_vigente(session, plan)
            if vigente is not None:
                # Cancelar cierra el mandato: el motor (F5) no cobra con un consentimiento revocado.
                vigente.revocado_at = utcnow()
                vigente.motivo_revocacion = f"cancelado por el colaborador {user}"
                session.add(vigente)
        session.add(plan)
        session.commit()
    log_admin(user, f"autocobro:{accion}", f"#{plan_id}")
    return _volver(ok=ok)


@router.post("/planes-autocobro/{plan_id}/pausar")
def pausar(request: Request, plan_id: int):
    return _transicion(request, plan_id, ("activo", "requiere_accion"), "pausado", "pausado", "pausado")


@router.post("/planes-autocobro/{plan_id}/reanudar")
def reanudar(request: Request, plan_id: int):
    return _transicion(request, plan_id, ("pausado",), "activo", "reanudado", "reanudado")


@router.post("/planes-autocobro/{plan_id}/cancelar")
def cancelar(request: Request, plan_id: int):
    return _transicion(request, plan_id, ESTADOS_VIVOS, "cancelado", "cancelado", "cancelado")


@router.post("/planes-autocobro/{plan_id}/ajustar")
def ajustar(request: Request, plan_id: int, monto: str = Form(""), dia: str = Form("")):
    """Dentro del techo (§7): baja el monto por cargo (nunca sobre lo aceptado) y/o mueve el día de cobro."""
    if _apagado():
        return Response(status_code=404)
    user = _current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    monto = monto.strip()
    dia = dia.strip()
    if not monto and not dia:
        return _volver(err="no-aplica")
    with get_session() as session:
        hallado = _plan_para_accion(session, user, plan_id)
        if hallado is None:
            return Response(status_code=404)
        plan, _ = hallado
        if plan.estado not in ESTADOS_CON_TARJETA:
            return _volver(err="no-aplica")
        consentimiento = _consentimiento_vigente(session, plan)
        if consentimiento is None:
            return _volver(err="sin-consentimiento")
        antes = f"{plan.monto_centavos}/{plan.dia_cobro}"
        if monto:
            try:
                nuevo = parse_monto(monto)
            except ValueError:
                return _volver(err="monto")
            if nuevo < MONTO_MIN_CENTAVOS:
                return _volver(err="monto-minimo")
            if nuevo > consentimiento.tope_cargo_centavos:
                return _volver(err="fuera-del-techo")
            plan.monto_centavos = nuevo
            plan.cargos_previstos = math.ceil(plan.monto_total_centavos / nuevo)
            if plan.cargos_previstos > MAX_CARGOS:
                return _volver(err="cargos")
        if dia:
            try:
                dia_n = int(dia)
            except ValueError:
                return _volver(err="dia")
            if not 1 <= dia_n <= 28:
                return _volver(err="dia")
            plan.dia_cobro = dia_n
        session.add(plan)
        session.commit()
        despues = f"{plan.monto_centavos}/{plan.dia_cobro}"
    log_admin(user, "autocobro:ajustado", f"#{plan_id} {antes} -> {despues}")
    return _volver(ok="ajustado")
