"""Separación de HTML, CSS y JS en el panel y en la extensión.

La regla del operador (skill frontend-senior) convertida en contrato: las
plantillas marcan y le pasan datos al JS; el estilo vive en static/css y el
comportamiento en static/js. No es estética. Con JS en línea la CSP tenía que
permitir 'unsafe-inline', y un confirm('{{ nombre }}') dentro de un onsubmit
dejaba que el nombre que un cliente escribe por WhatsApp se ejecutara en la
sesión del asesor: el navegador decodifica las entidades del atributo ANTES de
compilar el JS, así que el escape de Jinja no protege ahí.

La misma regla cubre el Python de app/ (solo pasa datos a una plantilla) y la
extensión ext-cse/src (marcado en .html o .svg, estilo en .css).
"""

import ast
import os
import pathlib
import re

from fastapi.testclient import TestClient

from app import main, templating

PLANTILLAS = sorted(pathlib.Path("templates").rglob("*.html"))
JS_PROPIO = sorted(pathlib.Path("static/js").glob("*.js"))
PYTHON_APP = sorted(pathlib.Path("app").rglob("*.py"))
EXT_SRC = pathlib.Path("ext-cse/src")
JS_EXTENSION = sorted(EXT_SRC.glob("*.js"))

# Una etiqueta de HTML o SVG dentro de una cadena es marcado. Lista cerrada a propósito: «<CURP>» o
# «<nombre>» en un texto de ayuda no son etiquetas, y no deben poner roja la prueba.
_ETIQUETA = re.compile(
    r"<\s*/?\s*(?:a|article|aside|b|body|br|button|circle|code|details|dialog|div|em|footer|form|g|"
    r"h[1-6]|head|header|hr|html|i|iframe|image|img|input|label|li|line|link|main|meta|nav|ol|option|"
    r"p|path|polyline|pre|rect|script|section|select|small|span|strong|style|summary|svg|symbol|table|"
    r"tbody|td|template|text|textarea|th|thead|tr|ul|use)(?=[\s/>])",
    re.I,
)
# Una regla de CSS: selector, llave y al menos una declaración («aside { position: fixed; …»).
_REGLA_CSS = re.compile(r"[\w\]):*>-]\s*\{\s*[\w-]+\s*:\s*[^{};]+")
# Tras estas palabras una barra abre una expresión regular (`return /x/.test(s)`), no divide.
_PALABRA_ANTES_DE_REGEX = re.compile(r"(?<![\w$])(?:return|typeof|case|do|else|in|of|void|yield|await|delete|new|throw)\s*$")


