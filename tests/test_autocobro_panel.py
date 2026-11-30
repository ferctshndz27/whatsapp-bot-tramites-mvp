"""Autocobro F4: el panel del colaborador (/planes-autocobro).

Lo que se defiende: que el token salga una sola vez y no quede en la base ni en la conversación, que un
plan no cruce oficinas ni carteras, que el doble clic no duplique, que el colaborador no pueda subir lo
que el cliente aceptó (§7) y que cancelar cierre el mandato. Ninguna prueba toca Stripe ni la red.
"""

from datetime import date, datetime, timedelta

import pytest
from sqlmodel import Session, func, select

import app.autocobro_panel as panel
from app import autocobro
from app.config import settings
from app.models import (
    AdminAudit,
    Client,
    ClienteAsesor,
    ConsentimientoCobro,
    LigaAutocobro,
    Message,
    Office,
    PlanCobro,
    User,
)
from app.templating import BUSINESS_TZ
from tests.cobranza_comun import (
    ADMIN,
    ASESOR,
    HASH_CLAVE,
    OTRO,
    PHONE as PHONE_FOLIO,
    _cliente,
)


def _hoy_negocio() -> date:
    """El «hoy» con el que el panel valida la fecha de inicio (_hoy(), hora de México). Con
    date.today() la prueba usaba el reloj de la máquina: Jenkins y GitHub corren en UTC y de 18:00 a
    24:00 de México su «ayer» ya es el «hoy» del negocio, así que el caso inválido salía 200."""
    return datetime.now(BUSINESS_TZ).date()


PHONE = "525511112222"
NUEVO = "525533334444"
FUTURO = (_hoy_negocio() + timedelta(days=3)).isoformat()


@pytest.fixture(autouse=True)
def _entorno_autocobro(entorno_cobranza, monkeypatch):
    # El panel nace apagado (AUTOCOBRO_PANEL). Este archivo mide el panel encendido; las pruebas de la
    # perilla, al final, lo vuelven a apagar.
    monkeypatch.setattr(settings, "autocobro_panel", True)
    monkeypatch.setattr(settings, "stripe_publishable_key", "pk_test_x")
    enviados: list[tuple[str, str]] = []

    def _send(phone, texto, *a, **kw):
        enviados.append((phone, texto))
        return f"wamid.ac{len(enviados)}"

    monkeypatch.setattr(panel.messaging, "send_text", _send)
    with Session(entorno_cobranza) as s:
        s.delete(s.get(Client, PHONE_FOLIO))
        s.add(Client(phone=PHONE, name="Cliente Prueba"))
        s.add(ClienteAsesor(phone=PHONE, username=ASESOR, created_by=ASESOR))
        s.commit()
    return enviados


@pytest.fixture()
def enviados(_entorno_autocobro):
    return _entorno_autocobro


def _datos(**extra):
    d = {"phone": PHONE, "concepto": "Regularización en parcialidades", "monto": "1,500.00",
         "total": "9,000.00", "periodicidad": "mensual", "dia": "15", "inicio": FUTURO}
    d.update(extra)
    return d


def _crear(cliente, **extra):
    return cliente.post("/planes-autocobro", data=_datos(**extra), follow_redirects=False)


def _planes(entorno_cobranza):
    with Session(entorno_cobranza) as s:
        return s.exec(select(PlanCobro)).all()


def _plan_activo(entorno_cobranza, **extra) -> int:
    """Un plan con tarjeta registrada: lo que deja el alta de F3 (consentimiento con su tope)."""
    with Session(entorno_cobranza) as s:
        plan = PlanCobro(
            phone=PHONE, concepto="Plan activo", monto_centavos=150000, monto_total_centavos=900000,
            saldo_pendiente_centavos=900000, cargos_previstos=6, dia_cobro=15, fecha_inicio=_hoy_negocio(),
            estado="activo", creado_por=ASESOR, **extra,
        )
        s.add(plan)
        s.flush()
        c = ConsentimientoCobro(
            plan_id=plan.id, phone=PHONE, version_terminos="1", hash_texto="h", texto_mandato="m",
            tope_cargo_centavos=150000, monto_total_centavos=900000, dia_cobro=15,
        )
        s.add(c)
        s.flush()
        plan.consentimiento_id = c.id
        s.add(plan)
        s.commit()
        return plan.id


