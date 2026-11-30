"""Autocobro F5: el motor que cobra los planes sin que el cliente esté presente (spec §3 paso 10, §8).

Corre aparte, por cron y de día: `python -m app.autocobro_motor` (el nocturno corre a las 21:30 hora de
México, fuera del horario en que se puede cobrar). Nace APAGADO: mueve dinero, así que solo trabaja con
`AUTOCOBRO_MOTOR=1`.

Una pasada hace, por plan activo y en este orden:
  1. GENERA el `Cobro` del siguiente periodo, en borrador, con `llave_generacion='plan:{id}:{fecha}'`.
     Esa llave única es el exactamente-una-vez: correr dos veces no crea dos cobros.
  2. AVISA al cliente (LFPC 76 Bis: 5 días antes). Sin aviso enviado no se cobra, y el cobro nunca sale
     antes de `aviso + 5 días`, aunque el plan se haya activado tarde.
  3. COBRA con un PaymentIntent `off_session` sobre la tarjeta del consentimiento. Todo pasa por el mismo
     camino que el panel: `IntentoCobro` comiteado ANTES de la red, y el resultado entra como evento.
  4. REINTENTA a los 3 y 7 días del primer fallo (tope: 3 intentos por periodo, solo en 9:00-20:00).
  5. CIERRA el plan cuando lo pagado cubre el total.

Ningún modelo ni helper de aquí crea un instrumento a ciegas: un intento `enviando` sin respuesta NO se
reintenta, se alerta; el cobro doble es el único error que no se puede deshacer.
"""

from __future__ import annotations

import calendar
import logging
from datetime import date, datetime, timedelta
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from app import cobranza, horario, messaging, stripe_client, ventana
from app.config import settings
from app.db import get_session
from app.dinero import formato_monto
from app.models import (
    Client,
    Cobro,
    ConsentimientoCobro,
    Direction,
    IntentoCobro,
    Message,
    PaymentMethod,
    PlanCobro,
    Plantilla,
    utcnow,
)

logger = logging.getLogger(__name__)

AVISO_DIAS = 5
GRACIA_DIAS = 3  # un periodo que el cron se saltó se cobra hasta 3 días tarde; más viejo ya es de un humano
DIAS_REINTENTO = {1: 3, 2: 7}  # tras el intento N, esperar tantos días desde el primer fallo
MAX_INTENTOS = 3
HORA_ABRE, HORA_CIERRA = 9, 20
CODIGO_PLANTILLA = "cobro_proximo"
LOTE = 200
# Rechazos que reintentar no arregla: la tarjeta o el banco piden una acción del cliente.
CODIGOS_DUROS = {
    "authentication_required", "expired_card", "lost_card", "stolen_card", "pickup_card",
    "card_not_supported", "invalid_account", "restricted_card", "do_not_try_again",
}
_PREFIJO_PLAN = "plan"


# ---------------------------------------------------------------------------
# Fechas
# ---------------------------------------------------------------------------


def hoy_local(ahora: datetime | None = None) -> date:
    return horario._local(ahora).date()


def en_horario(ahora: datetime | None = None) -> bool:
    return HORA_ABRE <= horario._local(ahora).hour < HORA_CIERRA


def fechas_del_mes(plan: PlanCobro, anio: int, mes: int) -> list[date]:
    """Los días de cobro del mes. El día es 1-28 (lo garantiza el alta), así que existe en todo mes.
    Quincenal: el día y su par a 15 días (d+15 si d<=13, si no d-15), para que ambos caigan en 1-28."""
    dia = plan.dia_cobro or 1
    dias = {dia}
    if plan.periodicidad == "quincenal":
        dias.add(dia + 15 if dia <= 13 else dia - 15)
    tope = calendar.monthrange(anio, mes)[1]
    return sorted(date(anio, mes, min(d, tope)) for d in dias)


