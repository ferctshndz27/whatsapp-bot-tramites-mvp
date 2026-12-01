"""CRM Kanban (/crm, app/crm.py): tablero personal, acotado por oficina, y chat JSON.

Misma base que tests/test_admin_oficina.py: dos oficinas, un admin global (jefa1), un admin de
oficina en Puebla (jefe2) y un colaborador por oficina. Aquí se afirma:

- init_db siembra las cuatro etapas del embudo global una sola vez (renombrar o dar de baja una
  no la resucita en el siguiente arranque); son la plantilla del tablero de cada quien.
- el tablero y el chat solo muestran clientes de la oficina del usuario; el admin global ve todo;
  un teléfono de otra oficina por URL responde como «no existe».
- un colaborador ve solo las conversaciones de las solicitudes que toma (folio vigente suyo);
  los admins ven todo su alcance, a los miembros de la oficina y son los únicos que dan de alta.
- «no leídos» = entrantes desde el último saliente; NULL en etapa_crm_id = primera etapa.
- el tablero es PERSONAL (2026-09-29; las reglas finas, en tests/test_tablero.py): cada quien
  abre una copia del embudo global, mueve clientes solo en el suyo —por el ORM, sin tocar
  Client.etapa_crm_id— y crea, renombra, reordena y da de baja SUS etapas; un id de otro
  tablero contesta como uno inexistente, también para el admin global. La baja manda a sus
  clientes a la primera que queda y la última no se puede dar de baja.
- la API contesta 403 JSON a un anónimo, nunca 200.
- una conversación con TODOS sus folios cerrados sale del panel para todos (admins incluidos)
  hasta que se abra otro; vive en «Folios cerrados» (?cerradas=1), la búsqueda la alcanza y
  su chat sigue abriendo por enlace. Los clientes sin folio no cuentan como cerrados.
- el panel del folio (el cajón del chat) trae folio, permisos, etiquetas, notas, cobro,
  seguimiento y compañeros con la MISMA visibilidad que el chat, y sus permisos son los de
  los endpoints —no los de ticket_detail.html, que esconde de más.
- «Mis respuestas» (antes la vista /replies) se guarda, lista y elimina por
  /crm/api/respuestas: son solo de quien las guarda —ni el admin global las ve ni las borra—,
  respetan el tope y los largos de app/replies.py, cada cambio devuelve ya la fila del
  compositor, y /replies solo reenvía a /crm?respuestas=1, que abre el diálogo al cargar.
"""

import asyncio
from datetime import timedelta

import bcrypt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

import app.crm as crm
import app.db as db
from app import eventos, tablero
from app.config import settings
from app.inbox import QUICK_REPLIES
from app.main import app
from app.models import (
    ETAPAS_CRM_DEFAULT,
    Client,
    ClientNote,
    Cobro,
    Conversation,
    CrmColumna,
    CrmEtapa,
    CrmUbicacion,
    Direction,
    FollowUp,
    Label,
    Message,
    Office,
    SavedReply,
    Ticket,
    TicketLabel,
    TicketStatus,
    User,
    utcnow,
)
from app.replies import MAX_REPLIES, MAX_TEXTO, MAX_TITULO

CLAVE = "clave-de-prueba"
HASH = bcrypt.hashpw(CLAVE.encode(), bcrypt.gensalt(rounds=4)).decode()

ANA = "525500000011"      # Tlaxcala, con conversación: 1 saliente y 2 entrantes después
BETO = "525500000012"     # Tlaxcala, sin mensajes ni folio
CARLA = "522200000021"    # Puebla
DORA = "525500000013"     # Tlaxcala, la siembra su propio test: entrantes sin un solo saliente