def _auditoria(entorno_cobranza, accion):
    with Session(entorno_cobranza) as s:
        return s.exec(select(AdminAudit).where(AdminAudit.action == accion)).all()


# ---------------------------------------------------------------------------
# Crear el plan y sacar la liga
# ---------------------------------------------------------------------------


def test_crear_plan_muestra_la_liga_una_vez_y_en_la_base_solo_queda_el_hash(entorno_cobranza):
    r = _crear(_cliente(ASESOR))
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert "https://panel.example/autocobro/" in r.text
    token = r.text.split("https://panel.example/autocobro/")[1].split('"')[0]
    with Session(entorno_cobranza) as s:
        plan = s.exec(select(PlanCobro)).one()
        liga = s.exec(select(LigaAutocobro)).one()
        assert plan.estado == "esperando_cliente" and plan.creado_por == ASESOR
        assert plan.monto_centavos == 150000 and plan.monto_total_centavos == 900000
        assert plan.cargos_previstos == 6 and plan.saldo_pendiente_centavos == 900000
        assert liga.token_hash == autocobro.hash_token(token) and token not in liga.token_hash
        assert autocobro.liga_por_token(s, token)[0] is autocobro.EstadoLiga.OK
    assert len(_auditoria(entorno_cobranza, "autocobro:plan-creado")) == 1


def test_la_pagina_no_vuelve_a_mostrar_la_liga(entorno_cobranza):
    cliente = _cliente(ASESOR)
    _crear(cliente)
    r = cliente.get("/planes-autocobro")
    assert r.status_code == 200 and "/autocobro/" not in r.text.replace("/planes-autocobro", "")
    assert "Esperando al cliente" in r.text


@pytest.mark.parametrize("campo,valor,codigo", [
    ("dia", "29", "dia"), ("dia", "0", "dia"), ("dia", "x", "dia"),
    ("inicio", (_hoy_negocio() - timedelta(days=1)).isoformat(), "fecha"), ("inicio", "no-es-fecha", "fecha"),
    ("inicio", (_hoy_negocio() + timedelta(days=400)).isoformat(), "fecha"),
    ("total", "1,000.00", "total-menor"), ("total", "abc", "total"),
    ("monto", "5.00", "monto-minimo"), ("monto", "x", "monto"),
    ("total", "150,000.00", "cargos"),
    ("periodicidad", "anual", "periodicidad"), ("concepto", "  ", "concepto"), ("phone", "12", "telefono"),
])
def test_datos_invalidos_no_crean_nada(entorno_cobranza, campo, valor, codigo):
    r = _crear(_cliente(ASESOR), **{campo: valor})
    assert r.status_code == 422
    assert panel.ERRORES[codigo] in r.text.replace("&#39;", "'")
    assert _planes(entorno_cobranza) == []
    with Session(entorno_cobranza) as s:
        assert s.exec(select(func.count()).select_from(LigaAutocobro)).one() == 0


def test_el_doble_clic_no_duplica_el_plan(entorno_cobranza):
    cliente = _cliente(ASESOR)
    assert _crear(cliente).status_code == 200
    segundo = _crear(cliente)
    assert segundo.status_code == 422 and panel.ERRORES["plan-vivo"] in segundo.text
    assert len(_planes(entorno_cobranza)) == 1


@pytest.mark.parametrize("ajuste,codigo", [
    ({"stripe_publishable_key": ""}, "sin-llave-publica"),
    ({"public_base_url": ""}, "sin-url-publica"),
    ({"stripe_secret_key": ""}, "sin-stripe"),
])
def test_sin_configuracion_de_stripe_no_se_genera_nada(entorno_cobranza, monkeypatch, ajuste, codigo):
    for k, v in ajuste.items():
        monkeypatch.setattr(settings, k, v)
    r = _crear(_cliente(ASESOR))
    assert r.status_code == 422 and panel.ERRORES[codigo] in r.text
    assert _planes(entorno_cobranza) == []