def periodo_pendiente(plan: PlanCobro, hoy: date) -> date | None:
    """La fecha de cobro más antigua aún sin generar que cae entre `hoy - gracia` y `hoy + aviso`."""
    if plan.dia_cobro is None:
        return None
    ultimo = plan.ultimo_periodo_generado or ""
    desde = max(hoy - timedelta(days=GRACIA_DIAS), plan.fecha_inicio or date.min)
    hasta = hoy + timedelta(days=AVISO_DIAS)
    candidatas: list[date] = []
    for delta in (-1, 0, 1):
        mes0 = hoy.month + delta
        anio = hoy.year + (mes0 - 1) // 12
        candidatas += fechas_del_mes(plan, anio, (mes0 - 1) % 12 + 1)
    for f in sorted(candidatas):
        if desde <= f <= hasta and f.isoformat() > ultimo:
            return f
    return None


def fecha_de(cobro: Cobro) -> date:
    """La fecha de cobro vive en la llave: 'plan:{id}:{YYYY-MM-DD}'."""
    return date.fromisoformat((cobro.llave_generacion or "").rsplit(":", 1)[-1])


def _local_de(dt: datetime) -> date:
    return horario._local(cobranza.aware_utc(dt)).date()


# ---------------------------------------------------------------------------
# Reglas
# ---------------------------------------------------------------------------


def _consentimiento_vigente(session: Session, plan: PlanCobro) -> tuple[ConsentimientoCobro, PaymentMethod] | None:
    c = session.get(ConsentimientoCobro, plan.consentimiento_id) if plan.consentimiento_id else None
    pm = session.get(PaymentMethod, plan.paymentmethod_id) if plan.paymentmethod_id else None
    if c is None or pm is None or c.revocado_at is not None or not c.habilitado:
        return None
    if pm.estado != "activo" or not pm.habilitado or pm.stripe_customer_id != plan.stripe_customer_id:
        return None
    return c, pm


def recalcular_saldo(session: Session, plan: PlanCobro) -> None:
    """El saldo sale de lo PAGADO (incluye lo que confirmó el webhook), no de un contador que se
    decrementa: así nada se cuenta dos veces. Al cubrir el total, el plan se cierra."""
    if plan.monto_total_centavos is None:
        return
    pagado = sum(
        c.monto_pagado_centavos or 0
        for c in session.exec(select(Cobro).where(Cobro.plan_id == plan.id).where(Cobro.estado == "pagado")).all()
    )
    plan.saldo_pendiente_centavos = max(plan.monto_total_centavos - pagado, 0)
    if plan.saldo_pendiente_centavos == 0 and plan.estado in ("activo", "pausado", "requiere_accion"):
        plan.estado = "completado"
        plan.fin_at = utcnow()
        _resolver_alertas(session, plan.id)
    session.add(plan)


def _resolver_alertas(session: Session, plan_id: int) -> None:
    from app.models import Alert
    for a in session.exec(select(Alert).where(Alert.code.like(f"autocobro:%:{plan_id}")).where(Alert.active == True)).all():  # noqa: E712
        a.active, a.resolved_at = False, utcnow()
        session.add(a)


def _pausar(session: Session, plan: PlanCobro, estado: str, titulo: str, detalle: str, nivel: str = "warn") -> None:
    plan.estado = estado
    session.add(plan)
    cobranza.alerta(session, f"autocobro:{estado}:{plan.id}", titulo, detalle, level=nivel)
    cobranza._actividad(session, plan.ticket_id, "sistema", f"autocobro:{estado}")


# ---------------------------------------------------------------------------
# WhatsApp (best-effort: que falle no cambia el estado del dinero)
# ---------------------------------------------------------------------------


def _registrar(phone: str, texto: str, wamid: str) -> None:
    with get_session() as s:
        s.add(Message(phone=phone, direction=Direction.OUT, body=texto, wa_message_id=wamid, sent_by="autocobro"))
        s.commit()