@pytest.fixture(autouse=True)
def _base(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    monkeypatch.setattr(db, "engine", engine)
    db.init_db()  # siembra Tlaxcala y las etapas del CRM
    monkeypatch.setattr(settings, "mssql_host", "")
    monkeypatch.setattr(settings, "geoip_enabled", False)
    ahora = utcnow()
    with Session(engine) as s:
        s.add(Office(id=2, nombre="Puebla", slug="puebla", ciudad="Puebla"))
        for nombre, admin, solo, oficina in (
            ("jefa1", True, False, 1),   # admin global
            ("jefe1", True, True, 1),    # admin DE OFICINA de Tlaxcala
            ("jefe2", True, True, 2),    # admin DE OFICINA de Puebla
            ("colab1", False, False, 1),
            ("colab2", False, False, 2),
        ):
            s.add(User(username=nombre, password_hash=HASH, is_admin=admin,
                       solo_su_oficina=solo, office_id=oficina))
        # Altas de hace días: el orden del tablero es por actividad (último mensaje o alta)
        # y Ana, que escribió hace 5 minutos, debe ir antes que Beto, que nunca escribió.
        s.add(Client(phone=ANA, name="Ana Lucía Ramírez", office_id=1,
                     created_at=ahora - timedelta(days=3)))
        s.add(Client(phone=BETO, name="Beto Nuñez", office_id=1,
                     created_at=ahora - timedelta(days=2)))
        s.add(Client(phone=CARLA, name="Carla Pérez", office_id=2))
        s.add(Conversation(phone=ANA, state="escalado", office_id=1))
        s.add(Ticket(phone=ANA, client_name="Ana Lucía Ramírez", category="Actas",
                     service_id="acta", service_name="Acta de nacimiento", price_info="$150",
                     status=TicketStatus.TOMADO, assigned_to="colab1", office_id=1))
        s.add(Message(phone=ANA, direction=Direction.IN, body="Hola, ¿cuánto cuesta un acta?",
                      created_at=ahora - timedelta(hours=3)))
        s.add(Message(phone=ANA, direction=Direction.OUT, body="Hola Ana, son $150.",
                      sent_by="colab1", wa_status="read", created_at=ahora - timedelta(hours=2)))
        s.add(Message(phone=ANA, direction=Direction.IN, body="¿Aceptan transferencia?",
                      created_at=ahora - timedelta(minutes=30)))
        s.add(Message(phone=ANA, direction=Direction.IN, body="Y ¿cuánto tarda?",
                      created_at=ahora - timedelta(minutes=5)))
        s.commit()
    yield


@pytest.fixture(autouse=True)
def _sse_entre_loops():
    """sse-starlette 2.4.1 guarda su evento de apagado en una variable de CLASE y lo reutiliza.

    Cada prueba del stream corre su propio `asyncio.run()`, así que la segunda se encuentra un
    `anyio.Event` ligado a un loop ya cerrado y revienta con «bound to a different event loop».
    Es un artefacto de la suite y no de producción, donde el proceso tiene un solo loop de
    principio a fin; la 3.x lo arregla, pero pide starlette 1.x y con ella habría que mover el
    pin de fastapi.
    """
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit_event = None
    AppStatus.should_exit = False
    yield


def _sesion(username: str) -> TestClient:
    cliente = TestClient(app, base_url="https://testserver")
    r = cliente.post("/login", data={"username": username, "password": CLAVE},
                     follow_redirects=False)
    assert r.status_code == 303, f"el login de {username} falló"
    return cliente


def _tablero(username: str, **params) -> dict:
    r = _sesion(username).get("/crm/api/tablero", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _contacto(tablero: dict, phone: str) -> dict:
    return next(c for c in tablero["contactos"] if c["phone"] == phone)


def _etapas() -> list[CrmEtapa]:
    """Las etapas vivas del embudo GLOBAL (la plantilla), no las del tablero de nadie."""
    with Session(db.engine) as s:
        return s.exec(
            select(CrmEtapa).where(CrmEtapa.habilitado == True).order_by(CrmEtapa.ord)  # noqa: E712
        ).all()


def _ids(username: str) -> list[int]:
    """Las etapas del tablero de esa persona, en su orden (lo siembra si es su primera vez)."""
    return [e["id"] for e in _tablero(username)["etapas"]]


# ---------------------------------------------------------------------------
# Siembra de etapas
# ---------------------------------------------------------------------------

def test_init_db_siembra_las_etapas_del_plan_una_sola_vez():
    etapas = _etapas()
    assert [(e.nombre, e.color) for e in etapas] == list(ETAPAS_CRM_DEFAULT)
    assert [e.ord for e in etapas] == [0, 1, 2, 3]
    db.init_db()  # el cron también arranca init_db: no duplica
    assert len(_etapas()) == 4


def test_una_etapa_renombrada_o_dada_de_baja_no_vuelve_al_arrancar():
    with Session(db.engine) as s:
        primera, ultima = _etapas()[0], _etapas()[-1]
        primera = s.get(CrmEtapa, primera.id)
        primera.nombre = "Prospecto"
        ultima = s.get(CrmEtapa, ultima.id)
        ultima.habilitado = False
        s.add(primera)
        s.add(ultima)
        s.commit()
    db.init_db()
    nombres = [e.nombre for e in _etapas()]
    assert nombres == ["Prospecto", "En Negociación", "Seguimiento"]


# ---------------------------------------------------------------------------
# Página y acceso
# ---------------------------------------------------------------------------

def test_la_pagina_abre_para_cualquier_usuario_con_sesion_y_no_para_un_anonimo():
    for quien in ("jefa1", "jefe2", "colab1"):
        r = _sesion(quien).get("/crm")
        assert r.status_code == 200, quien
        assert 'id="crm-datos"' in r.text and "crm.js" in r.text
        # La pestaña del navegador se llama como la entrada del menú.
        assert "<title>WhatsApp</title>" in r.text
    anonimo = TestClient(app, base_url="https://testserver")
    r = anonimo.get("/crm", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_el_menu_lateral_trae_la_entrada_del_crm():
    html = _sesion("colab1").get("/crm").text
    assert 'href="/crm" aria-current="page"' in html


def test_estrategia_va_junto_a_transferir_y_no_es_una_seccion_del_cajon():
    """«Estrategia» mueve el chat a otra etapa del tablero de quien mira. Va en el riel justo
    después de «Transferir», pero sin data-seccion: crm-panel.js toma esas píldoras para abrir
    el cajón y apagarlas sin folio, y la etapa es del chat, no del folio. Su menú vive fuera del
    riel —el overflow-x del riel lo recortaría— y justo después, para que el Tab llegue a él."""
    import re

    html = _sesion("colab1").get("/crm").text
    riel = re.search(r'<nav class="chat-acciones" id="crm-acciones".*?</nav>', html, re.S).group(0)
    botones = re.findall(r"<button\b([^>]*)>(.*?)</button>", riel, re.S)
    assert 'data-seccion="transferir"' in botones[-2][0]
    atributos, texto = botones[-1]
    assert re.sub(r"<[^>]+>|\s+", " ", texto).split()[-1] == "Estrategia"
    assert 'id="crm-btn-estrategia"' in atributos and "data-seccion" not in atributos
    assert 'aria-expanded="false"' in atributos and 'aria-controls="crm-estrategia"' in atributos
    assert "disabled" not in atributos

    despues = html[html.index(riel) + len(riel):]
    assert re.match(r'\s*<div class="estrategia-menu" id="crm-estrategia" hidden>', despues)
    menu = despues[: despues.index("</div>")]
    assert "<fieldset" in menu and "<legend" in menu and 'role="status"' in menu

    # Cada etapa: casilla nativa, nombre y el contador; y el JS y el CSS del menú se cargan.
    opcion = re.search(r'<template id="crm-tpl-estrategia-opcion">(.*?)</template>', html, re.S).group(1)
    assert 'type="checkbox"' in opcion and "estrategia-nombre" in opcion and "estrategia-num" in opcion
    assert "js/crm-estrategia.js" in html and "css/crm-estrategia.css" in html


def _luminancia(hex_color: str) -> float:
    canales = [int(hex_color.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lineal = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in canales]
    return 0.2126 * lineal[0] + 0.7152 * lineal[1] + 0.0722 * lineal[2]


def _contraste(a: str, b: str) -> float:
    claro, oscuro = sorted((_luminancia(a), _luminancia(b)), reverse=True)
    return (claro + 0.05) / (oscuro + 0.05)


def test_el_contador_de_estrategia_es_un_circulo_oliva_con_numero_blanco_legible():
    """El contador de cada etapa: círculo verde oliva (--olive) con el número en blanco, a
    contraste AA de texto pequeño (4.5:1). Aclarar el oliva lo rompe sin que se note a simple
    vista: el «olive» puro, #808000, da 4.2:1."""
    import pathlib
    import re

    tokens = pathlib.Path("static/css/tokens.css").read_text(encoding="utf-8")
    oliva = re.search(r"--olive:\s*(#[0-9a-fA-F]{6})\s*;", tokens).group(1)
    css = pathlib.Path("static/css/crm-estrategia.css").read_text(encoding="utf-8")
    regla = re.search(r"\.crm \.estrategia-num \{(.*?)\}", css, re.S).group(1)
    assert re.search(r"background:\s*var\(--olive\)\s*;", regla)
    assert re.search(r"(?<![-\w])color:\s*#fff\s*;", regla)
    assert re.search(r"border-radius:\s*999px\s*;", regla)
    assert _contraste(oliva, "#ffffff") >= 4.5
    assert _contraste("#808000", "#ffffff") < 4.5  # por qué no el «olive» de nombre


def test_la_tarjeta_trae_el_icono_de_whatsapp_y_no_el_select_mover_a():
    """El select «Mover a…» (card-move) ya no existe: mover un chat sin arrastrar es «Estrategia»,
    en el chat. Donde terminaba, al final del pie de la tarjeta, va el ícono de WhatsApp. Es
    decorativo (aria-hidden): el número de no leídos y el nombre accesible de la tarjeta ya lo
    dicen, y un lector de pantalla no tiene por qué anunciar un dibujo."""
    import re

    html = _sesion("colab1").get("/crm").text
    assert "card-move" not in html
    tarjeta = re.search(r'<template id="crm-tpl-card">(.*?)</template>', html, re.S).group(1)
    assert "<select" not in tarjeta
    pie = re.search(r'<div class="card-bottom">(.*?)</div>', tarjeta, re.S).group(1)
    icono = re.search(r'<span class="card-wa" aria-hidden="true">\s*<svg\b([^>]*)>', pie)
    assert icono, "falta el ícono de WhatsApp en el pie de la tarjeta"
    assert 'focusable="false"' in icono.group(1) and 'fill="currentColor"' in icono.group(1)
    assert pie.index("card-wa") > pie.index("card-time")


def test_el_icono_de_whatsapp_timbra_poco_y_respeta_reducir_movimiento():
    """Con mensajes nuevos el ícono timbra, pero acotado: lo que se mueve más de 5 s necesita un
    botón para pararlo (WCAG 2.2.2, nivel A), y solo si el sistema no pide reducir el movimiento.
    Gris sin pendientes y verde azulado con pendientes, los dos a 3:1 sobre la tarjeta blanca
    (1.4.11); el verde de marca no llega y por eso solo pinta la onda, que es adorno."""
    import pathlib
    import re

    css = pathlib.Path("static/css/crm.css").read_text(encoding="utf-8")
    assert ".card-move" not in css
    paleta = dict(re.findall(r"(--wa-[a-z0-9-]+):\s*(#[0-9A-Fa-f]{6})", css))
    base = re.search(r"\.crm \.card-wa \{(.*?)\}", css, re.S).group(1)
    pendientes = re.search(r"\.crm \.card-wa\.has-unread \{(.*?)\}", css, re.S).group(1)
    gris = paleta[re.search(r"(?<![-\w])color:\s*var\((--wa-[a-z0-9-]+)\)", base).group(1)]
    verde = paleta[re.search(r"(?<![-\w])color:\s*var\((--wa-[a-z0-9-]+)\)", pendientes).group(1)]
    assert _contraste(gris, "#ffffff") >= 3 and _contraste(verde, "#ffffff") >= 3
    assert _contraste(paleta["--wa-green"], "#ffffff") < 3  # por qué no el verde de marca

    # El timbre solo existe dentro de prefers-reduced-motion: no-preference, y acaba solo. El único
    # retraso admitido es el desfase (negativo) con que una tarjeta repintada a media animación
    # retoma el timbre donde iba, en vez de empezarlo otra vez.
    bloque = re.search(r"@media \(prefers-reduced-motion: no-preference\) \{(.*?)\n\}", css, re.S).group(1)
    timbres = re.findall(
        r"animation:\s*([a-z-]+)\s+([\d.]+)s\s+[a-z-]+\s+(?:var\(--wa-desfase, 0s\)\s+)?(\d+)\s*;", bloque
    )
    assert {nombre for nombre, _, _ in timbres} == {"crm-wa-timbre", "crm-wa-onda"}
    assert all(float(segundos) * int(veces) <= 5 for _, segundos, veces in timbres)
    # crm.js cuenta el mismo total para saber cuánto le queda a un timbre que se repintó.
    js = pathlib.Path("static/js/crm.js").read_text(encoding="utf-8")
    timbre_ms = int(re.search(r"var TIMBRE_MS = (\d+);", js).group(1))
    assert {round(float(segundos) * int(veces) * 1000) for _, segundos, veces in timbres} == {timbre_ms}
    assert "animation" not in css.replace(bloque, "")
    assert "@keyframes crm-wa-timbre" in css and "@keyframes crm-wa-onda" in css


def test_la_api_contesta_403_json_a_un_anonimo():
    anonimo = TestClient(app, base_url="https://testserver")
    for metodo, ruta in (
        ("GET", "/crm/api/tablero"),
        ("GET", "/crm/api/pendientes"),
        ("GET", f"/crm/api/chat/{ANA}"),
        ("GET", f"/crm/api/panel/{ANA}"),
        ("POST", "/crm/api/etapas"),
        # PUT y DELETE tampoco entran en el barrido de anónimos de tests/test_authz.py.
        ("PUT", "/crm/api/etapas"),
        ("PUT", "/crm/api/etapas/1"),
        ("DELETE", "/crm/api/etapas/1"),
        ("PUT", f"/crm/api/contactos/{ANA}/etapa"),
        ("POST", "/crm/api/contactos"),
        ("GET", "/crm/api/respuestas"),
        ("POST", "/crm/api/respuestas"),
        # DELETE no entra en el barrido de anónimos de tests/test_authz.py (solo GET y POST).
        ("DELETE", "/crm/api/respuestas/1"),
    ):
        r = anonimo.request(metodo, ruta, json={}, follow_redirects=False)
        assert r.status_code == 403, (metodo, ruta, r.status_code)
        assert r.json() == {"error": "Sesión requerida"}


def test_los_datos_de_arranque_dicen_quien_es_y_que_puede():
    import json
    import re

    def datos(quien):
        html = _sesion(quien).get("/crm").text
        return json.loads(re.search(r'id="crm-datos">(.*?)</script>', html, re.S).group(1))

    assert datos("jefa1")["admin"] and datos("jefa1")["admin_global"]
    assert datos("jefe2")["admin"] and not datos("jefe2")["admin_global"]
    assert not datos("colab1")["admin"]
    d = datos("colab1")
    assert d["usuario"] == "colab1" and d["ventana_horas"] == 24 and d["chat_inicial"] is None
    assert d["respuestas_rapidas"] and all({"title", "text"} <= set(q) for q in d["respuestas_rapidas"])
    html = _sesion("colab1").get(f"/crm?chat={ANA}").text
    assert f'"chat_inicial": "{ANA}"' in html
    html = _sesion("colab1").get("/crm?chat=<script>").text
    assert '"chat_inicial": null' in html


def test_ir_al_cliente_abre_su_chat_con_el_numero_como_lo_peguen():
    """El campo «Ir al cliente» de la barra (E3 de la extensión del panel lateral) manda lo
    tecleado tal cual en ?chat=, y el servidor lo lleva al formato canónico: el mismo en que el
    webhook y la migración de teléfonos guardan al cliente."""
    import json
    import re

    sesion = _sesion("colab1")

    def chat_inicial(valor):
        html = sesion.get("/crm", params={"chat": valor}).text
        return json.loads(re.search(r'id="crm-datos">(.*?)</script>', html, re.S).group(1))["chat_inicial"]

    # El número de Ana como lo pega un asesor: de WhatsApp Web, con el 1 de los móviles, solo
    # los diez dígitos nacionales o con paréntesis y guion.
    for como_llega in ("+52 1 55 0000 0011", "+52 55 0000 0011", "5215500000011", "55 0000 0011", "(55) 0000-0011", ANA):
        assert chat_inicial(como_llega) == ANA, como_llega
    for basura in ("", "ana", "12345", "<script>", "1" * 16):
        assert chat_inicial(basura) is None, basura
    # El campo vive en la barra y es un GET a /crm con el número en `chat`: sin JS propio.
    html = sesion.get("/crm").text
    form = re.search(r'<form[^>]*id="crm-ir-cliente"[^>]*>.*?</form>', html, re.S).group(0)
    assert 'action="/crm"' in form and 'method="get"' in form and 'name="chat"' in form
    assert "Ir al cliente" in form


def _ayuda_folio(html: str) -> str:
    """El <dialog> de la ayuda «Folio manual», con los espacios y saltos de línea colapsados."""
    import re

    dlg = re.search(r'<dialog id="crm-dlg-ayuda-folio".*?</dialog>', html, re.S)
    assert dlg, "/crm ya no trae el diálogo de la ayuda «Folio manual»"
    return " ".join(dlg.group(0).split())


def _celular(username: str, phone: str | None) -> None:
    with Session(db.engine) as s:
        u = s.exec(select(User).where(User.username == username)).one()
        u.phone = phone
        s.add(u)
        s.commit()


def test_la_ayuda_del_folio_manual_dice_los_pasos_del_agente_en_orden(monkeypatch):
    """La ayuda «Folio manual» de la barra (E4 de la extensión del panel lateral) cuenta el alta
    manual como la hace el agente (app/alta_manual_barrido.py y app/alta_manual_dialogo.py):
    reenviar desde el celular del usuario, esperar la pregunta, número, nombre si es nuevo,
    trámite y asignado, resumen con la invitación, y el folio con el material en su chat. Si la
    ayuda se desordena o pierde un paso, el colaborador sigue instrucciones que el agente no da."""
    import re

    monkeypatch.setattr(settings, "alta_manual_enabled", True)
    monkeypatch.setattr(settings, "alta_manual_espera_s", 45)
    _celular("colab1", "+52 1 33 1234 5678")
    html = _sesion("colab1").get("/crm").text
    barra = re.search(r'<header class="crm-toolbar">.*?</header>', html, re.S)
    assert barra, "/crm ya no trae la barra"
    assert 'id="crm-btn-ayuda-folio"' in barra.group(0), "el botón de la ayuda ya no está en la barra"
    assert 'aria-controls="crm-dlg-ayuda-folio"' in barra.group(0)
    texto = _ayuda_folio(html)
    pasos = re.findall(r"<li>(.*?)</li>", texto)
    debe_decir = (
        "Desde el celular registrado en tu usuario (+52 1 33 1234 5678), reenvíale al WhatsApp del agente",
        "espera unos 45 segundos: el agente te va a preguntar el número de WhatsApp del cliente",
        "Confirma el número con «Sí» o responde «Corregir» para escribirlo de nuevo. Si el cliente es nuevo, el agente te pide su nombre.",
        "Elige el trámite de la lista (o escribe su nombre) y a quién se lo asignas",
        "Revisa el resumen y responde «Sí» («No» te deja cambiar el trámite). Si el cliente todavía no acepta mensajes del agente",
        "lo que reenviaste queda en el chat del cliente, aquí en el CRM",
    )
    assert len(pasos) == len(debe_decir), pasos
    for paso, frase in zip(pasos, debe_decir, strict=True):
        assert frase in paso, (frase, paso)
    assert "escribe «cancelar» en cualquier momento" in texto
    # Encendida y con celular, ningún aviso; sí la advertencia de que todo lo que mande cuenta.
    assert "crm-ayuda-folio-apagada" not in texto and "crm-ayuda-folio-sin-celular" not in texto
    assert "el agente toma todo lo que le mandes desde ese celular" in texto


def test_la_ayuda_del_folio_manual_avisa_si_esta_apagada_o_falta_el_celular(monkeypatch):
    """Con la perilla apagada el agente atiende al colaborador como a un cliente, y sin un celular
    válido en su usuario no lo reconoce (conversation._colaborador_del_alta): en los dos casos la
    ayuda lo dice, en vez de prometer un folio que no va a nacer. El aviso nombra la perilla con
    la etiqueta que muestra el Estudio, para que el admin la encuentre."""
    from app.agent_settings import CONFIG_EDITABLE

    monkeypatch.setattr(settings, "alta_manual_enabled", False)
    texto = _ayuda_folio(_sesion("colab1").get("/crm").text)
    assert 'id="crm-ayuda-folio-apagada"' in texto, "apagada, la ayuda no avisa"
    assert f"«{CONFIG_EDITABLE['alta_manual_enabled'].etiqueta}»" in texto
    # colab1 nació sin celular (como todo usuario que da de alta un admin en /users).
    assert 'id="crm-ayuda-folio-sin-celular"' in texto and "Desde tu celular," in texto
    assert "el agente toma todo lo que le mandes" not in texto

    # Un celular que no se puede normalizar cuenta como ninguno: el agente tampoco lo reconocería.
    monkeypatch.setattr(settings, "alta_manual_enabled", True)
    _celular("colab1", "12345")
    texto = _ayuda_folio(_sesion("colab1").get("/crm").text)
    assert "crm-ayuda-folio-apagada" not in texto, "encendida, la ayuda sigue diciendo que está apagada"
    assert 'id="crm-ayuda-folio-sin-celular"' in texto and "12345" not in texto

    _celular("colab1", "33 1234 5678")
    texto = _ayuda_folio(_sesion("colab1").get("/crm").text)
    assert "crm-ayuda-folio-sin-celular" not in texto and "(33 1234 5678)" in texto


# ---------------------------------------------------------------------------
# Tablero: alcance, forma y conteos
# ---------------------------------------------------------------------------

def test_el_tablero_solo_trae_clientes_de_la_oficina_del_usuario():
    assert {c["phone"] for c in _tablero("jefe1")["contactos"]} == {ANA, BETO}
    assert {c["phone"] for c in _tablero("jefe2")["contactos"]} == {CARLA}
    assert {c["phone"] for c in _tablero("jefa1")["contactos"]} == {ANA, BETO, CARLA}


def test_un_colaborador_ve_solo_las_conversaciones_de_las_solicitudes_que_toma():
    # Ana tiene el folio tomado por colab1; Beto no tiene folio: colab1 solo ve a Ana.
    assert [c["phone"] for c in _tablero("colab1")["contactos"]] == [ANA]
    assert _tablero("colab2")["contactos"] == []
    assert _sesion("colab2").get(f"/crm/api/chat/{CARLA}").status_code == 404
    with Session(db.engine) as s:
        s.add(Ticket(phone=BETO, client_name="Beto Nuñez", category="CURP", service_id="curp",
                     service_name="CURP certificada", price_info="$80",
                     status=TicketStatus.TOMADO, assigned_to="colab1", office_id=1))
        s.commit()
    assert {c["phone"] for c in _tablero("colab1")["contactos"]} == {ANA, BETO}
    # Un folio nuevo de Ana que toma otro asesor ya NO le quita la conversación a colab1
    # mientras su folio siga abierto: cada quien la ve con SU folio. Reescrita a propósito
    # (2026-09-25): antes el folio más nuevo «se llevaba» la conversación entera, y con la
    # asignación por servicio el dueño del otro trámite dejaba de ver a su cliente.
    with Session(db.engine) as s:
        s.add(Ticket(phone=ANA, client_name="Ana Lucía Ramírez", category="Actas",
                     service_id="acta-def", service_name="Acta de defunción", price_info="$150",
                     status=TicketStatus.TOMADO, assigned_to="jefe1", office_id=1,
                     created_at=utcnow() + timedelta(seconds=5)))
        s.commit()
    tarjeta = _contacto(_tablero("colab1"), ANA)
    assert tarjeta["ticket"]["assigned_to"] == "colab1", "la tarjeta de colab1 muestra el folio de otro"
    assert tarjeta["ticket"]["service_name"] == "Acta de nacimiento"
    assert _sesion("colab1").get(f"/crm/api/chat/{ANA}").status_code == 200
    # Cuando SU folio se cierra, la conversación es de quien tiene el abierto: el vigente manda.
    with Session(db.engine) as s:
        propio = s.exec(
            select(Ticket).where(Ticket.phone == ANA, Ticket.assigned_to == "colab1")
        ).one()
        propio.status = TicketStatus.CERRADO
        s.add(propio)
        s.commit()
    assert [c["phone"] for c in _tablero("colab1")["contactos"]] == [BETO]
    assert _sesion("colab1").get(f"/crm/api/chat/{ANA}").status_code == 404
    assert _sesion("colab1").put(f"/crm/api/contactos/{ANA}/etapa", json={"etapa_id": 2}).status_code == 404
    # Los admins siguen viendo a todos, y la tira de miembros es solo de ellos.
    assert {c["phone"] for c in _tablero("jefe1")["contactos"]} == {ANA, BETO}
    assert _tablero("colab1")["miembros"] == [] and _tablero("colab1")["oficinas"] == []


def test_forma_del_contacto_no_leidos_ventana_folio_y_etapa_por_defecto():
    t = _tablero("jefe1")
    ids = [e["id"] for e in t["etapas"]]
    ana = _contacto(t, ANA)
    assert ana["name"] == "Ana Lucía Ramírez" and ana["initials"] == "AL"
    assert ana["etapa_id"] == ids[0]  # NULL = primera etapa
    assert ana["unread"] == 2         # dos entrantes después del último saliente
    assert ana["last_message"]["body"] == "Y ¿cuánto tarda?"
    assert ana["last_message"]["direction"] == "in"
    assert ana["ventana"]["abierta"] is True and ana["ventana"]["nunca"] is False
    assert ana["ventana"]["texto"] != "cerrada"
    assert ana["ticket"]["status"] == "tomado" and ana["ticket"]["assigned_to"] == "colab1"
    assert ana["bot_pausado"] is True and ana["provider"] == "meta"
    assert ana["bloqueado"] is False and ana["labels"] == []
    beto = _contacto(t, BETO)
    assert beto["last_message"] is None and beto["unread"] == 0 and beto["ticket"] is None
    assert beto["ventana"] == {"abierta": False, "texto": "cerrada", "urgente": False, "nunca": True}
    assert beto["bot_pausado"] is False
    # Ana tiene actividad más reciente que Beto: va primero
    assert [c["phone"] for c in t["contactos"]] == [ANA, BETO]
    assert t["counts"] == {str(ids[0]): 2, str(ids[1]): 0, str(ids[2]): 0, str(ids[3]): 0}
    assert t["total"] == 2
    assert t["etapas"][0]["count"] == 2


def test_no_leidos_sin_ningun_saliente_y_sin_contar_los_mensajes_ocultos():
    """Los dos casos que _agregar deriva en SQL y que un recorrido en Python daba gratis.

    Sin un solo saliente no hay corte del cual contar: TODO lo entrante está sin contestar —es
    el COALESCE a 0 del agregado, y sin él `id > NULL` devolvería cero no leídos en silencio,
    justo en la conversación más urgente, la que nadie ha contestado nunca—. Y un mensaje
    oculto (lo que hace /inbox/{phone}/messages/{id}/delete) no cuenta ni como no leído ni como
    último mensaje: son dos filtros distintos de la consulta, y es fácil poner solo uno.
    """
    ahora = utcnow()
    visible = ahora - timedelta(minutes=10)
    with Session(db.engine) as s:
        s.add(Client(phone=DORA, name="Dora Solís", office_id=1))
        s.add(Message(phone=DORA, direction=Direction.IN, body="Buenas tardes",
                      created_at=ahora - timedelta(minutes=20)))
        s.add(Message(phone=DORA, direction=Direction.IN, body="¿Siguen abiertos?",
                      created_at=visible))
        s.add(Message(phone=DORA, direction=Direction.IN, body="Mensaje retirado",
                      created_at=ahora - timedelta(minutes=1), habilitado=False))
        s.commit()
    dora = _contacto(_tablero("jefe1"), DORA)
    assert dora["unread"] == 2
    assert dora["last_message"]["body"] == "¿Siguen abiertos?"
    assert dora["last_seen"] == crm._iso(visible)
    assert dora["ventana"]["abierta"] is True


def test_el_material_que_reenvio_un_colaborador_no_abre_la_ventana_ni_cuenta_como_visto():
    """El alta manual (ext-cse, B6) muda al chat del cliente lo que el colaborador le reenvió a A:
    entrantes con el teléfono del cliente y el colaborador en `sent_by`. El cliente nunca le
    escribió a A, así que su ventana sigue en «nunca» y no hay «visto»; si se contaran, el CRM
    ofrecería escribirle texto libre que el proveedor rechaza. Sí cuenta como no leído: es material
    nuevo para quien atiende el folio."""
    eva = "525500000014"
    with Session(db.engine) as s:
        s.add(Client(phone=eva, name="Eva Torres", office_id=1))
        s.add(Message(phone=eva, direction=Direction.IN, body="Necesito mi acta", sent_by="colab1",
                      created_at=utcnow() - timedelta(minutes=3)))
        s.commit()
    c = _contacto(_tablero("jefe1"), eva)
    assert c["ventana"] == {"abierta": False, "texto": "cerrada", "urgente": False, "nunca": True}
    assert c["last_seen"] is None
    assert c["unread"] == 1 and c["last_message"]["body"] == "Necesito mi acta"


def test_la_busqueda_ignora_acentos_y_formato_del_telefono():
    assert [c["phone"] for c in _tablero("jefe1", q="ramirez")["contactos"]] == [ANA]
    assert [c["phone"] for c in _tablero("jefe1", q="NUÑEZ")["contactos"]] == [BETO]
    assert [c["phone"] for c in _tablero("jefe1", q="+52 55 0000 0012")["contactos"]] == [BETO]
    assert [c["phone"] for c in _tablero("jefe1", q="0000001")["contactos"]] == [ANA, BETO]
    t = _tablero("jefe1", q="ramirez")
    assert t["total"] == 1 and sum(t["counts"].values()) == 1
    assert _tablero("jefe1", q="carla")["contactos"] == []  # es de Puebla
    # El colaborador busca solo entre lo suyo: Beto no tiene folio suyo.
    assert _tablero("colab1", q="NUÑEZ")["contactos"] == []


# ---------------------------------------------------------------------------
# Tablero personal: de dónde sale
# ---------------------------------------------------------------------------

def test_cada_quien_abre_un_tablero_propio_copiado_del_embudo_global():
    """Mismas etapas, orden y colores que el embudo global, con ids propios: lo que uno haga
    con las suyas no puede tocar las de otro. Y el primer día cada cliente se ve donde estaba
    en el embudo global (Ana en «Seguimiento» para todos), para que el cambio a tablero
    personal no revuelva el trabajo de nadie."""
    with Session(db.engine) as s:
        ana = s.get(Client, ANA)
        ana.etapa_crm_id = _etapas()[2].id
        s.add(ana)
        s.commit()
    vistos: dict[str, list[int]] = {}
    for quien in ("jefa1", "jefe1", "colab1"):
        t = _tablero(quien)
        assert [(e["nombre"], e["color"]) for e in t["etapas"]] == list(ETAPAS_CRM_DEFAULT), quien
        vistos[quien] = [e["id"] for e in t["etapas"]]
        assert _contacto(t, ANA)["etapa_id"] == vistos[quien][2], f"{quien} no ve a Ana donde estaba"
    todos = [i for ids in vistos.values() for i in ids]
    assert len(todos) == len(set(todos)), "dos personas comparten columnas"


# ---------------------------------------------------------------------------
# Mover de etapa
# ---------------------------------------------------------------------------

def test_mover_de_etapa_solo_cambia_el_tablero_de_quien_mueve():
    """Reescrita a propósito (2026-09-29, tablero personal): antes mover escribía
    Client.etapa_crm_id y movía a Ana en el tablero de todos. Ahora escribe la ubicación de
    quien mueve —por el ORM, así el espejo la ve— y el embudo global queda congelado."""
    ids = _ids("colab1")
    r = _sesion("colab1").put(f"/crm/api/contactos/{ANA}/etapa", json={"etapa_id": ids[2]})
    assert r.status_code == 200, r.text
    assert r.json()["etapa_id"] == ids[2] and r.json()["phone"] == ANA
    with Session(db.engine) as s:
        ubicacion = s.exec(select(CrmUbicacion).where(CrmUbicacion.phone == ANA)).one()
        assert (ubicacion.username, ubicacion.columna_id) == ("colab1", ids[2])
        assert ubicacion.movida_at is not None
        ana = s.get(Client, ANA)
        assert ana.etapa_crm_id is None and ana.etapa_crm_por is None, "mover reescribió el embudo global"
    assert _contacto(_tablero("colab1"), ANA)["etapa_id"] == ids[2]
    assert _sesion("colab1").get(f"/crm/api/chat/{ANA}").json()["contacto"]["etapa_id"] == ids[2]
    t = _tablero("jefe1")
    de_jefe = [e["id"] for e in t["etapas"]]
    assert _contacto(t, ANA)["etapa_id"] == de_jefe[0], "mover en el tablero de colab1 movió a Ana en el de jefe1"
    assert t["counts"][str(de_jefe[0])] == 2 and t["counts"][str(de_jefe[2])] == 0


def test_mover_valida_la_etapa_y_no_cruza_de_oficina_ni_de_tablero():
    ids = _ids("colab1")
    ajena = _ids("jefe1")[1]
    c = _sesion("colab1")
    assert c.put(f"/crm/api/contactos/{ANA}/etapa", json={"etapa_id": "2"}).status_code == 400
    assert c.put(f"/crm/api/contactos/{ANA}/etapa", json={"etapa_id": 9999}).status_code == 400
    assert c.put(f"/crm/api/contactos/{ANA}/etapa", json={}).status_code == 400
    # Una etapa del tablero de otro no existe para colab1, aunque vea al cliente.
    r = c.put(f"/crm/api/contactos/{ANA}/etapa", json={"etapa_id": ajena})
    assert r.status_code == 400 and r.json() == {"error": "La etapa no existe"}
    r = c.put(f"/crm/api/contactos/{CARLA}/etapa", json={"etapa_id": ids[1]})
    assert r.status_code == 404 and r.json() == {"error": "No existe"}
    r = c.put("/crm/api/contactos/5299999999999/etapa", json={"etapa_id": ids[1]})
    assert r.status_code == 404
    with Session(db.engine) as s:
        assert s.exec(select(CrmUbicacion)).all() == [], "un movimiento rechazado dejó ubicación"
    # el admin de oficina de Puebla sí mueve a Carla en su tablero, y el global a Ana en el suyo
    r = _sesion("jefe2").put(f"/crm/api/contactos/{CARLA}/etapa", json={"etapa_id": _ids("jefe2")[1]})
    assert r.status_code == 200
    r = _sesion("jefa1").put(f"/crm/api/contactos/{ANA}/etapa", json={"etapa_id": _ids("jefa1")[3]})
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# Etapas: cada quien las de su tablero
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("quien", ["jefe2", "colab1"])
def test_cualquiera_administra_las_etapas_de_su_tablero_sin_tocar_las_de_nadie(quien):
    """Reescrita a propósito (2026-09-29): antes un colaborador o un admin de oficina recibía
    403 aquí. Ahora cualquiera crea, renombra, recolorea, reordena y da de baja las de SU
    tablero, y ni el embudo global ni el tablero del admin global se enteran."""
    antes_jefa = _tablero("jefa1")["etapas"]
    c = _sesion(quien)
    ids = _ids(quien)
    r = c.post("/crm/api/etapas", json={"nombre": "Por cobrar"})
    assert r.status_code == 201, r.text
    nueva = r.json()["id"]
    assert c.put(f"/crm/api/etapas/{ids[0]}", json={"nombre": "Prospecto", "color": "#3949AB"}).status_code == 200
    assert c.put("/crm/api/etapas", json={"orden": [nueva, *ids]}).status_code == 200
    assert c.delete(f"/crm/api/etapas/{ids[3]}").status_code == 200
    propias = _tablero(quien)["etapas"]
    assert [e["nombre"] for e in propias] == ["Por cobrar", "Prospecto", "En Negociación", "Seguimiento"]
    assert propias[1]["color"] == "#3949AB"
    assert _tablero("jefa1")["etapas"] == antes_jefa, "el tablero del admin global cambió"
    assert [(e.nombre, e.color) for e in _etapas()] == list(ETAPAS_CRM_DEFAULT), "el embudo global cambió"


def test_nadie_toca_las_etapas_de_otro_ni_siquiera_el_admin_global():
    """Un id de otro tablero contesta igual que uno inventado —404 al editar o dar de baja,
    400 al reordenar o al mover ahí— y no cambia nada. El admin global tampoco pasa: el tablero
    es de la persona, como sus respuestas guardadas."""
    de_colab = _tablero("colab1")["etapas"]
    ids = [e["id"] for e in de_colab]
    for quien in ("colab2", "jefe1", "jefa1"):
        c = _sesion(quien)
        propios = _ids(quien)
        r = c.put(f"/crm/api/etapas/{ids[0]}", json={"nombre": "Mía"})
        assert r.status_code == 404 and r.json() == {"error": "La etapa no existe"}, quien
        assert c.delete(f"/crm/api/etapas/{ids[1]}").status_code == 404, quien
        assert c.put("/crm/api/etapas", json={"orden": ids}).status_code == 400, quien
        assert c.put("/crm/api/etapas", json={"orden": [*propios[:-1], ids[0]]}).status_code == 400, quien
    # jefe1 ve a Ana (es de su oficina), pero no puede dejarla en una columna de colab1.
    assert _sesion("jefe1").put(f"/crm/api/contactos/{ANA}/etapa", json={"etapa_id": ids[2]}).status_code == 400
    assert _tablero("colab1")["etapas"] == de_colab


def test_crear_renombrar_y_dar_de_baja_una_etapa_de_mi_tablero():
    """Reescrita a propósito (2026-09-29): las validaciones de siempre, sobre el tablero propio.
    Dos cambios de contrato: el nombre repetido se mide solo contra las etapas VIVAS de la
    persona, y crear una con el nombre de una dada de baja da una columna nueva en vez de
    revivir la vieja (revivirla le devolvería los clientes que su baja mandó a otra)."""
    c = _sesion("colab1")
    r = c.post("/crm/api/etapas", json={"nombre": "  Por   cobrar ", "color": "#ffb300"})
    assert r.status_code == 201, r.text
    nueva = r.json()
    assert nueva["nombre"] == "Por cobrar" and nueva["color"] == "#FFB300"
    assert nueva["ord"] == 4 and nueva["count"] == 0
    r = c.post("/crm/api/etapas", json={"nombre": "por COBRAR"})
    assert r.status_code == 409 and r.json() == {"error": "Ya tienes una etapa con ese nombre"}
    assert c.post("/crm/api/etapas", json={"nombre": ""}).status_code == 400
    assert c.post("/crm/api/etapas", json={"nombre": "Ok", "color": "rojo"}).status_code == 400
    assert c.post("/crm/api/etapas", json={"nombre": "x" * 41}).status_code == 400
    # Los nombres son por tablero: jefe1 puede tener su propia «Por cobrar».
    assert _sesion("jefe1").post("/crm/api/etapas", json={"nombre": "Por cobrar"}).status_code == 201

    # Sin «ord» desde la revisión de seguridad: el orden se cambia reordenando el tablero.
    r = c.put(f"/crm/api/etapas/{nueva['id']}", json={"nombre": "Cobrado"})
    assert r.status_code == 200 and r.json()["nombre"] == "Cobrado" and r.json()["ord"] == 4
    assert c.put(f"/crm/api/etapas/{nueva['id']}", json={"nombre": "seguimiento"}).status_code == 409
    assert c.put(f"/crm/api/etapas/{nueva['id']}", json={}).status_code == 400
    assert c.put("/crm/api/etapas/9999", json={"nombre": "Nada"}).status_code == 404

    # Ana pasa a la etapa nueva; al darla de baja va a la primera que queda.
    c.put(f"/crm/api/contactos/{ANA}/etapa", json={"etapa_id": nueva["id"]})
    primera = _ids("colab1")[0]
    r = c.delete(f"/crm/api/etapas/{nueva['id']}")
    assert r.status_code == 200
    assert r.json() == {"deleted": nueva["id"], "moved": 1, "target_id": primera}
    assert _contacto(_tablero("colab1"), ANA)["etapa_id"] == primera
    with Session(db.engine) as s:
        assert s.get(CrmColumna, nueva["id"]).habilitado is False
    assert c.delete(f"/crm/api/etapas/{nueva['id']}").status_code == 404
    r = c.post("/crm/api/etapas", json={"nombre": "cobrado"})
    assert r.status_code == 201 and r.json()["id"] != nueva["id"] and r.json()["count"] == 0


def test_el_put_de_una_etapa_ya_no_cambia_su_orden():
    """Revisión de seguridad (2026-09-29): `ord` era el único número libre que ahora puede mandar
    cualquier colaborador, y en el espejo es un INT. Una fila con ord > 2^31 —dada de baja, ya
    nadie la edita— cortaba CADA backfill en crm_columnas, antes de reparar mensajes, chat de
    equipo y demás. Reordenar tiene su propio PUT, que numera 0..n-1; este ya no toca el orden."""
    c = _sesion("colab1")
    etapas = _tablero("colab1")["etapas"]
    primera = etapas[0]["id"]
    for cuerpo in ({"ord": 1}, {"ord": 2**31}, {"nombre": "Otra", "ord": 0}):
        r = c.put(f"/crm/api/etapas/{primera}", json=cuerpo)
        assert r.status_code == 400, cuerpo
        assert r.json() == {"error": "El orden se cambia reordenando el tablero, no etapa por etapa"}
    assert _tablero("colab1")["etapas"] == etapas, "un PUT rechazado cambió el tablero"


def test_nombres_con_caracteres_de_control_o_sustitutos_sueltos_son_400():
    """Un sustituto UTF-16 suelto no se puede guardar en SQLite (era un 500 con traza en el log)
    y un ESC o un NUL en el nombre llegaban crudos al log y al espejo. Ninguno sirve en el
    nombre de una columna."""
    c = _sesion("colab1")
    primera = _ids("colab1")[0]
    crudos = (
        '{"nombre": "Mala \\ud800"}',
        '{"nombre": "Roja \\u001b[31m"}',
        '{"nombre": "Con \\u0000 nulo"}',
    )
    for cuerpo in crudos:
        cabeceras = {"content-type": "application/json"}
        r = c.post("/crm/api/etapas", content=cuerpo, headers=cabeceras)
        assert r.status_code == 400 and r.json() == {"error": "El nombre tiene caracteres no válidos"}, cuerpo
        r = c.put(f"/crm/api/etapas/{primera}", content=cuerpo, headers=cabeceras)
        assert r.status_code == 400, cuerpo
    assert [e["nombre"] for e in _tablero("colab1")["etapas"]] == [n for n, _ in ETAPAS_CRM_DEFAULT]
    # Los que sí son de un nombre de verdad siguen entrando: acentos, eñes y emoji.
    assert c.post("/crm/api/etapas", json={"nombre": "Señas ✅ pagó"}).status_code == 201


def test_un_id_fuera_de_rango_contesta_como_uno_que_no_existe():
    """Un id de ruta más allá del INTEGER de SQLite era un OverflowError (500); contesta como
    cualquier id que no es del tablero de quien pregunta."""
    c = _sesion("colab1")
    enorme = 2**63
    assert c.put(f"/crm/api/etapas/{enorme}", json={"nombre": "X"}).status_code == 404
    assert c.delete(f"/crm/api/etapas/{enorme}").status_code == 404


def test_el_tope_de_etapas_por_persona_se_contesta_con_409(monkeypatch):
    monkeypatch.setattr(tablero, "MAX_COLUMNAS", 5)
    c = _sesion("colab1")
    assert c.post("/crm/api/etapas", json={"nombre": "Quinta"}).status_code == 201
    r = c.post("/crm/api/etapas", json={"nombre": "Sexta"})
    assert r.status_code == 409
    assert r.json() == {"error": "Máximo 5 etapas en tu tablero — elimina alguna."}
    assert len(_ids("colab1")) == 5


def test_la_unica_etapa_no_se_puede_dar_de_baja():
    c = _sesion("jefa1")
    ids = _ids("jefa1")
    for i in ids[1:]:
        assert c.delete(f"/crm/api/etapas/{i}").status_code == 200
    r = c.delete(f"/crm/api/etapas/{ids[0]}")
    assert r.status_code == 400
    assert r.json() == {"error": "No se puede eliminar la única etapa"}
    assert _ids("jefa1") == [ids[0]]
    assert len(_etapas()) == 4, "dar de baja en el tablero propio tocó el embudo global"


def test_reordenar_las_etapas_de_mi_tablero():
    """PUT sobre la colección: el orden nuevo persiste, vuelve ya aplicado y ningún cliente
    cambia de columna. Una lista que no trae cada etapa propia exactamente una vez es un 400 y
    no toca nada, y el tablero de otra persona sigue en su orden."""
    c = _sesion("jefe1")
    t = _tablero("jefe1")
    ids = [e["id"] for e in t["etapas"]]
    antes = {x["phone"]: x["etapa_id"] for x in t["contactos"]}
    nuevo = [ids[2], ids[0], ids[3], ids[1]]
    r = c.put("/crm/api/etapas", json={"orden": nuevo})
    assert r.status_code == 200, r.text
    assert [e["id"] for e in r.json()] == nuevo and [e["ord"] for e in r.json()] == [0, 1, 2, 3]
    despues = _tablero("jefe1")
    assert [e["id"] for e in despues["etapas"]] == nuevo
    assert {x["phone"]: x["etapa_id"] for x in despues["contactos"]} == antes, "reordenar movió clientes"
    for malo in (
        {"orden": nuevo[:-1]},
        {"orden": [*nuevo, nuevo[0]]},
        {"orden": [str(i) for i in nuevo]},
        {"orden": "1,2,3,4"},
        {},
    ):
        r = c.put("/crm/api/etapas", json=malo)
        assert r.status_code == 400, malo
        assert r.json() == {"error": "El orden debe traer cada una de tus etapas una sola vez"}
    assert [e["id"] for e in _tablero("jefe1")["etapas"]] == nuevo
    assert [e["nombre"] for e in _tablero("jefa1")["etapas"]] == [n for n, _ in ETAPAS_CRM_DEFAULT]


# ---------------------------------------------------------------------------
# Alta de contacto desde el tablero
# ---------------------------------------------------------------------------

def test_el_alta_nace_en_la_oficina_de_quien_la_hace_con_telefono_canonico():
    ids = _ids("jefe2")
    alta = {"name": "  Dora Ibarra ", "phone": "+52 1 33 4444 5555", "etapa_id": ids[1]}
    # Un colaborador no da de alta: el contacto nacería sin folio y él no lo vería.
    assert _sesion("colab2").post("/crm/api/contactos", json=alta).status_code == 403
    # Una etapa del tablero de otro no sirve para dar de alta, y el rechazo no crea al cliente.
    r = _sesion("jefe2").post("/crm/api/contactos", json=dict(alta, etapa_id=_ids("jefa1")[1]))
    assert r.status_code == 400 and r.json() == {"error": "La etapa no existe"}
    with Session(db.engine) as s:
        assert s.get(Client, "523344445555") is None
    r = _sesion("jefe2").post("/crm/api/contactos", json=alta)
    assert r.status_code == 201, r.text
    nuevo = r.json()
    assert nuevo["phone"] == "523344445555" and nuevo["name"] == "Dora Ibarra"
    assert nuevo["etapa_id"] == ids[1] and nuevo["initials"] == "DI"
    with Session(db.engine) as s:
        cliente = s.get(Client, "523344445555")
        assert cliente.office_id == 2 and cliente.origen == "manual"
        # Reescrito a propósito (2026-09-29): la columna del alta es del tablero de quien la
        # hizo, no del embudo global, que ya nadie escribe.
        assert cliente.etapa_crm_id is None and cliente.etapa_crm_por is None
        ubicacion = s.exec(select(CrmUbicacion).where(CrmUbicacion.phone == "523344445555")).one()
        assert (ubicacion.username, ubicacion.columna_id) == ("jefe2", ids[1])
    assert _contacto(_tablero("jefe2"), "523344445555")["etapa_id"] == ids[1]
    # El admin global lo ve (alcanza Puebla), en la copia de SU primera etapa.
    assert _contacto(_tablero("jefa1"), "523344445555")["etapa_id"] == _ids("jefa1")[0]
    assert "523344445555" not in {c["phone"] for c in _tablero("jefe1")["contactos"]}


def test_el_alta_es_una_sola_escritura_con_su_columna(monkeypatch):
    """Revisión de corrección (2026-09-29): el alta guardaba al cliente y, en otro commit, su
    ubicación. Si lo segundo fallaba, quedaba un contacto sin su columna ni fila de auditoría, y
    el reintento contestaba «ya existe». Cliente y columna van juntos: o los dos, o ninguno."""
    ids = _ids("jefe1")
    alta = {"name": "Eva Mora", "phone": "5511112222", "etapa_id": ids[2]}

    def falla(*args, **kwargs):
        raise RuntimeError("la base no contestó")

    # context() y no undo(): undo() deshace TAMBIÉN el cambio de engine del fixture _base, y
    # el resto de la prueba correría contra la base real de quien la ejecuta.
    with monkeypatch.context() as m:
        m.setattr(tablero, "ubicar", falla)
        with pytest.raises(RuntimeError):
            _sesion("jefe1").post("/crm/api/contactos", json=alta)
    with Session(db.engine) as s:
        assert s.get(Client, "525511112222") is None, "quedó un contacto a medias"
    r = _sesion("jefe1").post("/crm/api/contactos", json=alta)
    assert r.status_code == 201 and r.json()["etapa_id"] == ids[2], "el reintento no pudo dar el alta"


def test_el_alta_rechaza_telefono_invalido_nombre_vacio_y_repetidos():
    c = _sesion("jefe1")
    assert c.post("/crm/api/contactos", json={"name": "X", "phone": "123"}).status_code == 400
    assert c.post("/crm/api/contactos", json={"name": "  ", "phone": "5512345678"}).status_code == 400
    r = c.post("/crm/api/contactos", json={"name": "Otra Ana", "phone": ANA})
    assert r.status_code == 409 and "Ya existe" in r.json()["error"]
    r = c.post("/crm/api/contactos", json={"name": "Otra Carla", "phone": CARLA})
    assert r.status_code == 409 and "otra oficina" in r.json()["error"]
    with Session(db.engine) as s:
        assert s.get(Client, ANA).name == "Ana Lucía Ramírez"


# ---------------------------------------------------------------------------
# Chat JSON
# ---------------------------------------------------------------------------

def test_el_chat_trae_el_hilo_completo_la_ventana_y_las_respuestas_rapidas():
    r = _sesion("colab1").get(f"/crm/api/chat/{ANA}")
    assert r.status_code == 200, r.text
    chat = r.json()
    assert [m["direction"] for m in chat["mensajes"]] == ["in", "out", "in", "in"]
    assert chat["mensajes"][1]["mio"] is True and chat["mensajes"][1]["wa_status"] == "read"
    assert chat["mensajes"][0]["mio"] is False
    assert chat["contacto"]["phone"] == ANA and chat["contacto"]["unread"] == 2
    assert chat["ventana"]["abierta"] is True
    assert chat["bot_pausado"] is True and chat["agente_activo"] is True
    assert chat["ticket"]["id"] and chat["provider"] == "meta" and chat["bloqueado"] is False
    assert chat["respuestas_rapidas"]
    # otro asesor: el mismo saliente no es «suyo»
    otro = _sesion("jefa1").get(f"/crm/api/chat/{ANA}").json()
    assert otro["mensajes"][1]["mio"] is False


def test_el_chat_de_otra_oficina_responde_como_no_existe():
    r = _sesion("colab1").get(f"/crm/api/chat/{CARLA}")
    assert r.status_code == 404 and r.json() == {"error": "No existe"}
    assert _sesion("jefe2").get(f"/crm/api/chat/{CARLA}").status_code == 200
    assert _sesion("jefa1").get(f"/crm/api/chat/{CARLA}").status_code == 200
    assert _sesion("colab1").get("/crm/api/chat/5299999999999").status_code == 404


def test_un_mensaje_oculto_no_sale_en_el_hilo_ni_cuenta_como_no_leido():
    with Session(db.engine) as s:
        m = s.exec(select(Message).where(Message.body == "Y ¿cuánto tarda?")).one()
        m.habilitado = False
        s.add(m)
        s.commit()
    chat = _sesion("colab1").get(f"/crm/api/chat/{ANA}").json()
    assert len(chat["mensajes"]) == 3 and chat["contacto"]["unread"] == 1


# ---------------------------------------------------------------------------
# Miembros de la oficina
# ---------------------------------------------------------------------------

def test_el_tablero_trae_a_los_miembros_de_la_oficina_con_su_estado_y_cuantos_atienden():
    with Session(db.engine) as s:
        oficina1 = s.get(Office, 1).nombre
        colab1 = s.exec(select(User).where(User.username == "colab1")).one()
        colab1.estado = "ocupado"
        s.add(colab1)
        # Un usuario dado de baja no es miembro de nada.
        s.add(User(username="baja1", password_hash=HASH, habilitado=False, office_id=1))
        s.commit()

    # La tira es de los admins: el colaborador no la recibe.
    assert _tablero("colab1")["miembros"] == []
    t = _tablero("jefe1")
    assert [m["username"] for m in t["miembros"]] == ["colab1", "jefa1", "jefe1"]
    assert [o["nombre"] for o in t["oficinas"]] == [oficina1]
    colab = next(m for m in t["miembros"] if m["username"] == "colab1")
    assert colab["estado"] == "ocupado" and colab["atiende"] == 1  # Ana: folio tomado por colab1
    assert colab["oficina"] == oficina1 and colab["admin"] is False
    assert colab["initials"] == "CO" and colab["avatar_color"].startswith("#")
    jefa = next(m for m in t["miembros"] if m["username"] == "jefa1")
    assert jefa["estado"] == "disponible" and jefa["atiende"] == 0 and jefa["admin"] is True

    # Puebla ve a los suyos; el admin global a todos, ordenados por oficina.
    assert [m["username"] for m in _tablero("jefe2")["miembros"]] == ["colab2", "jefe2"]
    todos = _tablero("jefa1")
    assert [(m["username"], m["oficina"]) for m in todos["miembros"]] == [
        ("colab1", oficina1), ("jefa1", oficina1), ("jefe1", oficina1),
        ("colab2", "Puebla"), ("jefe2", "Puebla"),
    ]
    assert [o["nombre"] for o in todos["oficinas"]] == [oficina1, "Puebla"]

    # El conteo describe lo que se ve: con la búsqueda sin Ana, colab1 no atiende a nadie.
    buscado = _tablero("jefe1", q="beto")
    assert next(m for m in buscado["miembros"] if m["username"] == "colab1")["atiende"] == 0


# ---------------------------------------------------------------------------
# Conectado al bot: lo que entra por el webhook aparece en el CRM de su oficina
# ---------------------------------------------------------------------------

NUEVO = "525500000099"
SECRETO_WEBHOOK = "secreto-webhook-crm"


def _sobre_meta(texto: str, phone: str, wamid: str, phone_number_id: str) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "5212200000001", "phone_number_id": phone_number_id},
            "messages": [{
                "from": phone, "id": wamid, "timestamp": "1700000000",
                "type": "text", "text": {"body": texto},
            }],
        }}]}],
    }