# ---------------------------------------------------------------------------
# Cliente y alcance
# ---------------------------------------------------------------------------


def test_cliente_nuevo_se_registra_y_entra_a_la_cartera_de_quien_lo_da_de_alta(entorno_cobranza):
    r = _crear(_cliente(OTRO), phone=NUEVO, name="Luisa Nueva")
    assert r.status_code == 200
    with Session(entorno_cobranza) as s:
        c = s.get(Client, NUEVO)
        assert c is not None and c.name == "Luisa Nueva" and c.origen == "autocobro"
        assert s.exec(select(ClienteAsesor).where(ClienteAsesor.phone == NUEVO)).one().username == OTRO


def test_cliente_nuevo_sin_nombre_se_rechaza(entorno_cobranza):
    r = _crear(_cliente(ASESOR), phone=NUEVO)
    assert r.status_code == 422 and panel.ERRORES["nombre"] in r.text
    with Session(entorno_cobranza) as s:
        assert s.get(Client, NUEVO) is None


def test_cliente_de_la_cartera_de_otro_colaborador_se_rechaza_pero_el_admin_si_puede(entorno_cobranza):
    r = _crear(_cliente(OTRO))
    assert r.status_code == 422 and panel.ERRORES["ajeno"] in r.text
    assert _planes(entorno_cobranza) == []
    assert _crear(_cliente(ADMIN)).status_code == 200


def test_cliente_de_otra_oficina_se_rechaza_y_sus_planes_no_se_tocan(entorno_cobranza):
    with Session(entorno_cobranza) as s:
        s.add(Office(nombre="Puebla", slug="puebla", ciudad="Puebla"))
        s.commit()
        otra = s.exec(select(Office).where(Office.nombre == "Puebla")).one().id
        s.add(User(username="paty", password_hash=HASH_CLAVE, is_admin=True, solo_su_oficina=True, office_id=otra))
        s.commit()
    plan_id = _plan_activo(entorno_cobranza)
    paty = _cliente("paty")
    r = _crear(paty)
    assert r.status_code == 422 and panel.ERRORES["otra-oficina"] in r.text
    assert paty.post(f"/planes-autocobro/{plan_id}/pausar", follow_redirects=False).status_code == 404
    assert "Plan activo" not in paty.get("/planes-autocobro").text
    with Session(entorno_cobranza) as s:
        assert s.get(PlanCobro, plan_id).estado == "activo"


def test_un_colaborador_sin_cartera_ni_autoria_no_ve_ni_mueve_el_plan(entorno_cobranza):
    plan_id = _plan_activo(entorno_cobranza)
    otro = _cliente(OTRO)
    assert "Plan activo" not in otro.get("/planes-autocobro").text
    for accion in ("pausar", "cancelar", "enviar", "liga", "liga-copiada"):
        assert otro.post(f"/planes-autocobro/{plan_id}/{accion}", follow_redirects=False).status_code == 404, accion
    assert otro.post(f"/planes-autocobro/{plan_id}/ajustar", data={"dia": "10"}, follow_redirects=False).status_code == 404
    with Session(entorno_cobranza) as s:
        assert s.get(PlanCobro, plan_id).estado == "activo"
    assert "Plan activo" in _cliente(ADMIN).get("/planes-autocobro").text


def test_sin_sesion_redirige_al_login(entorno_cobranza):
    from fastapi.testclient import TestClient

    from app.main import app
    anonimo = TestClient(app, base_url="https://testserver")
    assert anonimo.get("/planes-autocobro", follow_redirects=False).headers["location"] == "/login"
    assert anonimo.post("/planes-autocobro", data=_datos(), follow_redirects=False).headers["location"] == "/login"
    assert _planes(entorno_cobranza) == []


# ---------------------------------------------------------------------------
# Enviar y regenerar la liga
# ---------------------------------------------------------------------------