def enviar_aviso(phone: str, concepto: str, monto: int, moneda: str, fecha: date) -> bool:
    """El aviso va FUERA de la ventana de 24 h casi siempre, así que cae a la plantilla `cobro_proximo`
    ({{1}} monto, {{2}} concepto, {{3}} fecha). Sin plantilla aprobada o sin opt-in no sale y el cobro
    espera: sin aviso no se cobra."""
    texto = (f"Te recordamos que el {fecha.strftime('%d/%m/%Y')} se hará el cargo de {formato_monto(monto, moneda)} "
             f"a tu tarjeta por: {concepto}. Si tienes dudas, responde este mensaje.")
    with get_session() as s:
        abierta = ventana.abierta_para(s, phone)
        cliente = s.get(Client, phone)
        p = s.get(Plantilla, CODIGO_PLANTILLA)
        plantilla = (p.meta_template_name, p.twilio_content_sid) if p and p.habilitado and p.aprobada_meta else None
        consentido = bool(cliente and cliente.opt_in_at)
    if abierta:
        wamid = messaging.send_text(phone, texto)
    elif plantilla and consentido:
        wamid = messaging.send_template(phone, plantilla[0], plantilla[1],
                                        [formato_monto(monto, moneda), concepto, fecha.strftime("%d/%m/%Y")])
    else:
        return False
    if wamid:
        _registrar(phone, texto, wamid)
    return bool(wamid)


def _avisar_fallo(phone: str, concepto: str, monto: int, moneda: str, dura: bool) -> None:
    """Dunning (§8): WhatsApp en cada intento fallido. Solo con ventana abierta (texto libre); sin ella el
    colaborador lo ve en el panel y la plantilla de fallo es del siguiente paso."""
    with get_session() as s:
        if not ventana.abierta_para(s, phone):
            return
    texto = (f"No pudimos cobrar {formato_monto(monto, moneda)} ({concepto}) a tu tarjeta. "
             + ("Necesitamos que la actualices o la confirmes; tu asesor se pondrá en contacto contigo."
                if dura else "Lo intentaremos de nuevo en unos días."))
    wamid = messaging.send_text(phone, texto)
    if wamid:
        _registrar(phone, texto, wamid)


# ---------------------------------------------------------------------------
# Pasos
# ---------------------------------------------------------------------------


def generar(plan_id: int, hoy: date) -> str | None:
    """Crea el Cobro en borrador del siguiente periodo. Devuelve la fecha ISO o None si no tocaba."""
    with get_session() as s:
        plan = s.get(PlanCobro, plan_id)
        if plan is None or plan.estado != "activo" or not plan.habilitado or not (plan.saldo_pendiente_centavos or 0) > 0:
            return None
        fecha = periodo_pendiente(plan, hoy)
        if fecha is None:
            return None
        vigente = _consentimiento_vigente(s, plan)
        if vigente is None:
            _pausar(s, plan, "requiere_accion", "Plan sin tarjeta vigente",
                    f"plan #{plan.id}: el consentimiento o la tarjeta ya no sirven", "critical")
            s.commit()
            return None
        monto = min(plan.monto_centavos, plan.saldo_pendiente_centavos or 0)
        if monto > vigente[0].tope_cargo_centavos or monto < 1:
            _pausar(s, plan, "pausado", "Cargo fuera del consentimiento",
                    f"plan #{plan.id}: {monto} excede el tope aceptado {vigente[0].tope_cargo_centavos}", "critical")
            s.commit()
            return None
        llave = f"{_PREFIJO_PLAN}:{plan.id}:{fecha.isoformat()}"
        if s.exec(select(Cobro.id).where(Cobro.llave_generacion == llave)).first() is None:
            cobranza.crear_cobro(
                s, phone=plan.phone, concepto=plan.concepto, monto_centavos=monto, creado_por=plan.creado_por,
                llave_generacion=llave, token_verificacion=uuid4().hex, ticket_id=plan.ticket_id,
                service_id=plan.service_id, origen="plan", plan_id=plan.id,
            )
        plan.ultimo_periodo_generado = fecha.isoformat()
        plan.cobros_generados += 1
        s.add(plan)
        try:
            s.commit()
        except SQLAlchemyError as exc:  # llave_generacion duplicada o candado vivo: otro proceso o un cobro manual
            s.rollback()
            logger.warning("Autocobro: no se generó el periodo %s del plan %s: %s", fecha, plan_id, exc)
            return None
        return fecha.isoformat()


