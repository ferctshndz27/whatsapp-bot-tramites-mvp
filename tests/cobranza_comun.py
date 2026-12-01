"""Lo que comparten las pruebas de cobranza: usuarios, cliente y folio sembrados, el doble de Stripe
y el login por la URL real.

Las fixtures viven aquí y no en test_cobranza_panel.py porque cinco archivos las usan: importarlas de
otro módulo de prueba las registraba dos veces y ruff (F811) no distinguía ese caso de una prueba
tapada por otra del mismo nombre. tests/conftest.py carga este módulo como plugin
(`pytest_plugins`), así que `entorno_cobranza` y `stripe_doble` se piden por nombre, sin importarlas.
Las constantes y `_cliente` sí se importan.
"""

import bcrypt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

import app.cobranza_panel as panel
import app.db as db
import app.stripe_client as stripe_client
from app.config import settings
from app.main import app
from app.models import Client, Direction, Message, Ticket, TicketStatus, User

CLAVE = "contrasena-larga-123"
HASH_CLAVE = bcrypt.hashpw(CLAVE.encode(), bcrypt.gensalt()).decode()
ASESOR = "ana"
OTRO = "beto"
ADMIN = "jefa"
PHONE = "5215511112222"

SESION_STRIPE = {
    "object": "checkout.session", "id": "cs_panel",
    "url": "https://checkout.stripe.com/c/pay/cs_panel",
    "payment_intent": "pi_panel", "livemode": False,
}


def _sesion_ok(objeto: dict) -> stripe_client.RespuestaStripe:
    return stripe_client.RespuestaStripe(ok=True, http_status=200, objeto=objeto)


@pytest.fixture()
def entorno_cobranza(_isolated_db, monkeypatch):
    # StaticPool: TestClient atiende en el hilo del portal de anyio y sin él
    # ese hilo vería una base :memory: distinta y VACÍA.
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    monkeypatch.setattr(db, "engine", engine)
    db.init_db()
    monkeypatch.setattr(settings, "mssql_host", "")  # apaga el espejo
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_panel")
    monkeypatch.setattr(settings, "public_base_url", "https://panel.example")

    with Session(engine) as s:
        s.add(User(username=ASESOR, password_hash=HASH_CLAVE, is_admin=False))
        s.add(User(username=OTRO, password_hash=HASH_CLAVE, is_admin=False))
        s.add(User(username=ADMIN, password_hash=HASH_CLAVE, is_admin=True))
        s.add(Client(phone=PHONE, name="Cliente Prueba"))
        s.add(Ticket(id=1, phone=PHONE, client_name="Cliente Prueba",
                     category="Servicios básicos", service_id="curp",
                     service_name="CURP certificada", price_info="$800",
                     status=TicketStatus.NUEVO, assigned_to=ASESOR))
        # Mensaje IN reciente: abre la ventana de 24 h para que el link salga.
        s.add(Message(phone=PHONE, direction=Direction.IN, body="hola"))
        s.commit()
    yield engine


@pytest.fixture()
def stripe_doble(monkeypatch):
    """Cuenta las llamadas y evita cualquier red.

    Los ids son únicos por llamada, como los de Stripe: reusarlos chocaría
    contra ux_cobro_session y escondería lo que la prueba quiere ver.
    """
    llamadas: dict[str, list] = {"crear": []}

    def _crear(**kw):
        n = len(llamadas["crear"])
        llamadas["crear"].append(kw)
        return _sesion_ok({
            **SESION_STRIPE,
            "id": f"cs_panel_{n}",
            "url": f"{SESION_STRIPE['url']}_{n}",
            "payment_intent": f"pi_panel_{n}",
        })

    enviados = {"n": 0}

    def _wamid(*a, **kw):
        enviados["n"] += 1
        return f"wamid.{enviados['n']}"  # unique: message.wa_message_id es UNIQUE

    monkeypatch.setattr(panel.stripe_client, "crear_checkout_session", _crear)
    monkeypatch.setattr(panel.messaging, "send_text", _wamid)
    return llamadas


def _cliente(username: str) -> TestClient:
    c = TestClient(app, base_url="https://testserver")
    r = c.post("/login", data={"username": username, "password": CLAVE},
               follow_redirects=False)
    assert r.status_code == 303, "el login de la prueba falló"
    return c