def test_un_mensaje_que_entra_por_el_webhook_aparece_en_el_tablero_y_el_chat_de_su_oficina(monkeypatch):
    """La misma ruta HTTP que usa Meta: POST /webhook firmado → conversation → Message.

    El número de Puebla recibe el mensaje, así que el cliente nace en Puebla: lo ven
    colab2 y jefe2 en su tablero y su chat, colab1 no. Y el bot contesta, así que el
    último mensaje es un saliente sin asesor (el JS lo pinta como «Bot»)."""
    import hashlib
    import hmac
    import json

    import app.webhook as webhook
    import app.whatsapp_client as whatsapp_client

    monkeypatch.setattr(settings, "app_secret", SECRETO_WEBHOOK)
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    monkeypatch.setattr(webhook, "resolver_oficina_meta",
                        lambda pnid: 2 if pnid == "PNID-PUEBLA" else None)
    enviados: list[str] = []
    monkeypatch.setattr(whatsapp_client, "send_text",
                        lambda phone, body: enviados.append("text") or "wamid.OUT1")
    monkeypatch.setattr(whatsapp_client, "send_list",
                        lambda phone, body, button, rows: enviados.append("list") or "wamid.OUT2")
    monkeypatch.setattr(whatsapp_client, "send_buttons",
                        lambda phone, body, buttons, content_sid=None: enviados.append("buttons") or "wamid.OUT3")

    texto = "Hola, quiero mi acta de nacimiento"
    cuerpo = json.dumps(_sobre_meta(texto, NUEVO, "wamid.IN-CRM-1", "PNID-PUEBLA")).encode()
    firma = "sha256=" + hmac.new(SECRETO_WEBHOOK.encode(), cuerpo, hashlib.sha256).hexdigest()
    r = TestClient(app).post(
        "/webhook", content=cuerpo,
        headers={"content-type": "application/json", "x-hub-signature-256": firma},
    )
    assert r.status_code == 200, r.text
    assert enviados, "el bot debía contestar"

    puebla = _tablero("jefe2")
    nuevo = _contacto(puebla, NUEVO)
    assert nuevo["last_message"]["direction"] == "out" and nuevo["last_message"]["sent_by"] is None
    assert nuevo["ventana"]["abierta"] is True and nuevo["unread"] == 0  # el bot ya contestó
    assert nuevo["bot_pausado"] is False and nuevo["provider"] == "meta"
    assert NUEVO not in {c["phone"] for c in _tablero("colab1")["contactos"]}
    # Todavía no hay folio tomado: el colaborador de Puebla no lo ve; su admin sí.
    assert NUEVO not in {c["phone"] for c in _tablero("colab2")["contactos"]}
    assert _sesion("colab2").get(f"/crm/api/chat/{NUEVO}").status_code == 404

    chat = _sesion("jefe2").get(f"/crm/api/chat/{NUEVO}").json()
    assert chat["mensajes"][0]["direction"] == "in" and chat["mensajes"][0]["body"] == texto
    assert chat["mensajes"][-1]["direction"] == "out" and chat["mensajes"][-1]["sent_by"] is None
    assert _sesion("colab1").get(f"/crm/api/chat/{NUEVO}").status_code == 404

    # Un segundo mensaje del cliente vuelve a contar como no leído hasta que alguien conteste.
    cuerpo = json.dumps(_sobre_meta("¿Cuánto cuesta?", NUEVO, "wamid.IN-CRM-2", "PNID-PUEBLA")).encode()
    firma = "sha256=" + hmac.new(SECRETO_WEBHOOK.encode(), cuerpo, hashlib.sha256).hexdigest()
    assert TestClient(app).post(
        "/webhook", content=cuerpo,
        headers={"content-type": "application/json", "x-hub-signature-256": firma},
    ).status_code == 200
    with Session(db.engine) as s:
        n_in = len(s.exec(select(Message).where(Message.phone == NUEVO, Message.direction == Direction.IN)).all())
    assert n_in == 2