def avisar(cobro_id: int) -> bool:
    with get_session() as s:
        cobro = s.get(Cobro, cobro_id)
        if cobro is None or cobro.estado != "borrador" or cobro.enviado_at is not None:
            return False
        phone, concepto, monto, moneda, fecha = (cobro.phone, cobro.concepto, cobro.monto_centavos,
                                                 cobro.moneda, fecha_de(cobro))
    if not enviar_aviso(phone, concepto, monto, moneda, fecha):
        return False
    with get_session() as s:
        cobro = s.get(Cobro, cobro_id)
        cobro.enviado_at = utcnow()
        s.add(cobro)
        cobranza._actividad(s, cobro.ticket_id, "sistema", "autocobro:aviso")
        s.commit()
    return True


def _toca_cobrar(cobro: Cobro, hoy: date) -> bool:
    """Ya llegó la fecha Y pasaron 5 días desde el aviso."""
    if cobro.enviado_at is None:
        return False
    return hoy >= fecha_de(cobro) and hoy >= _local_de(cobro.enviado_at) + timedelta(days=AVISO_DIAS)


def _intentos(s: Session, cobro_id: int) -> list[IntentoCobro]:
    return list(s.exec(select(IntentoCobro).where(IntentoCobro.cobro_id == cobro_id)
                       .order_by(IntentoCobro.numero)).all())  # type: ignore[arg-type]


def cobrar(cobro_id: int) -> str:
    """Un intento de cargo (el primero o un reintento). Devuelve: pagado | fallo | duro | pausado |
    accion | indeterminado | omitido."""
    # ---- TX1: validar y dejar el intento comiteado ANTES de la red.
    with get_session() as s:
        cobro = s.get(Cobro, cobro_id)
        plan = s.get(PlanCobro, cobro.plan_id) if cobro and cobro.plan_id else None
        if cobro is None or plan is None or plan.estado != "activo" or cobro.estado not in ("borrador", "pendiente"):
            return "omitido"
        vigente = _consentimiento_vigente(s, plan)
        if vigente is None or cobro.monto_centavos > vigente[0].tope_cargo_centavos:
            _pausar(s, plan, "requiere_accion", "Plan sin tarjeta vigente",
                    f"plan #{plan.id}: no se pudo validar el consentimiento", "critical")
            s.commit()
            return "omitido"
        previos = _intentos(s, cobro.id)
        if any(i.estado == "enviando" for i in previos):
            cobranza.alerta(s, f"autocobro:indeterminado:{plan.id}", "Cargo sin respuesta",
                            f"cobro #{cobro.id}: un intento no tiene respuesta; no se reintenta a ciegas", "critical")
            s.commit()
            return "indeterminado"
        if len(previos) >= MAX_INTENTOS:
            return "omitido"
        intento = cobranza.nuevo_intento(s, cobro, operacion="crear_payment_intent" if not cobro.stripe_payment_intent_id
                                         else "confirmar_payment_intent", origen="cron", creado_por="autocobro")
        intento.metodos_solicitados = "card"
        s.flush()
        intento_id, pi_previo = intento.id, cobro.stripe_payment_intent_id
        pm_id, cliente_id = vigente[1].stripe_payment_method_id, plan.stripe_customer_id
        monto, moneda, concepto = cobro.monto_centavos, cobro.moneda, cobro.concepto
        clave = intento.clave_idempotencia
        meta = {"cobro_id": str(cobro.id), "intento_id": str(intento.id), "token": cobro.token_verificacion,
                "llave_generacion": cobro.llave_generacion or "", "plan_id": str(plan.id)}
        s.commit()

    # ---- Red, fuera de toda transacción.
    if pi_previo:
        resp = stripe_client.confirmar_payment_intent_off_session(pi_previo, pm_id, clave)
    else:
        resp = stripe_client.crear_payment_intent_off_session(clave, monto, moneda, concepto, cliente_id, pm_id, meta)

    # ---- TX2: el resultado.
    with get_session() as s:
        cobro, intento = s.get(Cobro, cobro_id), s.get(IntentoCobro, intento_id)
        plan = s.get(PlanCobro, cobro.plan_id)
        resultado = _aplicar(s, plan, cobro, intento, resp)
        recalcular_saldo(s, plan)
        s.commit()
        aviso = (cobro.phone, cobro.concepto, cobro.monto_centavos, cobro.moneda)
    if resultado in ("fallo", "duro", "pausado"):
        _avisar_fallo(*aviso, dura=resultado != "fallo")
    return resultado