def test_enviar_manda_la_liga_nueva_y_la_conversacion_guarda_el_aviso_sin_la_liga(entorno_cobranza, enviados):
    cliente = _cliente(ASESOR)
    primera = _crear(cliente).text.split("https://panel.example/autocobro/")[1].split('"')[0]
    with Session(entorno_cobranza) as s:
        s.add(Message(phone=PHONE, direction="IN", body="hola"))
        s.commit()
        plan_id = s.exec(select(PlanCobro)).one().id
    r = cliente.post(f"/planes-autocobro/{plan_id}/enviar", follow_redirects=False)
    assert r.status_code == 200 and panel.OK["enviada"] in r.text
    assert len(enviados) == 1 and enviados[0][0] == PHONE
    url = next(p for p in enviados[0][1].split() if p.startswith("https://panel.example/autocobro/"))
    segunda = url.rsplit("/", 1)[1].rstrip(".")
    assert segunda != primera
    with Session(entorno_cobranza) as s:
        assert autocobro.liga_por_token(s, primera)[0] is autocobro.EstadoLiga.INACTIVA
        assert autocobro.liga_por_token(s, segunda)[0] is autocobro.EstadoLiga.OK
        guardados = [m.body for m in s.exec(select(Message).where(Message.sent_by == ASESOR)).all()]
        assert guardados and all(segunda not in b and "/autocobro/" not in b for b in guardados)


def test_con_la_ventana_cerrada_no_se_manda_pero_la_liga_nueva_se_muestra_para_copiarla(entorno_cobranza, enviados):
    with Session(entorno_cobranza) as s:
        for m in s.exec(select(Message).where(Message.phone == PHONE)).all():
            s.delete(m)
        s.commit()
    cliente = _cliente(ASESOR)
    _crear(cliente)
    plan_id = _planes(entorno_cobranza)[0].id
    r = cliente.post(f"/planes-autocobro/{plan_id}/enviar", follow_redirects=False)
    assert r.status_code == 200 and panel.ERRORES["ventana"] in r.text
    assert "https://panel.example/autocobro/" in r.text and enviados == []


def test_si_whatsapp_rechaza_el_mensaje_la_liga_se_muestra_y_no_queda_aviso(entorno_cobranza, monkeypatch):
    monkeypatch.setattr(panel.messaging, "send_text", lambda *a, **k: None)
    with Session(entorno_cobranza) as s:
        s.add(Message(phone=PHONE, direction="IN", body="hola"))
        s.commit()
    cliente = _cliente(ASESOR)
    _crear(cliente)
    plan_id = _planes(entorno_cobranza)[0].id
    r = cliente.post(f"/planes-autocobro/{plan_id}/enviar", follow_redirects=False)
    assert panel.ERRORES["whatsapp"] in r.text and "https://panel.example/autocobro/" in r.text
    assert _auditoria(entorno_cobranza, "autocobro:liga-enviada") == []


def test_liga_nueva_mata_la_anterior_y_deja_rastro(entorno_cobranza):
    cliente = _cliente(ASESOR)
    primera = _crear(cliente).text.split("https://panel.example/autocobro/")[1].split('"')[0]
    plan_id = _planes(entorno_cobranza)[0].id
    r = cliente.post(f"/planes-autocobro/{plan_id}/liga", follow_redirects=False)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    nueva = r.text.split("https://panel.example/autocobro/")[1].split('"')[0]
    with Session(entorno_cobranza) as s:
        assert autocobro.liga_por_token(s, primera)[0] is autocobro.EstadoLiga.INACTIVA
        assert autocobro.liga_por_token(s, nueva)[0] is autocobro.EstadoLiga.OK
    assert len(_auditoria(entorno_cobranza, "autocobro:liga-nueva")) == 1


