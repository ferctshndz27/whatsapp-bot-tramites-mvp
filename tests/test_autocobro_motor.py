"""Autocobro F5: el motor. Nada toca Stripe ni WhatsApp de verdad: se sustituyen `stripe_client` y `messaging`.

Lo que se defiende: exactamente-una-vez por periodo, aviso 5 días antes de cobrar, tope del consentimiento,
dunning (reintentos a 3 y 7 días, máximo 3, solo en horario), tarjeta que pide acción, y cierre al saldar.
"""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlmodel import Session, select

import app.autocobro_motor as motor
from app.config import settings
from app.models import Alert, Client, Cobro, ConsentimientoCobro, IntentoCobro, PaymentMethod, PlanCobro, utcnow
from app.stripe_client import RespuestaStripe
from tests.cobranza_comun import PHONE

HOY = date(2026, 12, 10)
# 11:00 hora de México = 17:00 UTC: dentro de 9-20.
AHORA = datetime(2026, 12, 10, 17, 0, tzinfo=UTC)
NOCHE = datetime(2026, 12, 11, 4, 0, tzinfo=UTC)  # 22:00 en México


class Falso:
    """Stripe y WhatsApp de mentira, con guion de respuestas."""

    def __init__(self):
        self.respuestas: list[RespuestaStripe] = []
        self.llamadas: list[tuple] = []
        self.textos: list[str] = []
        self.plantillas: list[tuple] = []

    def _sig(self):
        return self.respuestas.pop(0)

    def crear(self, clave, monto, moneda, concepto, cliente, pm, meta):
        self.llamadas.append(("crear", clave, monto))
        return self._sig()

    def confirmar(self, pi, pm, clave):
        self.llamadas.append(("confirmar", clave, pi))
        return self._sig()

    def cancelar(self, pi, clave_idempotencia=None):
        self.llamadas.append(("cancelar", pi))
        return RespuestaStripe(ok=True, http_status=200, objeto={"id": pi, "object": "payment_intent",
                                                                 "status": "canceled"})


def pi_ok(monto=150000, status="succeeded", pi="pi_1"):
    return RespuestaStripe(ok=True, http_status=200, objeto={
        "id": pi, "object": "payment_intent", "status": status, "amount": monto, "amount_received": monto,
        "currency": "mxn", "livemode": False})


def rechazo(decline="insufficient_funds", pi="pi_1", status=402):
    return RespuestaStripe(ok=False, http_status=status, error_codigo="card_declined", error_decline=decline,
                           error_mensaje="rechazada", error_pi=pi)


@pytest.fixture()
def falso(entorno_cobranza, monkeypatch):
    f = Falso()
    monkeypatch.setattr(settings, "autocobro_motor", True)
    monkeypatch.setattr(motor.stripe_client, "llave_secreta_configurada", lambda: True)
    monkeypatch.setattr(motor.stripe_client, "crear_payment_intent_off_session", f.crear)
    monkeypatch.setattr(motor.stripe_client, "confirmar_payment_intent_off_session", f.confirmar)
    monkeypatch.setattr(motor.stripe_client, "cancelar_payment_intent", f.cancelar)

    def _texto(phone, texto, *a, **kw):
        f.textos.append(texto)
        return f"wamid.{len(f.textos)}"

    monkeypatch.setattr(motor.messaging, "send_text", _texto)
    monkeypatch.setattr(motor.messaging, "send_template",
                        lambda *a, **kw: (f.plantillas.append(a), "wamid.t")[1])
    return f


def _plan(entorno_cobranza, **extra) -> int:
    datos = dict(
        phone=PHONE, concepto="Regularización", monto_centavos=150000, monto_total_centavos=450000,
        saldo_pendiente_centavos=450000, cargos_previstos=3, dia_cobro=12, fecha_inicio=date(2026, 12, 1),
        estado="activo", creado_por="asesor", stripe_customer_id="cus_1",
    )
    datos.update(extra)
    with Session(entorno_cobranza) as s:
        pm = PaymentMethod(phone=PHONE, stripe_customer_id="cus_1", stripe_payment_method_id="pm_1")
        s.add(pm)
        plan = PlanCobro(**datos)
        s.add(plan)
        s.flush()
        c = ConsentimientoCobro(plan_id=plan.id, phone=PHONE, version_terminos="1", hash_texto="h", texto_mandato="m",
                                tope_cargo_centavos=150000, monto_total_centavos=450000, dia_cobro=12)
        s.add(c)
        s.flush()
        plan.paymentmethod_id, plan.consentimiento_id = pm.id, c.id
        s.add(plan)
        s.commit()
        return plan.id