def _aplicar(s: Session, plan: PlanCobro, cobro: Cobro, intento: IntentoCobro, resp) -> str:
    ahora = utcnow()
    intento.http_status, intento.stripe_request_id = resp.http_status, resp.request_id
    if resp.indeterminado:
        intento.error_codigo, intento.reintentos = resp.error_codigo, intento.reintentos + 1
        s.add(intento)
        cobranza.alerta(s, f"autocobro:indeterminado:{plan.id}", "Cargo sin respuesta",
                        f"cobro #{cobro.id}: Stripe no contestó; se resuelve con la misma clave o a mano", "critical")
        return "indeterminado"

    objeto = resp.objeto or {}
    pi_id = objeto.get("id") if objeto.get("object") == "payment_intent" else resp.error_pi
    if pi_id and not cobro.stripe_payment_intent_id:
        cobro.stripe_payment_intent_id = pi_id
        intento.stripe_object, intento.stripe_id = "payment_intent", pi_id
    intento.respondido_at = intento.cerrado_at = ahora

    if resp.ok and objeto.get("status") == "succeeded":
        intento.estado = "exitoso"
        evento = cobranza.registrar_evento_sintetico(
            s, stripe_event_id=f"cron:pago:{cobro.id}:{intento.numero}", tipo="payment_intent.succeeded",
            cobro=cobro, intento_id=intento.id, objeto=objeto, livemode=objeto.get("livemode"))
        cobranza.aplicar_evento(s, evento)
        plan.intentos_fallidos_seguidos = 0
        plan.ultima_ejecucion_at = ahora
        s.add_all([intento, cobro, plan])
        return "pagado"

    if resp.ok:  # processing / requires_action: el PI vive y lo resuelve el webhook o el cliente
        intento.estado = "exitoso"
        s.add(intento)
        _a_pendiente(s, cobro, intento, objeto)
        if objeto.get("status") == "requires_action":
            _pausar(s, plan, "requiere_accion", "El banco pide autenticar el cargo",
                    f"plan #{plan.id}, cobro #{cobro.id}: 3DS; el cliente debe confirmar", "warn")
            return "accion"
        return "pendiente"

    # Rechazo (4xx).
    intento.estado = "rechazado"
    intento.error_codigo = resp.error_decline or resp.error_codigo
    intento.error_mensaje = (resp.error_mensaje or "")[:500] or None
    intento.respuesta_json = (resp.cuerpo_recortado or "")[:cobranza.RESPUESTA_MAX] or None
    s.add(intento)
    cobro.estado_motivo = f"cargo rechazado: {intento.error_codigo or 'sin detalle'}"[:500]
    if pi_id:
        _a_pendiente(s, cobro, intento, {"id": pi_id, "object": "payment_intent"})
    codigo = resp.error_decline or resp.error_codigo or ""
    if codigo in CODIGOS_DUROS or not pi_id:
        _pausar(s, plan, "requiere_accion", "Cargo rechazado: la tarjeta necesita atención",
                f"plan #{plan.id}, cobro #{cobro.id}: {codigo or 'sin código'}", "critical")
        return "duro"
    plan.intentos_fallidos_seguidos += 1
    s.add(plan)
    if intento.numero >= MAX_INTENTOS:
        _pausar(s, plan, "pausado", "Plan pausado: tres cargos rechazados",
                f"plan #{plan.id}, cobro #{cobro.id}: {codigo}", "warn")
        _matar_instrumento(s, cobro)
        return "pausado"
    return "fallo"


def _a_pendiente(s: Session, cobro: Cobro, intento: IntentoCobro, objeto: dict) -> None:
    """El PaymentIntent ya existe: el cobro deja de ser borrador (y su candado se queda puesto)."""
    if cobro.estado == "borrador":
        evento = cobranza.registrar_evento_sintetico(
            s, stripe_event_id=f"cron:pi:{cobro.id}:{intento.numero}", tipo="cobro.enviado", cobro=cobro,
            intento_id=intento.id, objeto=objeto)
        cobranza.aplicar_evento(s, evento)
    s.add(cobro)


