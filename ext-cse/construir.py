#!/usr/bin/env python3
"""Arma la extensión ext-cse para Chrome y para Firefox: cada una en ext-cse/dist/<navegador>/ y,
junto a esa carpeta, su paquete sin firmar ext-cse/dist/ext-cse-<navegador>-<versión>.zip (E5).

    python3 ext-cse/construir.py --crm https://bot.esaumillan.cloud

Cada manifiesto es manifiesto/comun.json más la capa de su navegador (manifiesto/<navegador>.json)
y un solo host: el del CRM (--crm). Así lo que el navegador le enseña a quien la instala es todo lo
que la extensión puede tocar. Para Chrome genera además regla-marco.json, la regla que deja mostrar
el CRM dentro del panel: quita X-Frame-Options y pone la CSP del bot —leída de app/main.py, no
copiada— sin frame-ancestors; fondo-chrome.js se la devuelve con el id de la extensión al
instalarse, que antes no existe.

El paquete trae exactamente lo de la carpeta, con manifest.json en la raíz, y sale igual byte por
byte cada vez que se arma el mismo código: su SHA-256, que se imprime, dice si lo que alguien
instaló es lo que se revisó. Firmar y publicar quedan fuera (ext-cse/README.md, «Empaquetar»).

Primero arma todo en memoria y solo después escribe: un origen inválido, o una CSP que ya no está
donde se espera, no deja un paquete a medias. Solo usa la biblioteca estándar: la extensión no tiene
dependencias de npm ni empaquetador (web-ext build da el mismo contenido: ext-cse/README.md).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

AQUI = Path(__file__).resolve().parent
MAIN = AQUI.parent / "app" / "main.py"
NAVEGADORES = ("chrome", "firefox")

# Lo que viaja en cada paquete, y nada más (tests/test_ext_cse_manifiesto.py sigue la cadena de
# referencias y falla si algo falta o sobra).
ARCHIVOS = {
    "chrome": ("fondo-chrome.js", "fondo-comun.js", "whatsapp.js", "whatsapp-chispa.js", "whatsapp-agente.js", "agente-cola.js", "relevo-crm.js", "chispa-menu.css", "chispa-panel.css", "chispa-agente.css", "panel-en-pagina.css", "panel.html", "panel.css", "panel.js", "crm.js", "barra.js", "iconos.js", "iconos.svg"),
    "firefox": ("fondo-firefox.js", "panel.html", "panel.css", "panel.js", "crm.js", "barra.js", "iconos.js", "iconos.svg"),
}

# http solo en local, para probar contra un bot en la máquina: en cualquier otro sitio la cookie de
# sesión viajaría en claro.
# El único sitio, además del CRM, donde la extensión pone su barra de botones (por ahora solo Chrome:
# en Firefox la cookie de sesión no viaja en un marco de otro sitio y el login no se conserva).
WHATSAPP = "https://web.whatsapp.com/*"
LOCALES = {"localhost", "127.0.0.1"}


def origen_del_crm(texto: str) -> str:
    """El origen del CRM (esquema, dominio y puerto), sin barra final."""
    partes = urlsplit(texto.strip())
    host = partes.hostname or ""
    if partes.scheme not in ("https", "http") or not re.fullmatch(r"[a-z0-9.-]+", host):
        raise ValueError(f"--crm debe ser una URL como https://bot.ejemplo.com, no {texto!r}")
    if partes.scheme == "http" and host not in LOCALES:
        raise ValueError(f"--crm debe ir por https (http solo en localhost): {texto!r}")
    if partes.username or partes.password or partes.query or partes.fragment or partes.path not in ("", "/"):
        raise ValueError(f"--crm es solo el origen, sin ruta, usuario ni parámetros: {texto!r}")
    puerto = f":{partes.port}" if partes.port else ""
    return f"{partes.scheme}://{host}{puerto}"


def csp_del_servidor(main: Path = MAIN) -> str:
    """La Content-Security-Policy del literal SECURITY_HEADERS de app/main.py, sin importar la app."""
    for nodo in ast.parse(main.read_text(encoding="utf-8")).body:
        if isinstance(nodo, ast.Assign):
            nombres, valor = nodo.targets, nodo.value
        elif isinstance(nodo, ast.AnnAssign) and nodo.value is not None:
            nombres, valor = [nodo.target], nodo.value
        else:
            continue
        if not any(isinstance(n, ast.Name) and n.id == "SECURITY_HEADERS" for n in nombres):
            continue
        try:
            cabeceras = ast.literal_eval(valor)
        except ValueError:
            raise ValueError(f"SECURITY_HEADERS de {main} ya no es un literal: no puedo leer su CSP") from None
        csp = cabeceras.get("Content-Security-Policy")
        if not csp:
            raise ValueError(f"SECURITY_HEADERS de {main} ya no trae Content-Security-Policy")
        return csp
    raise ValueError(f"no encontré SECURITY_HEADERS en {main}: la regla del marco necesita la CSP del bot")


def sin_frame_ancestors(csp: str) -> str:
    directivas = [d.strip() for d in csp.split(";") if d.strip()]
    return "; ".join(d for d in directivas if d.split()[0].lower() != "frame-ancestors")


def regla_marco(origen: str, csp: str) -> dict:
    host = urlsplit(origen).hostname
    return {
        "id": 1,
        "priority": 1,
        "action": {
            "type": "modifyHeaders",
            "responseHeaders": [
                {"header": "x-frame-options", "operation": "remove"},
                {"header": "content-security-policy", "operation": "set", "value": sin_frame_ancestors(csp)},
                # web.whatsapp.com manda COEP: require-corp, y un marco dentro de él solo carga si responde
                # con CORP y declara su propio COEP (sus recursos son del mismo origen: pasan).
                {"header": "cross-origin-resource-policy", "operation": "set", "value": "cross-origin"},
                {"header": "cross-origin-embedder-policy", "operation": "set", "value": "require-corp"},
            ],
        },
        "condition": {
            # El ancla deja fuera subdominios y otros puertos, que requestDomains sí admitiría.
            "urlFilter": f"|{origen}/",
            "requestDomains": [host],
            "resourceTypes": ["sub_frame"],
            # fondo-chrome.js antepone el id de la extensión. El CRM va porque el login redirige
            # dentro del marco y ahí quien inicia la petición es el propio CRM (spike S1).
            "initiatorDomains": [host],
        },
    }


def _json(ruta: Path) -> dict:
    return json.loads(ruta.read_text(encoding="utf-8"))


def patron_del_sitio(navegador: str, origen: str) -> str:
    """El patrón del permiso de sitio. Firefox no admite puertos en los patrones (MDN, «Match
    patterns»): con puerto no coincide con nada y la consulta del panel a /health cae en CORS. Ahí
    va sin puerto, que vale para cualquiera de ese host; el origen exacto viaja en homepage_url."""
    if navegador == "firefox":
        partes = urlsplit(origen)
        return f"{partes.scheme}://{partes.hostname}/*"
    return f"{origen}/*"


def manifiesto(navegador: str, origen: str) -> dict:
    comun = _json(AQUI / "manifiesto" / "comun.json")
    capa = _json(AQUI / "manifiesto" / f"{navegador}.json")
    # Sin fusión profunda: una clave vive en un solo archivo, y el CRM solo lo pone --crm.
    repetidas = sorted(comun.keys() & capa.keys())
    if repetidas:
        raise ValueError(f"manifiesto/{navegador}.json repite claves de comun.json: {repetidas}")
    for clave in ("host_permissions", "homepage_url"):
        if clave in comun or clave in capa:
            raise ValueError(f"{clave} no se escribe a mano: lo pone --crm")
    # homepage_url es el origen exacto del CRM, del que crm.js saca sus direcciones.
    manifiesto = {**comun, **capa, "homepage_url": f"{origen}/", "host_permissions": [patron_del_sitio(navegador, origen), *([WHATSAPP] if navegador == "chrome" else [])]}
    if navegador == "chrome":
        # El relevo del agente: un script del CRM, solo dentro de un marco (relevo-crm.js lo comprueba), que es
        # el único sitio con la cookie de sesión del panel de WhatsApp Web. Lleva el origen del CRM, por eso va aquí.
        manifiesto["content_scripts"] = [
            *manifiesto["content_scripts"],
            {"matches": [patron_del_sitio(navegador, origen)], "js": ["relevo-crm.js"], "all_frames": True, "run_at": "document_idle"},
        ]
    return manifiesto


def paquete(navegador: str, origen: str) -> dict[str, bytes]:
    """Nombre → contenido de cada archivo del paquete de un navegador."""

    def a_json(dato: dict) -> bytes:
        return (json.dumps(dato, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    archivos = {nombre: (AQUI / "src" / nombre).read_bytes() for nombre in ARCHIVOS[navegador]}
    archivos["manifest.json"] = a_json(manifiesto(navegador, origen))
    if navegador == "chrome":
        archivos["regla-marco.json"] = a_json(regla_marco(origen, csp_del_servidor()))
    return archivos


# Fecha de cada entrada del zip: la mínima que admite el formato, la misma siempre. Con la hora real
# cada armado daría otro zip y el SHA-256 ya no diría nada.
FECHA_FIJA = (1980, 1, 1, 0, 0, 0)


def nombre_del_paquete(navegador: str, archivos: dict[str, bytes]) -> str:
    """ext-cse-<navegador>-<versión>.zip, con la versión del manifiesto: dos versiones no se confunden."""
    return f"ext-cse-{navegador}-{json.loads(archivos['manifest.json'])['version']}.zip"


def a_zip(archivos: dict[str, bytes]) -> bytes:
    """El paquete: los archivos en la raíz del zip, que es donde Chrome, Firefox y sus tiendas buscan
    manifest.json. Sin comprimir (pesa unos KB) y con metadatos fijos, para que el mismo código dé el
    mismo zip en cualquier máquina: la compresión depende de la versión de zlib de cada una."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as paquete_zip:
        for nombre in sorted(archivos):
            entrada = zipfile.ZipInfo(nombre, date_time=FECHA_FIJA)
            entrada.create_system = 3  # Unix, lo arme quien lo arme
            entrada.external_attr = 0o100644 << 16  # archivo normal, rw-r--r--
            paquete_zip.writestr(entrada, archivos[nombre])
    return buffer.getvalue()