def test_un_plan_con_tarjeta_no_admite_liga_nueva(entorno_cobranza):
    plan_id = _plan_activo(entorno_cobranza)
    r = _cliente(ASESOR).post(f"/planes-autocobro/{plan_id}/liga", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/planes-autocobro?err=no-aplica"


def test_copiar_la_liga_queda_en_la_bitacora(entorno_cobranza):
    cliente = _cliente(ASESOR)
    _crear(cliente)
    plan_id = _planes(entorno_cobranza)[0].id
    assert cliente.post(f"/planes-autocobro/{plan_id}/liga-copiada").status_code == 204
    assert len(_auditoria(entorno_cobranza, "autocobro:liga-copiada")) == 1


# ---------------------------------------------------------------------------
# Pausar, reanudar, cancelar
# ---------------------------------------------------------------------------


def test_pausar_y_reanudar(entorno_cobranza):
    plan_id = _plan_activo(entorno_cobranza)
    cliente = _cliente(ASESOR)
    assert cliente.post(f"/planes-autocobro/{plan_id}/pausar", follow_redirects=False).headers["location"].endswith("ok=pausado")
    with Session(entorno_cobranza) as s:
        assert s.get(PlanCobro, plan_id).estado == "pausado"
    assert cliente.post(f"/planes-autocobro/{plan_id}/reanudar", follow_redirects=False).headers["location"].endswith("ok=reanudado")
    with Session(entorno_cobranza) as s:
        assert s.get(PlanCobro, plan_id).estado == "activo"
    assert len(_auditoria(entorno_cobranza, "autocobro:pausado")) == 1 and len(_auditoria(entorno_cobranza, "autocobro:reanudado")) == 1


@pytest.mark.parametrize("accion,estado", [
    ("pausar", "esperando_cliente"), ("pausar", "pausado"), ("reanudar", "activo"),
    ("pausar", "cancelado"), ("reanudar", "completado"), ("cancelar", "completado"), ("cancelar", "cancelado"),
])
def test_una_transicion_fuera_de_su_estado_no_cambia_nada(entorno_cobranza, accion, estado):
    plan_id = _plan_activo(entorno_cobranza)
    with Session(entorno_cobranza) as s:
        p = s.get(PlanCobro, plan_id)
        p.estado = estado
        s.add(p)
        s.commit()
    r = _cliente(ASESOR).post(f"/planes-autocobro/{plan_id}/{accion}", follow_redirects=False)
    assert r.headers["location"] == "/planes-autocobro?err=no-aplica"
    with Session(entorno_cobranza) as s:
        assert s.get(PlanCobro, plan_id).estado == estado


def test_cancelar_cierra_el_mandato_y_las_ligas(entorno_cobranza):
    cliente = _cliente(ASESOR)
    token = _crear(cliente).text.split("https://panel.example/autocobro/")[1].split('"')[0]
    plan_id = _planes(entorno_cobranza)[0].id
    assert cliente.post(f"/planes-autocobro/{plan_id}/cancelar", follow_redirects=False).headers["location"].endswith("ok=cancelado")
    with Session(entorno_cobranza) as s:
        assert s.get(PlanCobro, plan_id).estado == "cancelado" and s.get(PlanCobro, plan_id).fin_at is not None
        assert autocobro.liga_por_token(s, token)[0] is not autocobro.EstadoLiga.OK


def test_cancelar_un_plan_con_tarjeta_revoca_el_consentimiento(entorno_cobranza):
    plan_id = _plan_activo(entorno_cobranza)
    _cliente(ASESOR).post(f"/planes-autocobro/{plan_id}/cancelar", follow_redirects=False)
    with Session(entorno_cobranza) as s:
        c = s.exec(select(ConsentimientoCobro).where(ConsentimientoCobro.plan_id == plan_id)).one()
        assert c.revocado_at is not None and ASESOR in c.motivo_revocacion


# ---------------------------------------------------------------------------
# Ajustar dentro del techo (§7)
# ---------------------------------------------------------------------------


def test_bajar_el_monto_y_mover_el_dia_dentro_del_techo(entorno_cobranza):
    plan_id = _plan_activo(entorno_cobranza)
    r = _cliente(ASESOR).post(f"/planes-autocobro/{plan_id}/ajustar", data={"monto": "1,000.00", "dia": "20"},
                              follow_redirects=False)
    assert r.headers["location"].endswith("ok=ajustado")
    with Session(entorno_cobranza) as s:
        p = s.get(PlanCobro, plan_id)
        assert p.monto_centavos == 100000 and p.dia_cobro == 20 and p.cargos_previstos == 9
        assert p.monto_total_centavos == 900000  # el total no se toca
    assert len(_auditoria(entorno_cobranza, "autocobro:ajustado")) == 1


@pytest.mark.parametrize("datos,codigo", [
    ({"monto": "1,500.01"}, "fuera-del-techo"), ({"monto": "5,000.00"}, "fuera-del-techo"),
    ({"monto": "5.00"}, "monto-minimo"), ({"monto": "x"}, "monto"),
    ({"dia": "29"}, "dia"), ({"dia": "0"}, "dia"), ({"dia": "x"}, "dia"),
    ({"monto": "100.00"}, "cargos"), ({}, "no-aplica"),
])
def test_lo_que_sube_lo_aceptado_o_no_es_valido_se_rechaza_sin_tocar_el_plan(entorno_cobranza, datos, codigo):
    plan_id = _plan_activo(entorno_cobranza)
    r = _cliente(ASESOR).post(f"/planes-autocobro/{plan_id}/ajustar", data=datos, follow_redirects=False)
    assert r.headers["location"] == f"/planes-autocobro?err={codigo}"
    with Session(entorno_cobranza) as s:
        p = s.get(PlanCobro, plan_id)
        assert (p.monto_centavos, p.dia_cobro, p.cargos_previstos) == (150000, 15, 6)


def test_un_dia_malo_junto_a_un_monto_bueno_no_deja_el_ajuste_a_medias(entorno_cobranza):
    plan_id = _plan_activo(entorno_cobranza)
    _cliente(ASESOR).post(f"/planes-autocobro/{plan_id}/ajustar", data={"monto": "1,000.00", "dia": "40"},
                          follow_redirects=False)
    with Session(entorno_cobranza) as s:
        assert s.get(PlanCobro, plan_id).monto_centavos == 150000


def test_sin_consentimiento_vigente_no_hay_nada_que_ajustar(entorno_cobranza):
    plan_id = _plan_activo(entorno_cobranza)
    with Session(entorno_cobranza) as s:
        c = s.exec(select(ConsentimientoCobro)).one()
        c.revocado_at = c.aceptado_at
        s.add(c)
        s.commit()
    r = _cliente(ASESOR).post(f"/planes-autocobro/{plan_id}/ajustar", data={"dia": "10"}, follow_redirects=False)
    assert r.headers["location"] == "/planes-autocobro?err=sin-consentimiento"


def test_un_plan_esperando_al_cliente_no_se_ajusta(entorno_cobranza):
    cliente = _cliente(ASESOR)
    _crear(cliente)
    plan_id = _planes(entorno_cobranza)[0].id
    r = cliente.post(f"/planes-autocobro/{plan_id}/ajustar", data={"dia": "10"}, follow_redirects=False)
    assert r.headers["location"] == "/planes-autocobro?err=no-aplica"


def test_la_pagina_de_ajuste_ofrece_el_techo_aceptado(entorno_cobranza):
    _plan_activo(entorno_cobranza)
    html = _cliente(ASESOR).get("/planes-autocobro").text
    assert "Ajustar dentro de lo aceptado" in html and "máximo $1,500.00" in html


def test_los_textos_de_error_de_la_url_no_se_reflejan_crudos(entorno_cobranza):
    html = _cliente(ASESOR).get("/planes-autocobro?err=<script>alert(1)</script>&ok=<b>x</b>").text
    assert "<script>alert(1)" not in html and "<b>x</b>" not in html


# ---------------------------------------------------------------------------
# La perilla: el panel nace apagado
# ---------------------------------------------------------------------------

RUTAS_DEL_PANEL = [
    ("get", "/planes-autocobro"),
    ("post", "/planes-autocobro"),
    ("post", "/planes-autocobro/{id}/liga"),
    ("post", "/planes-autocobro/{id}/enviar"),
    ("post", "/planes-autocobro/{id}/liga-copiada"),
    ("post", "/planes-autocobro/{id}/pausar"),
    ("post", "/planes-autocobro/{id}/reanudar"),
    ("post", "/planes-autocobro/{id}/cancelar"),
    ("post", "/planes-autocobro/{id}/ajustar"),
]


def test_el_panel_nace_apagado_y_solo_lo_enciende_un_1(monkeypatch):
    """Si naciera encendido, el deploy abriría a todos los colaboradores un panel que manda ligas con
    términos que ningún abogado ha revisado (spec §9)."""
    from app.config import Settings

    monkeypatch.delenv("AUTOCOBRO_PANEL", raising=False)
    assert Settings().autocobro_panel is False, "sin la variable, el panel nació encendido"
    for valor in ("0", "true", "si", ""):
        monkeypatch.setenv("AUTOCOBRO_PANEL", valor)
        assert Settings().autocobro_panel is False, f"AUTOCOBRO_PANEL={valor!r} encendió el panel"
    monkeypatch.setenv("AUTOCOBRO_PANEL", "1")
    assert Settings().autocobro_panel is True


def _huella(entorno_cobranza, plan_id: int) -> tuple:
    """Todo lo que una ruta del panel puede mover: planes, ligas, el plan de prueba y la bitácora."""
    with Session(entorno_cobranza) as s:
        plan = s.get(PlanCobro, plan_id)
        assert plan is not None
        return (
            s.exec(select(func.count()).select_from(PlanCobro)).one(),
            s.exec(select(func.count()).select_from(LigaAutocobro)).one(),
            plan.estado, plan.monto_centavos, plan.dia_cobro,
            s.exec(select(func.count()).select_from(AdminAudit).where(
                AdminAudit.action.like("autocobro:%"))).one(),  # type: ignore[union-attr]
        )


@pytest.mark.parametrize("metodo,ruta", RUTAS_DEL_PANEL)
def test_apagado_ninguna_ruta_del_panel_existe_ni_para_un_admin(entorno_cobranza, enviados, monkeypatch, metodo, ruta):
    """Apagado, el panel no crea, no liga, no manda y no mueve nada: contesta 404 como si no existiera,
    también sin sesión (no hay login al que mandar). Una sola ruta que se salte la perilla bastaría para
    mandar una liga antes de la revisión legal."""
    from fastapi.testclient import TestClient

    from app.main import app

    plan_id = _plan_activo(entorno_cobranza)
    admin = _cliente(ADMIN)
    antes = _huella(entorno_cobranza, plan_id)
    monkeypatch.setattr(settings, "autocobro_panel", False)
    url = ruta.format(id=plan_id)
    extra = {"data": _datos(monto="1,000.00", dia="20")} if metodo == "post" else {}
    for quien, cliente in (("el admin", admin), ("un anónimo", TestClient(app, base_url="https://testserver"))):
        r = getattr(cliente, metodo)(url, follow_redirects=False, **extra)
        assert r.status_code == 404, f"apagado, {metodo.upper()} {url} le respondió {r.status_code} a {quien}"
    assert _huella(entorno_cobranza, plan_id) == antes, f"apagado, {metodo.upper()} {url} movió algo"
    assert enviados == [], "apagado, el panel mandó un WhatsApp"


def test_cobros_nuevo_enlaza_el_panel_solo_con_la_perilla_encendida(entorno_cobranza, monkeypatch):
    """El enlace es la entrada al panel: apagado no debe ofrecer una página que contesta 404."""
    cliente = _cliente(ASESOR)
    assert 'href="/planes-autocobro"' in cliente.get("/cobros/nuevo").text, "encendido, falta el enlace al panel"
    monkeypatch.setattr(settings, "autocobro_panel", False)
    assert "/planes-autocobro" not in cliente.get("/cobros/nuevo").text, "apagado, /cobros/nuevo enlaza el panel"