def _matar_instrumento(s: Session, cobro: Cobro) -> None:
    """Tras el tercer fallo el PI se cancela en Stripe para que no quede un instrumento cobrable vivo.
    Best-effort: si Stripe no contesta, el PI se queda `requires_payment_method` (no cobra solo)."""
    if not cobro.stripe_payment_intent_id:
        return
    r = stripe_client.cancelar_payment_intent(cobro.stripe_payment_intent_id,
                                              clave_idempotencia=f"cobro:{cobro.id}:cancelar")
    if r.ok:
        evento = cobranza.registrar_evento_sintetico(
            s, stripe_event_id=f"cron:cancelado:{cobro.id}", tipo="payment_intent.canceled", cobro=cobro,
            objeto=r.objeto, livemode=(r.objeto or {}).get("livemode"))
        cobranza.aplicar_evento(s, evento)


def toca_reintento(cobro: Cobro, previos: list[IntentoCobro], hoy: date) -> bool:
    if not previos or previos[-1].estado != "rechazado" or len(previos) >= MAX_INTENTOS:
        return False
    espera = DIAS_REINTENTO.get(len(previos))
    primero = previos[0].respondido_at or previos[0].solicitado_at
    return espera is not None and hoy >= _local_de(primero) + timedelta(days=espera)


# ---------------------------------------------------------------------------
# La pasada
# ---------------------------------------------------------------------------


def correr(ahora: datetime | None = None) -> dict:
    """Una pasada completa. Cada plan y cada cobro en su propia transacción: un fallo no arrastra al resto."""
    resumen = {"generados": 0, "avisados": 0, "cobrados": 0, "fallidos": 0, "errores": []}
    if not settings.autocobro_motor:
        return {**resumen, "resultado": "apagado (AUTOCOBRO_MOTOR != 1)"}
    if not stripe_client.llave_secreta_configurada():
        return {**resumen, "resultado": "sin STRIPE_SECRET_KEY"}
    hoy, dentro = hoy_local(ahora), en_horario(ahora)

    with get_session() as s:
        planes = list(s.exec(select(PlanCobro.id).where(PlanCobro.estado == "activo")
                             .where(PlanCobro.habilitado == True).limit(LOTE)).all())  # noqa: E712
    for plan_id in planes:
        try:
            if generar(plan_id, hoy):
                resumen["generados"] += 1
        except Exception as exc:
            logger.exception("Autocobro: falló generar el plan %s", plan_id)
            resumen["errores"].append(f"plan {plan_id}: {exc}")

    with get_session() as s:
        vivos = list(s.exec(select(Cobro.id).where(Cobro.origen == "plan").where(Cobro.estado.in_(("borrador", "pendiente")))
                            .order_by(Cobro.id).limit(LOTE)).all())  # type: ignore[attr-defined]
    for cobro_id in vivos:
        try:
            with get_session() as s:
                cobro = s.get(Cobro, cobro_id)
                previos = _intentos(s, cobro_id)
                estado, enviado = cobro.estado, cobro.enviado_at is not None
                listo = _toca_cobrar(cobro, hoy) if not previos else toca_reintento(cobro, previos, hoy)
            if estado == "borrador" and not enviado and dentro:
                if avisar(cobro_id):
                    resumen["avisados"] += 1
                continue
            if listo and dentro:
                r = cobrar(cobro_id)
                resumen["cobrados" if r == "pagado" else "fallidos"] += 1 if r != "omitido" else 0
        except Exception as exc:
            logger.exception("Autocobro: falló el cobro %s", cobro_id)
            resumen["errores"].append(f"cobro {cobro_id}: {exc}")

    with get_session() as s:  # lo que pagó el webhook por su lado también cierra planes
        for plan in s.exec(select(PlanCobro).where(PlanCobro.estado == "activo")).all():
            recalcular_saldo(s, plan)
        s.commit()
    logger.info("Autocobro: %s", {k: v for k, v in resumen.items() if k != "errores"})
    return resumen


def main() -> int:
    r = correr()
    print(r)  # noqa: T201 — es la salida del CLI del cron
    return 1 if r["errores"] else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