def _leer(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8")


def _marcado(p: pathlib.Path) -> str:
    """La plantilla sin comentarios {# #}: lo que nunca llega al navegador no cuenta."""
    return re.sub(r"\{#.*?#\}", "", _leer(p), flags=re.S)


def _cadenas_js(fuente: str) -> list[tuple[int, str]]:
    """Las cadenas de un .js con su línea: '…', "…" y los tramos fijos de `…` (sin los ${…}).

    Se salta comentarios y expresiones regulares, que también traen comillas y «<» sin ser
    cadenas. La regla de la barra es la de siempre: tras un operador o un signo de apertura
    empieza una expresión regular; tras un nombre, un número o un cierre es una división.
    """
    cadenas: list[tuple[int, str]] = []
    llaves: list[int] = []  # llaves abiertas dentro de cada ${ … } pendiente
    previo = ""  # último carácter que no es espacio, fuera de cadenas y comentarios
    i, n = 0, len(fuente)
    while i < n:
        c = fuente[i]
        if fuente.startswith("//", i):
            fin = fuente.find("\n", i)
            i = n if fin < 0 else fin
        elif fuente.startswith("/*", i):
            fin = fuente.find("*/", i + 2)
            i = n if fin < 0 else fin + 2
        elif c == "/" and (
            not previo or previo in "(,=:[!&|?{};+-*%<>~^" or _PALABRA_ANTES_DE_REGEX.search(fuente, max(0, i - 12), i)
        ):
            j, en_clase = i + 1, False
            while j < n and fuente[j] != "\n" and (fuente[j] != "/" or en_clase):
                if fuente[j] == "\\":
                    j += 1
                elif fuente[j] in "[]":
                    en_clase = fuente[j] == "["
                j += 1
            i, previo = j + 1, "/"
        elif c in "'\"":
            j = i + 1
            while j < n and fuente[j] not in (c, "\n"):
                j += 2 if fuente[j] == "\\" else 1
            cadenas.append((fuente.count("\n", 0, i) + 1, fuente[i + 1 : j]))
            i, previo = j + 1, "a"
        elif c == "`" or (c == "}" and llaves and llaves[-1] == 0):
            if c == "}":
                llaves.pop()
            j = i + 1
            while j < n and fuente[j] != "`" and not fuente.startswith("${", j):
                j += 2 if fuente[j] == "\\" else 1
            cadenas.append((fuente.count("\n", 0, i) + 1, fuente[i + 1 : j]))
            if fuente.startswith("${", j):
                llaves.append(0)
                i, previo = j + 2, "("
            else:
                i, previo = j + 1, "a"
        else:
            if c == "{" and llaves:
                llaves[-1] += 1
            elif c == "}" and llaves:
                llaves[-1] -= 1
            if not c.isspace():
                previo = c
            i += 1
    return cadenas


def _cadenas_python(p: pathlib.Path) -> list[tuple[int, str]]:
    """Las constantes de texto de un módulo, también los tramos fijos de los f-strings. Los
    docstrings no cuentan: documentan, no se le mandan a nadie."""
    arbol = ast.parse(_leer(p))
    docstrings = {
        id(nodo.body[0].value)
        for nodo in ast.walk(arbol)
        if isinstance(nodo, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and nodo.body
        and isinstance(nodo.body[0], ast.Expr)
        and isinstance(nodo.body[0].value, ast.Constant)
    }
    return [
        (nodo.lineno, nodo.value)
        for nodo in ast.walk(arbol)
        if isinstance(nodo, ast.Constant) and isinstance(nodo.value, str) and id(nodo) not in docstrings
    ]


def test_ninguna_plantilla_trae_manejadores_de_evento_en_linea():
    """Un on*= vuelve a abrir la puerta del XSS por atributo y, con la CSP
    cerrada, además deja el botón muerto sin que nadie lo note."""
    culpables = {str(p): re.findall(r"(?<![\w-])(on[a-z]+)\s*=\s*[\"']", _marcado(p)) for p in PLANTILLAS}
    assert not {k: v for k, v in culpables.items() if v}, culpables


def test_el_js_no_arma_html_con_manejadores_en_linea():
    """agente.js armaba formularios con template strings: un oninput="…" ahí
    dentro tampoco lo ejecuta la CSP, y el deslizador dejaba de mostrar su valor.
    La CSP de la extensión (MV3) tampoco: el botón se ve y no hace nada."""
    assert JS_PROPIO and JS_EXTENSION, "la prueba no encontró el JS: cambió una ruta y pasaría en vacío"
    for p in (*JS_PROPIO, *JS_EXTENSION):
        assert not re.search(r"""\son[a-z]+=["'`]""", _leer(p)), p


def test_el_js_no_trae_marcado_en_cadenas():
    """El marcado vive en las plantillas (un <template> que el JS clona) o en un
    .svg, y el JS lo llena con textContent. Un innerHTML armado con
    `<div>${dato}</div>` depende de que alguien se acuerde de escapar cada dato:
    olvidar uno deja que el nombre que un cliente escribe por WhatsApp se ejecute
    en la sesión del asesor. team.js sí usa innerHTML, pero con fragmentos que
    pinta Jinja (con su autoescape), no con cadenas armadas en el JS."""
    culpables = [
        f"{p}:{linea}: {texto.strip()[:70]!r}"
        for p in (*JS_PROPIO, *JS_EXTENSION)
        for linea, texto in _cadenas_js(_leer(p))
        if _ETIQUETA.search(texto)
    ]
    assert not culpables, culpables


def test_el_js_no_trae_css_en_cadenas():
    """El estilo vive en archivos .css: static/css para el panel; en la extensión,
    los .css de ext-cse/src, que el JS lee como archivo (cargarHoja,
    panel-en-pagina.css). Una regla escondida en una cadena no aparece cuando
    alguien la busca en las hojas, y se queda vieja sin que nadie lo note."""
    culpables = []
    for p in (*JS_PROPIO, *JS_EXTENSION):
        fuente = _leer(p)
        culpables += [
            f"{p}:{linea}: {texto.strip()[:70]!r}" for linea, texto in _cadenas_js(fuente) if _REGLA_CSS.search(texto)
        ]
        culpables += [
            f"{p}: {m.group(0)}"
            for m in re.finditer(r"""\.cssText\s*=\s*([`"'])(?!\1)|setAttribute\(\s*["']style["']""", fuente)
        ]
    assert not culpables, culpables


def test_el_python_de_app_no_arma_html():
    """app/ solo le pasa datos a una plantilla. Un HTMLResponse("<div>…") esconde
    la vista donde nadie la busca y, en cuanto alguien le pega un dato con un
    f-string, ese dato entra sin el autoescape de Jinja: el nombre de un cliente
    se vuelve marcado en el panel. Los docstrings no cuentan."""
    assert PYTHON_APP, "la prueba no encontró app/: cambió la ruta y pasaría en vacío"
    culpables = [
        f"{p}:{linea}: {texto.strip()[:70]!r}"
        for p in PYTHON_APP
        for linea, texto in _cadenas_python(p)
        if _ETIQUETA.search(texto)
    ]
    assert not culpables, culpables


def test_la_extension_no_mezcla_lenguajes_en_su_html():
    """La CSP de una extensión MV3 no ejecuta <script> en línea ni on*=: el botón
    se ve y no hace nada. El estilo va en su .css, igual que en el panel."""
    paginas = sorted(EXT_SRC.glob("*.html"))
    assert paginas, "ext-cse/src se quedó sin páginas: cambió la ruta y la prueba pasaría en vacío"
    for p in paginas:
        s = _leer(p)
        assert "<style" not in s, f"{p}: bloque <style>"
        assert not re.search(r"(?<![\w-])style\s*=", s), f"{p}: style= en línea"
        assert not re.search(r"""(?<![\w-])on[a-z]+\s*=\s*["']""", s), f"{p}: manejador on*= en línea"
        for atributos in re.findall(r"<script\b([^>]*)>", s):
            assert "src=" in atributos, f"{p}: <script> en línea"


def test_cada_icono_que_pide_la_extension_esta_en_el_sprite():
    """icono(id) devuelve un fragmento vacío si iconos.svg no tiene ese símbolo: el
    botón queda en blanco y nadie lo nota hasta abrir la extensión. Un módulo
    nuevo en MODULOS (barra.js) o un ícono nuevo de chispa necesita su <symbol>."""
    sprite = _leer(EXT_SRC / "iconos.svg")
    simbolos = set(re.findall(r'<symbol\s+id="([\w-]+)"', sprite))
    pedidos = set(re.findall(r'\{\s*id:\s*"([\w-]+)"', _leer(EXT_SRC / "barra.js")))
    pedidos |= set(re.findall(r'icono\("([\w-]+)"\)', _leer(EXT_SRC / "whatsapp-chispa.js")))
    assert len(pedidos) > 10, f"la prueba ya no encuentra los íconos que se piden: {pedidos}"
    assert not pedidos - simbolos, f"sin dibujo en iconos.svg: {sorted(pedidos - simbolos)}"


def test_ninguna_plantilla_ejecuta_scripts_en_linea():
    """Los datos para el JS viajan como JSON inerte (type="application/json"),
    que la CSP no tiene que ejecutar."""
    for p in PLANTILLAS:
        for atributos, cuerpo in re.findall(r"<script\b([^>]*)>(.*?)</script>", _marcado(p), re.S):
            assert "src=" in atributos or 'type="application/json"' in atributos, (
                f"{p}: <script> en línea: {cuerpo.strip()[:60]!r}"
            )


def test_ninguna_plantilla_trae_css_en_linea():
    """El estilo vive en static/css. Lo único que se tolera en un style="" es un
    color que llega como dato (--c), cuya regla está en utilidades.css."""
    for p in PLANTILLAS:
        s = _marcado(p)
        assert "<style" not in s, f"{p}: bloque <style>"
        # (?<![\w-]) y no \s: también atrapa {% if x %}style="…"{% endif %}.
        for valor in re.findall(r'(?<![\w-])style\s*=\s*"([^"]*)"', s):
            assert re.fullmatch(r"--[a-z-]+:\s*\{\{[^{}]+\}\}", valor.strip()), f'{p}: style="{valor}"'


def test_la_csp_no_deja_ejecutar_js_en_linea():
    """Si alguien vuelve a poner 'unsafe-inline' para que funcione un script
    rápido, un nombre de cliente malicioso vuelve a poder ejecutarse."""
    csp = main.SECURITY_HEADERS["Content-Security-Policy"]
    script_src = next(d for d in csp.split(";") if d.strip().startswith("script-src"))
    assert "'unsafe-inline'" not in script_src and "'unsafe-eval'" not in script_src

    r = TestClient(main.app, base_url="https://testserver").get("/login")
    assert r.headers["content-security-policy"] == csp


def test_los_estaticos_de_las_plantillas_existen_y_llevan_huella():
    """Sin huella en la URL, tras un deploy el navegador puede usar el JS viejo
    con el HTML nuevo: botones sin listener hasta que alguien limpie la caché."""
    for p in PLANTILLAS:
        s = _marcado(p)
        assert '"/static/' not in s, f"{p}: estático sin huella; usa {{{{ static('…') }}}}"
        for ruta in re.findall(r"static\('([^']+)'\)", s):
            assert (pathlib.Path("static") / ruta).is_file(), f"{p}: static('{ruta}') no existe"


def test_la_huella_cambia_cuando_cambia_el_archivo(tmp_path, monkeypatch):
    monkeypatch.setattr(templating, "STATIC_DIR", tmp_path)
    archivo = tmp_path / "x.js"
    archivo.write_text("uno")
    os.utime(archivo, ns=(1_000_000_000, 1_000_000_000))
    antes = templating.static_url("x.js")

    archivo.write_text("otro contenido")
    os.utime(archivo, ns=(2_000_000_000, 2_000_000_000))
    despues = templating.static_url("x.js")

    assert antes.startswith("/static/x.js?v=") and despues.startswith("/static/x.js?v=")
    assert antes != despues, "la huella no siguió al contenido: el navegador serviría el archivo viejo"
    assert templating.static_url("no-existe.js") == "/static/no-existe.js"


def test_las_acciones_declarativas_tienen_quien_las_atienda():
    """Cada data-* que sustituyó a un on*= necesita su listener; si falta, el
    botón se ve igual y no hace nada (o envía sin pedir confirmación)."""
    acciones = _leer(pathlib.Path("static/js/acciones.js"))
    for gancho in ("form[data-confirm]", "button[data-confirm]", "confirmCampos",
                   "[data-autoenvio]", "[data-copiar]", "tr[data-href]"):
        assert gancho in acciones, gancho
    assert "static('js/acciones.js')" in _leer(pathlib.Path("templates/base.html"))

    usados = set()
    for p in PLANTILLAS:
        usados |= set(re.findall(r"\s(data-confirm|data-autoenvio|data-copiar)\b", _leer(p)))
    assert usados == {"data-confirm", "data-autoenvio", "data-copiar"}, usados


def test_el_confirm_del_cobro_trata_el_nombre_del_cliente_como_dato():
    """El caso que sí era explotable: el nombre del cliente dentro del confirm
    que ve el asesor al generar un cobro."""
    cobro = _leer(pathlib.Path("templates/_cobro.html"))
    assert ('data-confirm="Se va a generar un cobro por {monto} para '
            '{{ ticket.client_name or ticket.phone }}. ¿Confirmas el monto?" '
            'data-confirm-campos="monto"') in cobro