def _cobros(entorno_cobranza):
    with Session(entorno_cobranza) as s:
        return s.exec(select(Cobro).order_by(Cobro.id)).all()


def _correr(ahora=AHORA):
    return motor.correr(ahora)


def _avisar_y_adelantar(entorno_cobranza, dias=5):
    """Simula que el aviso salió hace `dias` días."""
    with Session(entorno_cobranza) as s:
        for c in s.exec(select(Cobro)).all():
            c.enviado_at = utcnow() - timedelta(days=dias, hours=-1)
            s.add(c)
        s.commit()


# ---------------------------------------------------------------------------


def test_apagado_por_omision(entorno_cobranza, falso, monkeypatch):
    monkeypatch.setattr(settings, "autocobro_motor", False)
    _plan(entorno_cobranza)
    assert "apagado" in _correr()["resultado"]
    assert _cobros(entorno_cobranza) == []


def test_genera_un_solo_cobro_por_periodo_aunque_corra_dos_veces(entorno_cobranza, falso):
    _plan(entorno_cobranza)
    _correr()
    _correr()
    cobros = _cobros(entorno_cobranza)
    assert len(cobros) == 1
    assert cobros[0].llave_generacion.endswith("2026-12-12") and cobros[0].origen == "plan"
    assert cobros[0].monto_centavos == 150000 and cobros[0].estado == "borrador"


def test_el_aviso_sale_con_plantilla_fuera_de_ventana_y_no_se_cobra_antes_de_5_dias(entorno_cobranza, falso):
    from app.models import Message, Plantilla
    _plan(entorno_cobranza)
    with Session(entorno_cobranza) as s:
        for m in s.exec(select(Message)).all():
            s.delete(m)  # sin mensaje entrante: ventana cerrada
        s.get(Client, PHONE).opt_in_at = utcnow()
        s.add(Plantilla(codigo="cobro_proximo", meta_template_name="cobro_proximo", aprobada_meta=True))
        s.commit()
    r = _correr()
    assert r["avisados"] == 1 and len(falso.plantillas) == 1
    assert falso.llamadas == []  # avisó hoy: cobrar antes de 5 días sería violar el aviso
    assert _cobros(entorno_cobranza)[0].enviado_at is not None


def test_sin_plantilla_ni_ventana_no_hay_aviso_y_no_se_cobra(entorno_cobranza, falso):
    from app.models import Message
    _plan(entorno_cobranza)
    with Session(entorno_cobranza) as s:
        for m in s.exec(select(Message)).all():
            s.delete(m)
        s.commit()
    r = _correr()
    assert r["avisados"] == 0 and falso.llamadas == []


def test_cobra_con_aviso_cumplido_y_cierra_al_saldar(entorno_cobranza, falso):
    plan_id = _plan(entorno_cobranza, monto_total_centavos=150000, saldo_pendiente_centavos=150000, cargos_previstos=1)
    _correr()
    _avisar_y_adelantar(entorno_cobranza)
    falso.respuestas = [pi_ok()]
    r = _correr(datetime(2026, 12, 13, 17, 0, tzinfo=UTC))
    assert r["cobrados"] == 1 and falso.llamadas[0][0] == "crear"
    with Session(entorno_cobranza) as s:
        c = s.exec(select(Cobro)).one()
        plan = s.get(PlanCobro, plan_id)
        assert c.estado == "pagado" and c.monto_pagado_centavos == 150000
        assert plan.saldo_pendiente_centavos == 0 and plan.estado == "completado" and plan.fin_at is not None
        assert s.exec(select(IntentoCobro)).one().estado == "exitoso"


def test_no_cobra_fuera_de_horario(entorno_cobranza, falso):
    _plan(entorno_cobranza)
    _correr()
    _avisar_y_adelantar(entorno_cobranza)
    falso.respuestas = [pi_ok()]
    _correr(NOCHE)
    assert falso.llamadas == []