def _es_borrable(destino: Path) -> bool:
    """Solo se borra una construcción anterior (para que no viaje un archivo viejo) o nada."""
    return not destino.exists() or (destino / "manifest.json").is_file() or not any(destino.iterdir())


def main(argv: list[str] | None = None) -> int:
    lector = argparse.ArgumentParser(description="Arma ext-cse para Chrome y Firefox.")
    lector.add_argument("--crm", required=True, help="origen del CRM, p. ej. https://bot.esaumillan.cloud")
    lector.add_argument("--navegador", choices=(*NAVEGADORES, "ambos"), default="ambos")
    lector.add_argument("--salida", type=Path, default=AQUI / "dist", help="carpeta de salida (def. ext-cse/dist)")
    args = lector.parse_args(argv)
    navegadores = NAVEGADORES if args.navegador == "ambos" else (args.navegador,)
    try:
        origen = origen_del_crm(args.crm)
        paquetes = {n: paquete(n, origen) for n in navegadores}
        zips = {n: (nombre_del_paquete(n, archivos), a_zip(archivos)) for n, archivos in paquetes.items()}
        ajenas = [args.salida / n for n in navegadores if not _es_borrable(args.salida / n)]
        if ajenas:
            raise ValueError(f"no borro {ajenas[0]}: no parece una construcción de ext-cse (no tiene manifest.json)")
    except ValueError as error:
        print(f"construir.py: {error}", file=sys.stderr)
        return 2
    for navegador, archivos in paquetes.items():
        destino = args.salida / navegador
        if destino.exists():
            shutil.rmtree(destino)
        destino.mkdir(parents=True)
        for nombre, contenido in archivos.items():
            (destino / nombre).write_bytes(contenido)
        # El zip de una versión anterior no se queda junto al nuevo: alguien lo instalaría por error.
        for viejo in args.salida.glob(f"ext-cse-{navegador}-*.zip"):
            viejo.unlink()
        nombre_zip, contenido_zip = zips[navegador]
        (args.salida / nombre_zip).write_bytes(contenido_zip)
        print(f"{navegador}: {destino}")
        print(f"{navegador}: {args.salida / nombre_zip} · sha256 {hashlib.sha256(contenido_zip).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
