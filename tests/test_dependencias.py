"""La imagen se construye desde requirements.txt (Dockerfile:3-4): lo que el venv
local tenga de más no cuenta. `cryptography` ya vivía ahí como huérfana
(Required-by vacío), así que `pytest -q` verde no probaba nada sobre la imagen.
Estas pruebas sí. Estilo tests/test_harness.py: leen archivos del repo como datos."""
import re
from importlib import metadata
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
REQUIREMENTS = RAIZ / "requirements.txt"
REQUIREMENTS_DEV = RAIZ / "requirements-dev.txt"
DOCKERFILE = RAIZ / "Dockerfile"
# docs/SPEC-MULTI-OFICINA.md §3.1 fijó 45.0.7; la auditoría 2026-09 (INFRA-7)
# lo subió a 50.0.0 por siete CVE, tres Altas. Cambiar este pin ES la tarea.
PIN_CRYPTOGRAPHY = "cryptography==50.0.0"
# Solo corren en CI y en la máquina de quien desarrolla: no tienen nada que hacer en la imagen.
SOLO_DESARROLLO = {"pytest", "ruff"}


def _requisitos(archivo: Path) -> list[str]:
    """Las líneas de requisito del archivo, sin comentarios ni espacios."""
    lineas = (linea.split("#", 1)[0].strip() for linea in archivo.read_text(encoding="utf-8").splitlines())
    return [linea for linea in lineas if linea]


def test_cryptography_esta_pineada_en_requirements():
    lineas = [linea.strip() for linea in REQUIREMENTS.read_text(encoding="utf-8").splitlines()]
    assert lineas.count(PIN_CRYPTOGRAPHY) == 1, (
        f"requirements.txt debe traer exactamente una línea {PIN_CRYPTOGRAPHY!r}"
    )


def test_cryptography_del_entorno_coincide_con_el_pin():
    # En CI la versión solo puede venir del pin; en local obliga a que la
    # instalación huérfana sea la misma que llegará a la imagen.
    assert metadata.version("cryptography") == PIN_CRYPTOGRAPHY.split("==")[1]


def test_toda_dependencia_va_fija_con_doble_igual():
    """Con `>=`, dos builds del MISMO commit podían instalar versiones distintas, y rapidfuzz decide
    la capa difusa del NLU. Además deploy/verificar-deploy.sh solo compara contra el pip freeze del
    contenedor las líneas con `==`: lo que flota no lo revisa nadie."""
    sueltas = [
        f"{archivo.name}: {linea}"
        for archivo in (REQUIREMENTS, REQUIREMENTS_DEV)
        for linea in _requisitos(archivo)
        if not re.fullmatch(r"[\w.-]+(\[[\w,.-]+\])?==[\w.+!-]+", linea)
    ]
    assert sueltas == [], f"dependencias sin versión fija (==): {sueltas}"


def test_las_herramientas_de_desarrollo_no_viajan_en_la_imagen():
    """La imagen de producción instala solo requirements.txt (Dockerfile). pytest viajaba en ella
    —y con él PYSEC-2026-1845— sin que nada en producción lo usara."""
    nombres = {re.split(r"[\[=<>~!]", linea, maxsplit=1)[0].lower() for linea in _requisitos(REQUIREMENTS)}
    assert not nombres & SOLO_DESARROLLO, f"requirements.txt trae herramientas de desarrollo: {nombres & SOLO_DESARROLLO}"
    assert "requirements-dev.txt" not in DOCKERFILE.read_text(encoding="utf-8"), (
        "el Dockerfile de producción instala requirements-dev.txt"
    )


def test_ningun_modulo_de_app_importa_cryptography_a_nivel_de_modulo():
    """PR 1: nada cifra todavía. Un import a nivel de módulo en app/ haría que un
    venv sin reinstalar tumbara TODA la suite (conftest importa app.db) y
    escondería el olvido del pin tras un ImportError ajeno. El PR 2 lo relaja a
    import perezoso dentro de _cifrar/_descifrar."""
    patron = re.compile(r"^(?:import|from)\s+cryptography\b", re.M)
    culpables = sorted(
        p.name for p in (RAIZ / "app").glob("*.py")
        if patron.search(p.read_text(encoding="utf-8"))
    )
    assert culpables == [], f"import de cryptography a nivel de módulo en: {culpables}"