def test_cobro_con_monto_sobre_el_tope_del_consentimiento_pausa_y_no_llama_a_stripe(entorno_cobranza, falso):
    plan_id = _plan(entorno_cobranza, monto_centavos=200000)  # el consentimiento dice 150000
    _correr()
    assert falso.llamadas == [] and _cobros(entorno_cobranza) == []
    with Session(entorno_cobranza) as s:
        assert s.get(PlanCobro, plan_id).estado == "pausado"
        assert s.exec(select(Alert).where(Alert.level == "critical")).first() is not None


def _fechar_intentos(entorno_cobranza, cuando: datetime):
    """Los intentos nacen con el reloj real; el calendario de la prueba es otro."""
    with Session(entorno_cobranza) as s:
        for i in s.exec(select(IntentoCobro)).all():
            i.solicitado_at = i.respondido_at = cuando.replace(tzinfo=None)
            s.add(i)
        s.commit()


def test_dunning_reintenta_a_los_3_y_7_dias_con_el_mismo_payment_intent_y_pausa_al_tercero(entorno_cobranza, falso):
    plan_id = _plan(entorno_cobranza)
    _correr()
    _avisar_y_adelantar(entorno_cobranza, dias=9)
    d1 = datetime(2026, 12, 13, 17, 0, tzinfo=UTC)
    falso.respuestas = [rechazo(), rechazo(), rechazo()]
    assert _correr(d1)["fallidos"] == 1
    _fechar_intentos(entorno_cobranza, d1)
    assert _correr(d1 + timedelta(days=2))["fallidos"] == 0  # todavía no pasan 3 días
    assert _correr(d1 + timedelta(days=3))["fallidos"] == 1
    assert _correr(d1 + timedelta(days=6))["fallidos"] == 0  # el 2º intento no adelanta al 3º
    assert _correr(d1 + timedelta(days=7))["fallidos"] == 1
    assert [x[0] for x in falso.llamadas[:3]] == ["crear", "confirmar", "confirmar"]
    assert all(x[2] == "pi_1" for x in falso.llamadas[1:3])
    assert falso.llamadas[-1] == ("cancelar", "pi_1")
    with Session(entorno_cobranza) as s:
        plan = s.get(PlanCobro, plan_id)
        assert plan.estado == "pausado" and plan.intentos_fallidos_seguidos == 3
        assert s.exec(select(Cobro)).one().estado == "cancelado"
        assert [i.numero for i in s.exec(select(IntentoCobro)).all()] == [1, 2, 3]
    assert any("no pudimos cobrar" in t.lower() for t in falso.textos)


def test_tarjeta_que_pide_autenticacion_pasa_a_requiere_accion_sin_reintentar(entorno_cobranza, falso):
    plan_id = _plan(entorno_cobranza)
    _correr()
    _avisar_y_adelantar(entorno_cobranza)
    falso.respuestas = [rechazo("authentication_required")]
    _correr(datetime(2026, 12, 13, 17, 0, tzinfo=UTC))
    with Session(entorno_cobranza) as s:
        assert s.get(PlanCobro, plan_id).estado == "requiere_accion"
    _correr(datetime(2026, 12, 25, 17, 0, tzinfo=UTC))
    assert len(falso.llamadas) == 1


def test_respuesta_indeterminada_no_se_reintenta_a_ciegas(entorno_cobranza, falso):
    _plan(entorno_cobranza)
    _correr()
    _avisar_y_adelantar(entorno_cobranza)
    falso.respuestas = [RespuestaStripe(ok=False, error_codigo="error_red", indeterminado=True)]
    d = datetime(2026, 12, 13, 17, 0, tzinfo=UTC)
    _correr(d)
    with Session(entorno_cobranza) as s:
        assert s.exec(select(IntentoCobro)).one().estado == "enviando"
    _correr(d + timedelta(days=1))
    assert len(falso.llamadas) == 1


def test_quincenal_genera_las_dos_fechas_del_mes(entorno_cobranza):
    plan = PlanCobro(phone=PHONE, periodicidad="quincenal", dia_cobro=5)
    assert [f.day for f in motor.fechas_del_mes(plan, 2027, 2)] == [5, 20]
    plan.dia_cobro = 20
    assert [f.day for f in motor.fechas_del_mes(plan, 2027, 2)] == [5, 20]


def test_un_plan_pausado_o_en_borrador_no_genera_nada(entorno_cobranza, falso):
    _plan(entorno_cobranza, estado="pausado")
    _correr()
    assert _cobros(entorno_cobranza) == []