# ---------------------------------------------------------------------------
# Fase B: la ruta vieja del chat reenvía al CRM
# ---------------------------------------------------------------------------

def test_la_ruta_vieja_del_chat_reenvia_al_crm_y_conserva_el_error_del_envio():
    c = _sesion("colab1")
    r = c.get(f"/inbox/{ANA}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/crm?chat={ANA}"
    # volver, folio y todo se descartan; err viaja porque el compositor del CRM lo muestra
    r = c.get(f"/inbox/{ANA}?err=window&volver=//evil.com&folio=1&todo=1", follow_redirects=False)
    assert r.headers["location"] == f"/crm?chat={ANA}&err=window"
    r = c.get(f"/inbox/{ANA}?err=<script>", follow_redirects=False)
    assert r.headers["location"] == f"/crm?chat={ANA}"
    assert c.get("/inbox/no-es-telefono", follow_redirects=False).headers["location"] == "/crm"
    anonimo = TestClient(app, base_url="https://testserver")
    assert anonimo.get(f"/inbox/{ANA}", follow_redirects=False).headers["location"] == "/login"
    # El envío desde el CRM sigue el mismo camino: el ?err= llega hasta la página del CRM.
    # Beto tiene que ser de colab1: desde AUTHZ-2 (auditoría 2026-09) un colaborador no le
    # escribe a un cliente sin folio suyo —antes esta línea pasaba justo por ese hueco—.
    with Session(db.engine) as s:
        s.add(Ticket(phone=BETO, client_name="Beto Nuñez", category="CURP", service_id="curp",
                     service_name="CURP", price_info="$80",
                     status=TicketStatus.TOMADO, assigned_to="colab1", office_id=1))
        s.commit()
    r = c.post(f"/inbox/{BETO}/send", data={"body": "hola"}, follow_redirects=True)
    assert r.status_code == 200 and str(r.url).endswith(f"/crm?chat={BETO}&err=window")


# ---------------------------------------------------------------------------
# Panel del folio: el cajón lateral del chat
# ---------------------------------------------------------------------------

def _panel(username: str, phone: str = ANA, status: int = 200) -> dict:
    r = _sesion(username).get(f"/crm/api/panel/{phone}")
    assert r.status_code == status, r.text
    return r.json()


def _folio() -> Ticket:
    with Session(db.engine) as s:
        return s.exec(select(Ticket).where(Ticket.phone == ANA)).first()


def test_el_panel_trae_folio_permisos_contadores_y_companeros_de_la_oficina_del_folio():
    d = _panel("colab1")
    assert d["nombre"] == "Ana Lucía Ramírez"
    assert d["ticket"]["service_name"] == "Acta de nacimiento"
    assert d["ticket"]["status"] == "tomado" and d["ticket"]["assigned_to"] == "colab1"
    permisos = d["permisos"]
    assert permisos["atiende"] and permisos["estado"] and permisos["notas"]
    assert permisos["terminar"] and permisos["soltar"] and permisos["transferir"]
    assert not permisos["es_admin"] and not permisos["tomar"] and not permisos["agente"]
    # Compañeros: gente de la oficina DEL FOLIO (Tlaxcala), sin uno mismo.
    assert [c["username"] for c in d["companeros"]] == ["jefa1", "jefe1"]
    assert d["contadores"] == {"etiquetas": 0, "notas": 0, "cobro": 0, "seguimiento": 0}


def test_el_panel_respeta_la_misma_visibilidad_que_el_chat():
    _panel("jefe2", ANA, status=404)   # admin de otra oficina
    _panel("colab2", ANA, status=404)  # colaborador de otra oficina
    # Colaborador sin folio vigente suyo: tampoco, aunque el cliente sea de su oficina.
    _panel("colab1", BETO, status=404)
    _panel("colab1", CARLA, status=404)


def test_el_admin_que_no_atiende_termina_y_suelta_pero_no_toca_estado_ni_notas():
    """ticket_detail.html esconde los cuatro bloques; el backend sí distingue."""
    permisos = _panel("jefa1")["permisos"]
    assert permisos["es_admin"] and not permisos["atiende"]
    assert not permisos["estado"] and not permisos["notas"] and not permisos["transferir"]
    assert permisos["terminar"] and permisos["soltar"] and permisos["cobrar"]
    # Etiquetar y agendar seguimiento son de equipo: cualquiera de la oficina.
    assert permisos["etiquetas"] and permisos["seguimiento"]


def test_una_conversacion_sin_folio_solo_deja_la_nota_del_cliente():
    with Session(db.engine) as s:
        s.add(ClientNote(phone=BETO, author="jefa1", body="Prefiere llamadas después de las 6."))
        s.commit()
    d = _panel("jefa1", BETO)
    assert d["ticket"] is None and d["cobro"] is None
    assert d["etiquetas"] == [] and d["seguimientos"] == [] and d["companeros"] == []
    apagados = ("estado", "notas", "terminar", "soltar", "tomar", "etiquetas",
                "seguimiento", "transferir", "cobrar", "generar_cobro")
    assert not any(d["permisos"][k] for k in apagados)
    assert [n["texto"] for n in d["notas_cliente"]] == ["Prefiere llamadas después de las 6."]
    assert d["notas_cliente"][0]["autor"] == "jefa1"
    assert d["contadores"]["notas"] == 1


def test_un_folio_sin_dueno_se_puede_tomar_desde_el_cajon():
    with Session(db.engine) as s:
        folio = s.exec(select(Ticket).where(Ticket.phone == ANA)).first()
        folio.assigned_to = None
        folio.status = TicketStatus.NUEVO
        s.add(folio)
        s.commit()
    permisos = _panel("jefa1")["permisos"]
    assert permisos["tomar"] and not permisos["atiende"]
    # Sin dueño no hay nada que soltar ni a quién transferir.
    assert not permisos["soltar"] and not permisos["transferir"]


def test_las_etiquetas_y_los_recordatorios_del_panel_son_los_del_folio_vigente():
    folio = _folio()
    with Session(db.engine) as s:
        urgente = Label(nombre="urgente", color="#f43f5e")
        retirada = Label(nombre="retirada", color="#123456")
        s.add(urgente)
        s.add(retirada)
        s.commit()
        s.refresh(urgente)
        s.refresh(retirada)
        s.add(TicketLabel(ticket_id=folio.id, label_id=urgente.id))
        s.add(TicketLabel(ticket_id=folio.id, label_id=retirada.id, habilitado=False))
        s.add(FollowUp(ticket_id=folio.id, username="colab1", note="pedir el acta del papá",
                       due_at=utcnow() + timedelta(days=1)))
        s.add(FollowUp(ticket_id=folio.id, username="colab1", note="ya cerrado",
                       due_at=utcnow(), done_at=utcnow()))
        s.commit()
    d = _panel("colab1")
    assert [e["nombre"] for e in d["etiquetas"]] == ["urgente"]
    assert d["etiquetas"][0]["color"] == "#f43f5e"
    # El datalist ofrece TODAS las del sistema, puestas o no.
    assert sorted(d["catalogo_etiquetas"]) == ["retirada", "urgente"]
    assert [f["note"] for f in d["seguimientos"]] == ["pedir el acta del papá"]
    assert d["contadores"]["etiquetas"] == 1 and d["contadores"]["seguimiento"] == 1


def test_el_resumen_del_cobro_usa_los_mismos_textos_que_la_vista_del_folio():
    import pathlib

    folio = _folio()
    with Session(db.engine) as s:
        s.add(Cobro(ticket_id=folio.id, phone=ANA, concepto=f"Acta de nacimiento (folio #{folio.id})",
                    monto_centavos=15000, estado="pendiente", creado_por="colab1",
                    token_verificacion="tok-de-prueba", url_pago="https://pay.example/abc"))
        s.commit()
    cobro = _panel("colab1")["cobro"]
    c = cobro["cobros"][0]
    assert (c["badge_clase"], c["badge_texto"]) == ("tomado", "⏳ Pendiente de pago")
    assert c["monto"] == "$150.00 MXN" and c["url"] == "https://pay.example/abc"
    assert c["url_texto"] == "Abrir link de pago"
    assert c["puede_enviar"] and c["puede_cancelar"] and c["puede_reconciliar"]
    assert c["puede_confirmar"] and not c["puede_avisar"]
    assert "Generado por colab1" in c["pie"]
    # El monto se prellena con lo que el bot le COTIZÓ al cliente.
    assert cobro["monto_sugerido"] == "150.00" and cobro["monto_cotizado"] == "$150.00 MXN"
    assert cobro["concepto_sugerido"] == f"Acta de nacimiento (folio #{folio.id})"
    # El mapeo de estados vive en dos lados a propósito; que no se separen.
    plantilla = pathlib.Path("templates/_cobro.html").read_text(encoding="utf-8")
    for clase, texto in crm.BADGE_COBRO.values():
        assert f'<span class="badge {clase}">{texto}</span>' in plantilla, texto


def test_el_token_del_formulario_de_cobro_es_nuevo_en_cada_consulta():
    """Es lo único que evita el cobro duplicado por doble clic."""
    cliente = _sesion("colab1")
    uno = cliente.get(f"/crm/api/panel/{ANA}").json()["cobro"]["token_form"]
    dos = cliente.get(f"/crm/api/panel/{ANA}").json()["cobro"]["token_form"]
    assert uno and dos and uno != dos


# ---------------------------------------------------------------------------
# Folios cerrados: salen del panel, viven en su pestaña
# ---------------------------------------------------------------------------

def _cerrar_folio_de_ana() -> None:
    with Session(db.engine) as s:
        folio = s.exec(select(Ticket).where(Ticket.phone == ANA)).first()
        folio.status = TicketStatus.CERRADO
        s.add(folio)
        s.commit()


def _telefonos(tablero: dict) -> list[str]:
    return [c["phone"] for c in tablero["contactos"]]


def test_un_folio_cerrado_saca_la_conversacion_del_panel_para_todos():
    _cerrar_folio_de_ana()
    for quien in ("jefa1", "colab1"):
        assert ANA not in _telefonos(_tablero(quien)), quien
        cerradas = _tablero(quien, cerradas=1)["contactos"]
        assert [c["phone"] for c in cerradas] == [ANA], quien
        assert cerradas[0]["cerrada"] is True


def test_un_cliente_sin_folio_sigue_en_el_panel_y_no_cuenta_como_cerrado():
    """Sin esto, dar de alta un contacto desde el tablero lo haría desaparecer."""
    _cerrar_folio_de_ana()
    beto = _contacto(_tablero("jefa1"), BETO)
    assert beto["ticket"] is None and beto["cerrada"] is False
    assert BETO not in _telefonos(_tablero("jefa1", cerradas=1))


def test_un_folio_nuevo_devuelve_la_conversacion_al_panel():
    _cerrar_folio_de_ana()
    with Session(db.engine) as s:
        s.add(Ticket(phone=ANA, client_name="Ana Lucía Ramírez", category="CURP",
                     service_id="curp", service_name="CURP certificada", price_info="$80",
                     status=TicketStatus.NUEVO, assigned_to="colab1", office_id=1))
        s.commit()
    for quien in ("jefa1", "colab1"):
        ana = _contacto(_tablero(quien), ANA)
        assert ana["cerrada"] is False and ana["ticket"]["status"] == "nuevo", quien
        assert ANA not in _telefonos(_tablero(quien, cerradas=1)), quien


def test_la_busqueda_encuentra_tambien_las_conversaciones_cerradas():
    _cerrar_folio_de_ana()
    por_nombre = _tablero("jefa1", q="ramirez")["contactos"]
    assert [c["phone"] for c in por_nombre] == [ANA] and por_nombre[0]["cerrada"] is True
    assert _telefonos(_tablero("colab1", q="0011")) == [ANA]


def test_ocultar_no_es_prohibir_el_chat_de_un_folio_cerrado_abre_por_enlace():
    """«💬 Abrir chat» del folio, la ficha y Mi día enlazan a /crm?chat=: no pueden romperse."""
    _cerrar_folio_de_ana()
    for quien in ("jefa1", "colab1"):
        r = _sesion(quien).get(f"/crm/api/chat/{ANA}")
        assert r.status_code == 200, (quien, r.text)
        assert r.json()["contacto"]["cerrada"] is True


def test_los_conteos_del_panel_solo_cuentan_lo_que_se_ve():
    antes = _tablero("jefa1")["total"]
    _cerrar_folio_de_ana()
    despues = _tablero("jefa1")
    assert despues["total"] == antes - 1
    assert sum(despues["counts"].values()) == despues["total"]


def test_las_cerradas_se_filtran_antes_del_tope_de_contactos(monkeypatch):
    """Si el filtro corriera después del tope, un histórico de cerradas más recientes
    dejaría fuera a las conversaciones abiertas."""
    monkeypatch.setattr(crm, "LIMITE_CONTACTOS", 1)
    zoe = "525500000099"
    with Session(db.engine) as s:
        s.add(Client(phone=zoe, name="Zoe Cerrada", office_id=1))  # la alta más reciente
        s.add(Ticket(phone=zoe, client_name="Zoe Cerrada", category="Actas", service_id="acta",
                     service_name="Acta de nacimiento", price_info="$150",
                     status=TicketStatus.CERRADO, assigned_to="jefa1", office_id=1))
        s.commit()
    telefonos = _telefonos(_tablero("jefa1"))
    assert telefonos and zoe not in telefonos
    assert _telefonos(_tablero("jefa1", cerradas=1)) == [zoe]


# ---------------------------------------------------------------------------
# Mis respuestas: el diálogo que sustituye a la vista /replies
# ---------------------------------------------------------------------------

def _guardar(quien: str, titulo: str = "Saludo", texto: str = "Hola, ¿en qué te ayudo?") -> dict:
    r = _sesion(quien).post("/crm/api/respuestas", json={"title": titulo, "text": texto})
    assert r.status_code == 201, r.text
    return r.json()


def _guardadas(username: str) -> list[SavedReply]:
    """Todas las filas de esa persona, también las dadas de baja."""
    with Session(db.engine) as s:
        return s.exec(select(SavedReply).where(SavedReply.username == username)).all()


def _datos_de(html: str) -> dict:
    import json
    import re

    return json.loads(re.search(r'id="crm-datos">(.*?)</script>', html, re.S).group(1))


def test_guardar_una_respuesta_la_pone_en_el_dialogo_y_en_el_compositor():
    """El JS repinta la lista del diálogo Y la fila de respuestas rápidas con esta sola
    respuesta, sin recargar; y el chat, que se sondea cada 8 s, ya la trae igual."""
    d = _guardar("colab1", "Pedir CURP", "Para seguir necesito tu CURP.")
    assert [(r["title"], r["text"]) for r in d["mias"]] == [("Pedir CURP", "Para seguir necesito tu CURP.")]
    assert d["creada"] == d["mias"][0]["id"] and d["max"] == MAX_REPLIES
    assert len(d["respuestas_rapidas"]) == len(QUICK_REPLIES) + 1, "las del negocio van completas"
    assert d["respuestas_rapidas"][-1] == {"title": "★ Pedir CURP", "text": "Para seguir necesito tu CURP."}
    colab = _sesion("colab1")
    assert colab.get(f"/crm/api/chat/{ANA}").json()["respuestas_rapidas"] == d["respuestas_rapidas"]
    lista = colab.get("/crm/api/respuestas").json()
    assert lista == {"mias": d["mias"], "max": MAX_REPLIES, "respuestas_rapidas": d["respuestas_rapidas"]}


def test_mis_respuestas_son_solo_de_quien_las_guarda_aunque_mire_el_admin_global():
    """Ni el admin global las lista ni las borra. Contesta el mismo 404 que a una que no
    existe, para no confirmar que la de otra persona está ahí."""
    rid = _guardar("colab1")["creada"]
    jefa = _sesion("jefa1")
    assert jefa.get("/crm/api/respuestas").json()["mias"] == []
    rapidas = jefa.get(f"/crm/api/chat/{ANA}").json()["respuestas_rapidas"]
    assert not any(q["title"].startswith("★") for q in rapidas), "el chat del admin trae la de colab1"
    r = jefa.delete(f"/crm/api/respuestas/{rid}")
    assert r.status_code == 404 and r.json() == {"error": "Esa respuesta ya no existe"}
    assert _guardadas("colab1")[0].habilitado is True, "el admin borró la respuesta de otra persona"
    # Control positivo: su dueña sí la borra, y la segunda vez ya no existe.
    colab = _sesion("colab1")
    r = colab.delete(f"/crm/api/respuestas/{rid}")
    assert r.status_code == 200 and r.json()["mias"] == []
    assert not any(q["title"].startswith("★") for q in r.json()["respuestas_rapidas"])
    assert _guardadas("colab1")[0].habilitado is False, "la baja es lógica: la fila sigue para el espejo"
    assert colab.delete(f"/crm/api/respuestas/{rid}").status_code == 404
    assert colab.delete("/crm/api/respuestas/999999").status_code == 404


@pytest.mark.parametrize("cuerpo", [
    {"title": "", "text": "Hola"},
    {"title": "Saludo", "text": "   "},
    {"title": None, "text": "Hola"},
    {"title": ["Saludo"], "text": "Hola"},
    {},
])
def test_guardar_rechaza_titulo_o_texto_vacios_sin_crear_nada(cuerpo):
    r = _sesion("colab1").post("/crm/api/respuestas", json=cuerpo)
    assert r.status_code == 400 and r.json() == {"error": "Título y texto son obligatorios."}
    assert _guardadas("colab1") == []


def test_guardar_recorta_los_largos_como_lo_hacia_el_formulario_viejo():
    d = _guardar("colab1", "  " + "t" * (MAX_TITULO + 50) + "  ", "x" * (MAX_TEXTO + 500))
    fila = _guardadas("colab1")[0]
    assert (len(fila.title), len(fila.body)) == (MAX_TITULO, MAX_TEXTO)
    assert d["mias"][0]["title"] == "t" * MAX_TITULO


def test_el_tope_cuenta_solo_las_vigentes_y_contesta_409_sin_guardar_otra():
    with Session(db.engine) as s:
        for i in range(MAX_REPLIES - 1):
            s.add(SavedReply(username="colab1", title=f"r{i:02d}", body="hola", office_id=1))
        s.add(SavedReply(username="colab1", title="vieja", body="hola", office_id=1, habilitado=False))
        s.commit()
    _guardar("colab1", "la que cabe")  # la dada de baja no ocupa lugar
    r = _sesion("colab1").post("/crm/api/respuestas", json={"title": "una más", "text": "hola"})
    assert r.status_code == 409
    assert r.json() == {"error": f"Máximo {MAX_REPLIES} respuestas guardadas — elimina alguna."}
    assert len(_guardadas("colab1")) == MAX_REPLIES + 1
    _guardar("jefa1")  # el tope es por persona


def test_la_ruta_vieja_de_respuestas_reenvia_al_dialogo_del_crm():
    """/replies ya no pinta nada: reenvía a /crm?respuestas=1, que abre «Mis respuestas» al
    cargar. Su formulario se retiró: nadie guarda respuestas por otro camino."""
    colab = _sesion("colab1")
    r = colab.get("/replies", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/crm?respuestas=1"
    anonimo = TestClient(app, base_url="https://testserver")
    assert anonimo.get("/replies", follow_redirects=False).headers["location"] == "/login"
    assert colab.post("/replies", data={"title": "x", "body": "y"}).status_code == 405
    assert _guardadas("colab1") == []


def test_la_pagina_trae_mis_respuestas_y_las_abre_con_el_parametro():
    colab = _sesion("colab1")
    html = colab.get("/crm").text
    d = _datos_de(html)
    assert d["abrir_respuestas"] is False
    assert d["respuestas_limites"] == {"max": MAX_REPLIES, "titulo": MAX_TITULO, "texto": MAX_TEXTO}
    # Los dos accesos, el diálogo y su plantilla; los largos son los de app/replies.py.
    for marca in (
        'id="crm-btn-respuestas"', 'id="crm-btn-respuestas-chat"',
        'id="crm-dlg-respuestas"', 'id="crm-tpl-respuesta"',
        f'id="crm-resp-titulo" name="title" type="text" maxlength="{MAX_TITULO}"',
        f'id="crm-resp-texto" name="text" maxlength="{MAX_TEXTO}"',
    ):
        assert marca in html, marca
    assert 'href="/replies"' not in html, "el menú lateral sigue llevando a la vista retirada"
    assert _datos_de(colab.get("/crm?respuestas=1").text)["abrir_respuestas"] is True
    assert _datos_de(colab.get("/crm?respuestas=<script>").text)["abrir_respuestas"] is False


# ---------------------------------------------------------------------------
# Avisos en vivo (SSE)
# ---------------------------------------------------------------------------

def _stream_de_avisos(cliente: TestClient, disparar, segundos: float = 5.0,
                      esperar_cierre: bool = False) -> list[str]:
    """Consume /crm/api/eventos por ASGI y devuelve los eventos que llegan tras `disparar()`.

    Sin TestClient a propósito: el suyo espera a que la respuesta TERMINE antes de entregar
    nada, y este stream no termina nunca (colgaba la suite entera). Llamar a la app por ASGI
    entrega los trozos conforme salen y, sobre todo, los hace pasar por los cuatro middlewares
    reales — que es justo lo que hay que comprobar: si alguno bufferea, el aviso no sale jamás
    y el stream queda de adorno mientras el panel sigue sondeando.
    """
    cookie = "; ".join(f"{k}={v}" for k, v in cliente.cookies.items())

    async def principal():
        eventos.capturar_loop()  # lo hace el lifespan; aquí la app se invoca sin él
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": "GET", "scheme": "https",
            "path": "/crm/api/eventos", "raw_path": b"/crm/api/eventos", "query_string": b"",
            "root_path": "", "headers": [(b"host", b"testserver"), (b"cookie", cookie.encode())],
            "client": ("127.0.0.1", 50000), "server": ("testserver", 443),
        }
        trozos: list[bytes] = []
        cabecera: dict = {}
        hay_cabecera = asyncio.Event()
        hay_trozo = asyncio.Event()

        async def receive():
            await asyncio.Event().wait()  # el cliente no manda nada ni se va

        async def send(mensaje):
            if mensaje["type"] == "http.response.start":
                cabecera.update(mensaje)
                hay_cabecera.set()
            elif mensaje["type"] == "http.response.body":
                trozos.append(mensaje.get("body", b""))
                hay_trozo.set()

        tarea = asyncio.ensure_future(app(scope, receive, send))
        try:
            # A las cabeceras y no al primer trozo: el stream no dice nada hasta que hay algo
            # que contar (el latido lo manda EventSourceResponse cada LATIDO_SEGUNDOS).
            await asyncio.wait_for(hay_cabecera.wait(), segundos)
            assert cabecera["status"] == 200, cabecera
            cabeceras = {k.decode(): v.decode() for k, v in cabecera["headers"]}
            assert cabeceras["content-type"].startswith("text/event-stream")
            assert cabeceras["cache-control"] == "no-store"
            assert cabeceras["x-accel-buffering"] == "no"
            trozos.clear()
            hay_trozo.clear()
            disparar()
            if esperar_cierre:
                await asyncio.wait_for(tarea, segundos)  # la respuesta termina por sí sola
            else:
                await asyncio.wait_for(hay_trozo.wait(), segundos)
            crudo = b"".join(trozos).decode()
        finally:
            tarea.cancel()
            await asyncio.sleep(0)  # deja correr el `finally` del generador
        return [linea.removeprefix("event: ") for linea in crudo.splitlines() if linea.startswith("event: ")]

    return asyncio.run(principal())


def test_el_stream_de_avisos_exige_sesion_como_el_resto_de_la_api():
    r = TestClient(app, base_url="https://testserver").get("/crm/api/eventos")
    assert r.status_code == 403 and r.json() == {"error": "Sesi\u00f3n requerida"}


def test_un_mensaje_nuevo_llega_al_stream_y_al_cerrarse_deja_de_haber_suscriptores():
    def entra_un_mensaje():
        with Session(db.engine) as s:
            s.add(Message(phone=ANA, direction=Direction.IN, body="\u00bfHay alguien?"))
            s.commit()

    assert _stream_de_avisos(_sesion("jefe1"), entra_un_mensaje) == ["mensajes"]
    assert eventos.conectados() == 0, "el generador no se dio de baja al cerrarse"


def test_un_commit_que_no_toca_mensajes_no_despierta_al_panel():
    """El aviso es mudo, pero no indiscriminado: guardar una etiqueta no cuesta un refetch."""

    def nada_de_mensajes():
        with Session(db.engine) as s:
            s.add(Label(nombre="urgente", color="#F4511E", office_id=1))
            s.commit()

    with pytest.raises(TimeoutError):
        _stream_de_avisos(_sesion("jefe1"), nada_de_mensajes, segundos=0.6)


# ---------------------------------------------------------------------------
# Cabeceras: caché y el 303 que el fetch no necesita
# ---------------------------------------------------------------------------

def test_la_api_del_crm_no_se_guarda_en_ninguna_cache():
    """Hilos de clientes: sin directiva, la frescura la decide el proxy que haya en medio."""
    cliente = _sesion("jefe1")
    for ruta in (f"/crm/api/chat/{ANA}", "/crm/api/tablero", "/crm/api/respuestas"):
        assert cliente.get(ruta).headers["cache-control"] == "no-store", ruta


def test_un_post_por_fetch_recibe_204_con_el_destino_y_no_la_pagina_entera():
    """El 303 se queda intacto para el formulario sin JS: eso es lo que lo hace seguro.

    Seguir el redirect le costaba al panel descargar /crm completo —32 KB— por cada acción, solo
    para leer el `?err=` de la URL final. El destino es el mismo por los dos caminos.
    """
    cliente = _sesion("jefe1")
    con_js = cliente.post(f"/inbox/{ANA}/bot-on", headers={"X-Requested-With": "fetch"},
                          follow_redirects=False)
    sin_js = cliente.post(f"/inbox/{ANA}/bot-on", follow_redirects=False)
    assert con_js.status_code == 204 and con_js.content == b""
    assert sin_js.status_code == 303
    assert con_js.headers["x-destino"] == sin_js.headers["location"] == f"/inbox/{ANA}"
    # Y sigue sellado por las cabeceras de seguridad, que envuelven a este middleware.
    assert con_js.headers["x-content-type-options"] == "nosniff"


def test_al_apagarse_el_proceso_el_stream_se_cierra_solo():
    """Lo que uvicorn necesita para poder pararse, y que no da la librería por sí sola.

    uvicorn registra sus manejadores de señal ANTES de importar la app, así que el parche de
    sse-starlette apunta a una referencia que ya nadie usa y su apagado cooperativo no llega a
    correr (medido: SIGTERM con un panel abierto dejaba al contenedor en «Waiting for
    connections to close» hasta el SIGKILL). El cierre viaja por la misma cola que los avisos.
    """
    assert _stream_de_avisos(_sesion("jefe1"), eventos.cerrar_suscriptores,
                             esperar_cierre=True) == []
    assert eventos.conectados() == 0


# ---------------------------------------------------------------------------
# Pendientes: el contador del botón «WhatsApp» en la barra de la extensión (ext-cse)
# ---------------------------------------------------------------------------
# REGLA DE NEGOCIO: el número es lo que el asesor aún no contesta —los entrantes posteriores al último
# saliente— de las conversaciones que ve en su tablero, ni una más ni una menos. Si contara de otra
# oficina, de un folio cerrado o de un chat que ya se contestó, el aviso mandaría a mirar algo que no
# está. Solo lectura, sin caché, y sin sesión no dice nada.

def _pendientes(username: str) -> dict:
    r = _sesion(username).get("/crm/api/pendientes")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store", "un conteo viejo en caché mostraría un aviso falso"
    return r.json()


def test_pendientes_cuenta_los_entrantes_sin_contestar_y_los_chats():
    # Ana: 1 saliente y 2 entrantes después. Beto no ha escrito.
    assert _pendientes("jefe1") == {"mensajes": 2, "chats": 1}
    assert _pendientes("colab1") == {"mensajes": 2, "chats": 1}   # el folio de Ana es suyo


def test_pendientes_respeta_la_oficina_y_el_folio_de_cada_quien():
    assert _pendientes("jefa1") == {"mensajes": 2, "chats": 1}    # admin global ve todo
    assert _pendientes("jefe2") == {"mensajes": 0, "chats": 0}    # Puebla no ve a Ana
    assert _pendientes("colab2") == {"mensajes": 0, "chats": 0}


def test_pendientes_un_colaborador_sin_folio_de_ese_chat_no_lo_cuenta():
    with Session(db.engine) as s:
        folio = s.exec(select(Ticket).where(Ticket.phone == ANA)).one()
        folio.assigned_to = "jefe1"
        s.add(folio)
        s.commit()
    assert _pendientes("colab1") == {"mensajes": 0, "chats": 0}
    assert _pendientes("jefe1") == {"mensajes": 2, "chats": 1}


def test_pendientes_baja_a_cero_cuando_se_contesta():
    with Session(db.engine) as s:
        s.add(Message(phone=ANA, direction=Direction.OUT, body="Tarda 3 días", sent_by="colab1"))
        s.commit()
    assert _pendientes("colab1") == {"mensajes": 0, "chats": 0}


def test_pendientes_sube_cuando_llega_otro_mensaje():
    with Session(db.engine) as s:
        s.add(Message(phone=ANA, direction=Direction.IN, body="¿Hola?"))
        s.commit()
    assert _pendientes("colab1") == {"mensajes": 3, "chats": 1}


def test_pendientes_no_cuenta_una_conversacion_con_todos_sus_folios_cerrados():
    with Session(db.engine) as s:
        folio = s.exec(select(Ticket).where(Ticket.phone == ANA)).one()
        folio.status = TicketStatus.CERRADO
        s.add(folio)
        s.commit()
    assert _pendientes("jefe1") == {"mensajes": 0, "chats": 0}


@pytest.mark.parametrize("usuario", ["jefa1", "jefe1", "jefe2", "colab1", "colab2"])
def test_pendientes_es_la_suma_de_lo_que_dice_su_tablero(usuario):
    t = _tablero(usuario)
    unread = [c["unread"] for c in t["contactos"]]
    assert _pendientes(usuario) == {
        "mensajes": sum(unread), "chats": sum(1 for n in unread if n > 0),
    }
