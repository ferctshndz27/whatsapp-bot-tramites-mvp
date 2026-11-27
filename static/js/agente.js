/* Lienzo del Estudio extraído de templates/agente.html (antes en línea; la CSP ya no lo permite). */
"use strict";
// Los datos llegan como JSON inerte desde agente.html (#agente-datos).
const DATOS = JSON.parse(document.getElementById("agente-datos").textContent);
const ESTADO = DATOS.estado;
// Propuestas de sinónimo pendientes: ya las cuenta el middleware del nav para
// cada request (app.main._nav_context) — aquí solo se leen, sin otra consulta.
const PENDIENTES = DATOS.pendientes;
const post = (url, body) => fetch(url, {method:"POST",headers:{"Content-Type":"application/json"},
  body:JSON.stringify(body),credentials:"same-origin"})
  .then(async r => { const d = await r.json(); if (!r.ok) throw new Error(d.error || r.status); return d; });

const { dia, shapes } = joint;
const graph = new dia.Graph({}, { cellNamespace: shapes });
const paper = new dia.Paper({ el: document.getElementById("lienzo"), model: graph,
  width: "100%", height: Math.max(640, Math.round(window.innerHeight * .78)), cellViewNamespace: shapes, background: { color: "transparent" },
  interactive: { linkMove: false } });
const MINI_W = 194, MINI_H = 92;
const mini = new dia.Paper({ el: document.getElementById("minimapa-paper"), model: graph,
  width: MINI_W, height: MINI_H, cellViewNamespace: shapes, interactive: false,
  background: { color: "transparent" } });

const POS_KEY = "agente-pos-v2";
const pos = JSON.parse(localStorage.getItem(POS_KEY) || "{}");
// Sin el nodo Claude: la cascada se recorre y cierra el hueco que dejó.
const BASE = { literal:[70,40], ollama:[70,155], fuzzy:[70,270], rag:[70,385],
  tools:[70,500], escalada:[380,500], corpus:[380,325], reparto:[380,155] };

// Tokens del demo ai-workflow-builder (tema oscuro), convertidos de oklch a
// hex: card / card-foreground / border / muted-foreground. El header del demo
// NO tiene fondo propio — el nodo es UNA sola superficie sobre bg-card; solo
// los nodos de tipo "tool" se tiñen con bg-muted/30 y llevan borde punteado.
const T = { card: "#1e2123", texto: "#f0f2f4", borde: "#2b2e32", tenue: "#b3b8be",
            cardTool: "#202325", bordeTool: "rgba(240,242,244,.45)",
            // Ámbar del ícono warning.svg del demo, con contraste suficiente
            // sobre la superficie oscura de la tarjeta.
            aviso: "#f0b429" };
const ICONO = { literal:"🔤", ollama:"🤖", fuzzy:"≈", rag:"📚", tools:"🔧", escalada:"🙋", reparto:"🎯" };

function nodoRico(n) {
  // Chrome del demo: rounded-lg (--radius .5rem = 8px), borde de 1px,
  // node-elevation por filtro SVG y animate-node-in por CSS.
  const esTool = n.id === "tools";  // el único de tipo herramienta: borde punteado
  const puerto = activo => ({ r: 4.5, fill: activo ? "#2ea043" : "#484f58",
    stroke: T.card, strokeWidth: 1.5, magnet: false });
  const conAviso = (n.avisos || []).length > 0;
  // Un nodo sin coordenada cae en el rincón, pero NO tumba el lienzo: sin este
  // respaldo el TypeError abortaba el script entero —nodos, flechas, panel y
  // los interruptores de las otras capas— y /agente quedaba en blanco.
  const base = BASE[n.id] || [380, 40];
  const el = new shapes.standard.Rectangle({ id: n.id,
    position: pos[n.id] ? pos[n.id] : { x: base[0], y: base[1] },
    size: { width: 256, height: 86 },
    markup: [
      { tagName: "rect", selector: "body" },
      { tagName: "text", selector: "titulo" },
      { tagName: "text", selector: "descripcion" },
      { tagName: "text", selector: "metricas" },
      // Aviso "encendido pero no puede trabajar" (idea del demo ai-agent-builder:
      // WarningEffect marca el nodo sin configurar). QUÉ cuenta como aviso lo
      // decide el servidor (agente_studio._avisos); aquí solo se pinta.
      { tagName: "text", selector: "aviso" },
    ],
    ports: { groups: {
      entrada: { position: "top", attrs: { portBody: puerto(n.activo) },
        markup: [{ tagName: "circle", selector: "portBody" }] },
      salida: { position: "bottom", attrs: { portBody: puerto(n.activo) },
        markup: [{ tagName: "circle", selector: "portBody" }] },
    }, items: [{ group: "entrada" }, { group: "salida" }] },
    attrs: {
      body: { fill: esTool ? T.cardTool : T.card, rx: 8, ry: 8,
        // El aviso engorda y tiñe el borde ADEMÁS del ícono: el color nunca
        // es el único indicador (WCAG 1.4.1) y a 100% de zoom el ícono solo
        // se pierde entre seis nodos.
        strokeWidth: conAviso ? 2 : 1,
        stroke: conAviso ? T.aviso : (esTool ? T.bordeTool : (n.activo ? "#2ea043" : T.borde)),
        strokeDasharray: esTool ? "6,4" : "none",
        filter: "url(#node-elevation)" },
      titulo: { text: `${ICONO[n.id] || "•"} ${n.activo ? "●" : "○"} ${n.nombre}`,
        fill: T.texto, fontSize: 13, fontWeight: 600,
        x: 14, y: 22, textAnchor: "start", textVerticalAnchor: "middle" },
      descripcion: { text: n.detalle || "", fill: T.tenue, fontSize: 11,
        x: 14, y: 44, textAnchor: "start", textVerticalAnchor: "middle",
        textWrap: { width: -28, maxLineCount: 1, ellipsis: "…" } },
      metricas: { text: `${n.mensajes} msgs · 14d${n.descartes ? `  ·  ${n.descartes} descartes` : ""}`,
        fill: T.tenue, fontSize: 10.5,
        x: 14, y: 68, textAnchor: "start", textVerticalAnchor: "middle" },
      aviso: { text: conAviso ? "⚠" : "", fill: T.aviso, fontSize: 15,
        x: 242, y: 22, textAnchor: "end", textVerticalAnchor: "middle" },
    },
  });
  el.prop("datos", n);
  return el;
}

const porId = {};
ESTADO.nodos.forEach(n => { porId[n.id] = nodoRico(n); graph.addCell(porId[n.id]); });

// height: max-content del demo. En SVG el alto es un atributo, no CSS: se mide
// el contenido ya renderizado (bbox local de cada <text>, antes del translate
// del nodo) y se ajusta la caja. Así el nodo crece si mañana el cuerpo lleva
// otra línea, en vez de arrastrar un alto mágico. El ancho sí queda fijo en
// 256 px, igual que en el demo (config.width).
const ALTO_MIN = 64, RELLENO_INFERIOR = 14;

function ajustarAltoAContenido(elementos) {
  elementos.forEach(el => {
    const vista = paper.findViewByModel(el);
    if (!vista) return;
    let fondo = 0;
    vista.el.querySelectorAll("text").forEach(t => {
      const b = t.getBBox();
      if (b.height) fondo = Math.max(fondo, b.y + b.height);
    });
    if (fondo) el.resize(256, Math.max(ALTO_MIN, Math.ceil(fondo + RELLENO_INFERIOR)));
  });
}

// Cada flecha lleva escrita la condición REAL de caída (nodo.entra_si, que
// arma el servidor). Es lo que el demo hace con `to: [{prompt, id}]`: la regla
// de ruteo se lee en la arista. Sin esto el lienzo eran seis cajas en fila y
// para saber por qué se pasa de una a otra había que abrir nlu.py.
ESTADO.nodos.slice(0, -1).forEach((n, i) => {
  const destino = ESTADO.nodos[i + 1];
  graph.addCell(new shapes.standard.Link({
    source: { id: n.id }, target: { id: destino.id },
    connector: { name: "smooth" },
    labels: destino.entra_si ? [{
      attrs: { text: { text: destino.entra_si, fill: T.tenue, fontSize: 9.5 },
               rect: { fill: "#0d1117" } }, position: 0.5 },
    ] : [],
    attrs: { line: { stroke: T.borde, strokeWidth: 1.6,
      targetMarker: { type: "path", d: "M 7 -3.5 0 0 7 3.5 z", fill: T.tenue } } },
  }));
});

const corpus = new shapes.standard.Rectangle({ id: "corpus",
  position: pos["corpus"] || { x: BASE.corpus[0], y: BASE.corpus[1] }, size: { width: 200, height: 58 },
  ports: { groups: { salida: { position: "right", attrs: { portBody: { r: 4.5, fill: "#2ea043", stroke: T.card, strokeWidth: 1.5 } }, markup: [{ tagName: "circle", selector: "portBody" }] } }, items: [{ group: "salida" }] },
  // Recurso adjuntable = mismo lenguaje visual que un nodo "tool" del demo:
  // superficie tenue y borde punteado, no una tarjeta sólida más.
  attrs: { body: { fill: T.cardTool, stroke: T.bordeTool, strokeWidth: 1, rx: 8, ry: 8,
    strokeDasharray: "6,4", filter: "url(#node-elevation)" },
    label: { text: `📄 Corpus informativo\n${ESTADO.parrafos.length} párrafos`, fill: T.tenue, fontSize: 11 } } });
graph.addCell(corpus);
graph.addCell(new shapes.standard.Link({ source: { id: "corpus" }, target: { id: "rag" },
  connector: { name: "smooth" },
  labels: [{ attrs: { text: { text: "contexto", fill: "#7ee787", fontSize: 9.5 },
    rect: { fill: "#0d1117" } }, position: 0.45 }],
  attrs: { line: { stroke: "#2ea043", strokeWidth: 1.4, strokeDasharray: "4,3",
    targetMarker: { type: "path", d: "M 7 -3.5 0 0 7 3.5 z", fill: "#2ea043" } } } }));

// Ya están todos los nodos en el lienzo: se miden juntos (el corpus incluido).
ajustarAltoAContenido([...Object.values(porId), corpus]);
// Las métricas del texto cambian cuando termina de cargar la tipografía: se
// vuelve a medir para que el alto no quede calculado con la fuente de respaldo.
if (document.fonts && document.fonts.ready)
  document.fonts.ready.then(() => ajustarAltoAContenido([...Object.values(porId), corpus]));

paper.on("element:pointerup", v => { pos[v.model.id] = v.model.position();
  localStorage.setItem(POS_KEY, JSON.stringify(pos)); });

// ---- Navegador del lienzo: zoom, arrastre, encuadre y minimapa ------------
//
// Portado del navigator-panel del demo ai-workflow-builder: deslizador de zoom
// con sus topes, botones que se deshabilitan al llegar al límite, ajustar a la
// pantalla y un minimapa que además de MOSTRAR dónde estás deja MOVERTE.
//
// Todo pasa por aplicarVista(): antes cada botón escribía por su cuenta y
// "Ajustar" no actualizaba el contador, así que el siguiente zoom multiplicaba
// una escala vieja y el lienzo pegaba un brinco. La escala vigente se lee del
// paper, que es quien la tiene de verdad; ya no hay copia en una variable.
const ZOOM_MIN = 0.3, ZOOM_MAX = 2, ZOOM_PASO = 0.2, MARGEN_FIT = 60, TICKS = 100;

const limitarZoom = z => Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, z));
const aTick = z => Math.round((z - ZOOM_MIN) / (ZOOM_MAX - ZOOM_MIN) * TICKS);
const aZoom = t => ZOOM_MIN + (t / TICKS) * (ZOOM_MAX - ZOOM_MIN);

const ctlPct = document.getElementById("mz-pct");
const ctlRango = document.getElementById("mz-rango");
const ctlMenos = document.getElementById("mz-menos");
const ctlMas = document.getElementById("mz-mas");
const cajaMini = document.getElementById("minimapa-caja");
const recuadro = document.getElementById("mini-vista");

// Encuadre del minimapa. Antes era una escala fija (0.11): al mover un nodo
// lejos, el dibujo se salía del recuadro y el minimapa dejaba de representar
// el lienzo. Ahora se calcula del contenido real.
let miniEscala = 1, miniTx = 0, miniTy = 0;

function encuadrarMini() {
  const caja = graph.getBBox();
  if (!caja || !caja.width || !caja.height) return;
  const margen = 8;
  miniEscala = Math.min((MINI_W - margen * 2) / caja.width,
                        (MINI_H - margen * 2) / caja.height);
  miniTx = -caja.x * miniEscala + (MINI_W - caja.width * miniEscala) / 2;
  miniTy = -caja.y * miniEscala + (MINI_H - caja.height * miniEscala) / 2;
  mini.scale(miniEscala);
  mini.translate(miniTx, miniTy);
}

// El recuadro = el área visible del lienzo, llevada a píxeles del minimapa.
function pintarRecuadro() {
  if (cajaMini.hidden) return;
  const s = paper.scale().sx, t = paper.translate();
  const area = paper.el.getBoundingClientRect();
  const x = (-t.tx / s) * miniEscala + miniTx;
  const y = (-t.ty / s) * miniEscala + miniTy;
  const w = (area.width / s) * miniEscala;
  const h = (area.height / s) * miniEscala;
  // Se recorta a la caja: con el lienzo muy alejado el recuadro cubriría todo
  // y desbordaría el minimapa.
  const x0 = Math.max(0, x), y0 = Math.max(0, y);
  recuadro.style.left = x0 + "px";
  recuadro.style.top = y0 + "px";
  recuadro.style.width = Math.max(8, Math.min(MINI_W - x0, w + Math.min(0, x))) + "px";
  recuadro.style.height = Math.max(8, Math.min(MINI_H - y0, h + Math.min(0, y))) + "px";
}

function aplicarVista() {
  const z = paper.scale().sx;
  ctlPct.textContent = Math.round(z * 100) + "%";
  ctlRango.value = aTick(z);
  // El deslizador trabaja en "ticks" 0–100; un lector de pantalla debe oír el
  // porcentaje, no el tick.
  ctlRango.setAttribute("aria-valuetext", Math.round(z * 100) + "%");
  ctlMenos.disabled = z <= ZOOM_MIN + 0.001;
  ctlMas.disabled = z >= ZOOM_MAX - 0.001;
  pintarRecuadro();
}

// Zoom alrededor del CENTRO de lo que se está viendo (o de un punto dado):
// escalar desde la esquina, como se hacía antes, empuja el contenido fuera de
// la pantalla en cuanto te acercas un poco.
function zoomA(nivel, centro) {
  const antes = paper.scale().sx, z = limitarZoom(nivel);
  if (Math.abs(z - antes) > 1e-6) {
    const area = paper.el.getBoundingClientRect();
    const cx = centro ? centro.x : area.width / 2;
    const cy = centro ? centro.y : area.height / 2;
    const t = paper.translate();
    const px = (cx - t.tx) / antes, py = (cy - t.ty) / antes;
    paper.scale(z);
    paper.translate(cx - px * z, cy - py * z);
  }
  aplicarVista();
}

function ajustar() {
  paper.transformToFitContent({ padding: MARGEN_FIT, maxScale: 1, minScale: ZOOM_MIN });
  aplicarVista();
}

// ---- Arrastrar el lienzo -------------------------------------------------
// Requisito del minimapa: sin desplazamiento, el recuadro no tendría a dónde
// mover. blank:pointerdown es el evento correcto porque excluye los nodos, que
// siguen arrastrándose por su cuenta.
let panDesde = null;

paper.on("blank:pointerdown", evt => {
  const t = paper.translate();
  panDesde = { x: evt.clientX, y: evt.clientY, tx: t.tx, ty: t.ty };
  paper.el.classList.add("agarrando");
});

document.addEventListener("pointermove", e => {
  if (!panDesde) return;
  paper.translate(panDesde.tx + e.clientX - panDesde.x,
                  panDesde.ty + e.clientY - panDesde.y);
  pintarRecuadro();
});

document.addEventListener("pointerup", () => {
  if (!panDesde) return;
  panDesde = null;
  paper.el.classList.remove("agarrando");
});

// ---- Arrastrar el recuadro del minimapa ----------------------------------
let miniDesde = null;

recuadro.addEventListener("pointerdown", e => {
  e.preventDefault();
  const t = paper.translate();
  miniDesde = { x: e.clientX, y: e.clientY, tx: t.tx, ty: t.ty };
  recuadro.setPointerCapture(e.pointerId);
  recuadro.classList.add("agarrando");
});

recuadro.addEventListener("pointermove", e => {
  if (!miniDesde) return;
  // Un píxel del minimapa son (escalaLienzo / escalaMini) píxeles de lienzo, y
  // el lienzo se mueve al REVÉS que el recuadro.
  const factor = paper.scale().sx / miniEscala;
  paper.translate(miniDesde.tx - (e.clientX - miniDesde.x) * factor,
                  miniDesde.ty - (e.clientY - miniDesde.y) * factor);
  pintarRecuadro();
});

recuadro.addEventListener("pointerup", () => {
  miniDesde = null;
  recuadro.classList.remove("agarrando");
});

// Clic en el minimapa (fuera del recuadro): centra el lienzo ahí.
cajaMini.addEventListener("pointerdown", e => {
  if (e.target === recuadro) return;
  const caja = cajaMini.getBoundingClientRect();
  const px = ((e.clientX - caja.left) - miniTx) / miniEscala;
  const py = ((e.clientY - caja.top) - miniTy) / miniEscala;
  const z = paper.scale().sx, area = paper.el.getBoundingClientRect();
  paper.translate(area.width / 2 - px * z, area.height / 2 - py * z);
  pintarRecuadro();
});

// ---- Plegar el minimapa --------------------------------------------------
const PLEGADO = "minimapa-plegado";
const ctlToggle = document.getElementById("mz-toggle");

function pintarPlegado(plegado) {
  cajaMini.hidden = plegado;
  ctlToggle.setAttribute("aria-expanded", String(!plegado));
  ctlToggle.setAttribute("aria-label", plegado ? "Mostrar minimapa" : "Ocultar minimapa");
  ctlToggle.textContent = plegado ? "🗺" : "▾";
  if (!plegado) { encuadrarMini(); pintarRecuadro(); }
}

ctlToggle.onclick = () => {
  const plegado = ctlToggle.getAttribute("aria-expanded") === "true";
  pintarPlegado(plegado);
  // Por el mismo camino que el resto del panel: si lo pliegas, sigue plegado
  // después de guardar un párrafo o de cualquier recarga.
  if (window.EstadoVista) EstadoVista.guardar(PLEGADO, plegado);
};

// ---- Controles -----------------------------------------------------------
ctlMenos.onclick = () => zoomA(paper.scale().sx - ZOOM_PASO);
ctlMas.onclick = () => zoomA(paper.scale().sx + ZOOM_PASO);
ctlRango.oninput = () => zoomA(aZoom(Number(ctlRango.value)));
document.getElementById("mz-fit").onclick = ajustar;
// La barra de arriba y el minimapa mandan al MISMO sitio: dos controles que
// hacen lo mismo no pueden acabar contando escalas distintas.
document.getElementById("zoom-ajustar").onclick = ajustar;
document.getElementById("zoom-mas").onclick = () => zoomA(paper.scale().sx + ZOOM_PASO);
document.getElementById("zoom-menos").onclick = () => zoomA(paper.scale().sx - ZOOM_PASO);

document.getElementById("reacomodar").onclick = () => {
  localStorage.removeItem(POS_KEY);
  Object.entries(BASE).forEach(([id, [x, y]]) => graph.getCell(id)?.position(x, y));
  encuadrarMini();
  aplicarVista();
};

// Mover un nodo cambia el contenido: el minimapa se reencuadra para seguir
// representando el lienzo completo.
paper.on("element:pointerup", () => { encuadrarMini(); pintarRecuadro(); });
window.addEventListener("resize", () => { encuadrarMini(); pintarRecuadro(); });

encuadrarMini();
aplicarVista();
// EstadoVista lo publica static/js/estado-vista.js, que todavía no ha corrido
// mientras se parsea este script: la preferencia se recupera después.
document.addEventListener("DOMContentLoaded", () => {
  if (window.EstadoVista && EstadoVista.leer(PLEGADO) === true) pintarPlegado(true);
});

// ---- Panel de propiedades ----
const titulo = document.getElementById("panel-titulo");
const cuerpo = document.getElementById("panel-cuerpo");
const err = msg => { const e = document.getElementById("err"); if (e) e.textContent = msg; };
// Varias perillas en UNA acción: se mandan en orden y la vista se recarga al
// final. Antes cada guardado recargaba por su cuenta, así que un "Guardar" que
// tocaba dos claves perdía la segunda: la página se iba antes de mandarla.
function guardarVarios(pares) {
  return pares
    .reduce((cadena, [key, value]) =>
      cadena.then(() => post("/agente/config", { key, value: String(value) })),
      Promise.resolve())
    .then(() => location.reload())
    .catch(e => err(e.message));
}

const guardar = (key, value) => guardarVarios([[key, value]]);

// El marcado del panel y del probador vive en los <template> de agente.html:
// aquí se clonan y sus [data-campo] se llenan con textContent. Ningún dato
// entra como HTML, así que no hace falta escapar nada a mano.
const clonar = id => document.getElementById(id).content.cloneNode(true);
const campoDe = (raiz, nombre) => raiz.querySelector(`[data-campo="${nombre}"]`);
function llenar(raiz, valores = {}) {
  for (const [nombre, valor] of Object.entries(valores)) campoDe(raiz, nombre).textContent = valor;
  return raiz;
}

function ocultarCorpus() {
  document.getElementById("bloque-corpus").hidden = true;
  document.getElementById("corpus-hr").hidden = true;
}

function mostrarCorpus() {
  titulo.textContent = "Corpus informativo";
  cuerpo.replaceChildren();
  document.getElementById("bloque-corpus").hidden = false;
  document.getElementById("corpus-hr").hidden = false;
}

// ---- Match literal: sinónimos del catálogo (se piden al clic, no en cada carga) ----
let CATALOGO = null;

function errPanel(msg) {
  const e = document.getElementById("err"); if (e) e.textContent = msg;
}

function pintarSinonimos(servicio) {
  const cont = document.getElementById("lista-sinonimos");
  if (!cont) return;
  cont.replaceChildren();
  if (!servicio.sinonimos.length) {
    const p = document.createElement("p"); p.className = "muted mini";
    p.textContent = "Sin sinónimos: este servicio solo empata por su nombre oficial.";
    cont.append(p); return;
  }
  servicio.sinonimos.forEach(s => {
    const chip = document.createElement("span"); chip.className = "sinonimo-chip";
    chip.textContent = s;
    const q = document.createElement("button"); q.className = "btn-mini";
    q.textContent = "×"; q.setAttribute("aria-label", `Quitar el sinónimo ${s}`);
    q.onclick = () => { if (confirm(`¿Quitar «${s}» de ${servicio.nombre}?`))
      post("/agente/sinonimos", { service_id: servicio.id, texto: s, quitar: true })
        .then(() => { servicio.sinonimos = servicio.sinonimos.filter(x => x !== s);
                      pintarSinonimos(servicio); })
        .catch(e => errPanel(e.message)); };
    chip.append(q); cont.append(chip);
  });
}

function montarEditorSinonimos() {
  const sel = document.getElementById("f-servicio");
  if (!sel || !CATALOGO) return;
  sel.replaceChildren();
  CATALOGO.servicios.forEach((s, i) => {
    const o = document.createElement("option"); o.value = String(i);
    o.textContent = `${s.nombre} · ${s.categoria}`; sel.append(o);
  });
  const actual = () => CATALOGO.servicios[Number(sel.value) || 0];
  sel.onchange = () => pintarSinonimos(actual());
  document.getElementById("btn-sinonimo").onclick = () => {
    const input = document.getElementById("f-sinonimo");
    const texto = input.value.trim(); if (!texto) return;
    const s = actual();
    post("/agente/sinonimos", { service_id: s.id, texto })
      .then(() => { s.sinonimos = s.sinonimos.concat(texto); input.value = "";
                    errPanel(""); pintarSinonimos(s); })
      .catch(e => errPanel(e.message));
  };
  pintarSinonimos(actual());
}

function cargarSinonimos() {
  if (CATALOGO) return montarEditorSinonimos();
  fetch("/agente/sinonimos", { credentials: "same-origin" })
    .then(r => r.json())
    .then(d => { CATALOGO = d; montarEditorSinonimos(); })
    .catch(() => { const s = document.getElementById("f-servicio");
                   if (s) s.replaceChildren(new Option("error al cargar")); });
}

// ---- Controles armados desde el descriptor del servidor -------------------
// El tipo, las cotas, el paso y la ayuda de cada perilla los publica
// agent_settings.CONFIG_EDITABLE. Antes estaban escritos aquí a mano (min="1"
// max="5"…) y podían quedar por debajo o por encima de lo que el servidor
// acepta; ahora agregar una perilla no toca este archivo.

function ayudaDe(p) {
  return p.ayuda ? llenar(clonar("tpl-ayuda"), { ayuda: p.ayuda }) : document.createDocumentFragment();
}

function campo(clave) {
  const p = ESTADO.config[clave], id = "f-" + clave;
  const tipo = p.tipo === "texto" || p.tipo === "entero" ? p.tipo : "numero";
  const frag = clonar("tpl-campo-" + tipo);
  const etiqueta = campoDe(frag, "etiqueta"), control = campoDe(frag, "control");
  etiqueta.htmlFor = id;
  control.id = id;
  control.dataset.clave = clave;
  if (tipo === "texto") {
    etiqueta.textContent = p.etiqueta;
    control.setAttribute("maxlength", p.maximo);
  } else {
    control.setAttribute("min", p.minimo);
    control.setAttribute("max", p.maximo);
    control.setAttribute("step", p.paso);
    if (tipo === "entero") {
      const salida = campoDe(frag, "salida");
      salida.id = id + "-out";
      salida.textContent = p.valor;
      etiqueta.prepend(`${p.etiqueta} (${p.minimo}–${p.maximo}): `);
    } else {
      etiqueta.textContent = p.unidad ? `${p.etiqueta} (${p.unidad.trim()})` : p.etiqueta;
    }
  }
  // El valor va después de las cotas: un rango lo sanea contra el min/max que
  // tenga en ese momento, y con los de fábrica (0–100) recortaría un 300.
  control.setAttribute("value", p.valor);
  frag.append(ayudaDe(p));
  return frag;
}

function grupoCampos(claves, etiquetaBoton) {
  const frag = clonar("tpl-grupo");
  const grupo = frag.firstElementChild, pie = grupo.lastElementChild;
  claves.forEach(clave => grupo.insertBefore(campo(clave), pie));
  if (etiquetaBoton) campoDe(grupo, "boton").textContent = etiquetaBoton;
  return frag;
}

window.guardarGrupo = function (boton) {
  const campos = Array.from(
    boton.closest(".panel-grupo").querySelectorAll("[data-clave]"));
  return guardarVarios(campos.map(el => [el.dataset.clave, el.value]));
};

function filaTool(t, c) {
  const frag = llenar(clonar("tpl-tool"), { nombre: t.nombre, usos: t.usos, errores: t.errores });
  const boton = campoDe(frag, "boton");
  if (t.bloqueada) {
    frag.firstElementChild.classList.add("bloqueada");
    boton.remove();
    return frag;
  }
  campoDe(frag, "candado").remove();
  boton.dataset.tool = t.nombre;
  boton.textContent = t.activa ? "Apagar" : "Encender";
  const clave = t.nombre === "cotizar_servicio" ? "tool_cotizar_enabled" : "tool_folios_enabled";
  boton.addEventListener("click", () => guardar(clave, c[clave].valor ? 0 : 1));
  return frag;
}

function filaPerilla(clave, p) {
  const frag = llenar(clonar("tpl-perilla"),
    { etiqueta: p.etiqueta, estado: p.valor ? "encendida" : "apagada" });
  campoDe(frag, "estado").after(ayudaDe(p));
  const boton = campoDe(frag, "boton");
  boton.dataset.perilla = clave;
  boton.textContent = p.valor ? "Apagar" : "Encender";
  boton.addEventListener("click", () => guardar(clave, p.valor ? 0 : 1));
  return frag;
}

function panelNodo(n) {
  ocultarCorpus();
  titulo.textContent = n.nombre;
  const c = ESTADO.config;
  const panel = llenar(clonar("tpl-nodo-resumen"), { detalle: n.detalle, mensajes: n.mensajes });
  if (n.descartes)
    campoDe(panel, "uso").append(llenar(clonar("tpl-nodo-descartes"), { descartes: n.descartes }));
  // Los avisos van ARRIBA de todo: si el nodo no puede trabajar, eso es lo
  // primero que hay que leer, no la configuración.
  if ((n.avisos || []).length) {
    const avisos = clonar("tpl-nodo-avisos");
    n.avisos.forEach(a => campoDe(avisos, "lista").append(llenar(clonar("tpl-nodo-aviso"), { texto: a })));
    panel.append(avisos);
  }
  if (n.flag) {
    // La clave de configuración la manda el servidor junto con el nodo
    // (`flag`): tenerla también aquí era un segundo catálogo que se
    // desincroniza el día que se agrega un nodo con interruptor.
    const key = n.flag, que = n.id === "reparto" ? "reparto" : "capa";
    const interruptor = clonar("tpl-nodo-interruptor");
    const boton = campoDe(interruptor, "boton");
    boton.textContent = `${n.activo ? "Apagar" : "Encender"} ${que}`;
    boton.addEventListener("click", () => guardar(key, n.activo ? 0 : 1));
    panel.append(interruptor);
  }
  if (n.id === "tools") {
    // Herramientas: uso real (14 d) + apagador por herramienta. Las de permiso
    // "deny" se muestran BLOQUEADAS y sin control: que se vea el candado.
    const tools = clonar("tpl-nodo-tools");
    (ESTADO.herramientas || []).forEach(t => campoDe(tools, "lista").append(filaTool(t, c)));
    panel.append(tools, grupoCampos(["agent_max_turnos", "agent_max_words"], "Guardar topes"));
  }
  if (n.id === "ollama" && !n.fijo)
    panel.append(grupoCampos(["ollama_model", "ollama_timeout"]));
  if (n.id === "fuzzy") panel.append(grupoCampos(["fuzzy_threshold"]));
  if (n.perillas) {
    // Perillas de casos-analisis (regla del folio y de la revisión): las claves y la matriz de
    // conducta las publica el servidor (agent_settings.MATRIZ_CASOS); aquí solo se pintan.
    const bools = n.perillas.filter(k => c[k] && c[k].tipo === "bool");
    const numeros = n.perillas.filter(k => c[k] && c[k].tipo !== "bool");
    panel.append(clonar("tpl-nodo-perillas"), ...bools.map(k => filaPerilla(k, c[k])));
    if (numeros.length) panel.append(grupoCampos(numeros));
    const matriz = clonar("tpl-nodo-matriz");
    (ESTADO.matriz_casos || []).forEach(f => {
      const tr = document.createElement("tr");
      f.forEach(x => { const td = document.createElement("td"); td.textContent = x; tr.append(td); });
      campoDe(matriz, "filas").append(tr);
    });
    panel.append(matriz);
  }
  // Esta capa no tiene flags: la alimentan los DATOS del catálogo.
  if (n.id === "literal") panel.append(llenar(clonar("tpl-nodo-literal"), { pendientes: PENDIENTES }));
  if (n.id === "ollama" && n.fijo) panel.append(clonar("tpl-nodo-ollama-fijo"));
  if (n.id === "escalada") panel.append(clonar("tpl-nodo-escalada"));
  panel.append(clonar("tpl-panel-error"));
  cuerpo.replaceChildren(panel);
  // Ya en el documento: el editor de sinónimos busca sus controles por id.
  if (n.id === "literal") cargarSinonimos();
}
window.guardar = guardar;



// Selección del lienzo: qué nodo está abierto NO vive en el DOM, así que se
// preserva por el gancho compartido (static/js/estado-vista.js). Sin esto,
// cualquier botón que recargue —guardar un párrafo, quitar un sinónimo— te
// devolvía al panel genérico y había que volver a buscar el nodo.
const SELECCION = "nodo-abierto";

function grupoDe(id) {
  const vista = paper.findViewByModel(id === "corpus" ? corpus : porId[id]);
  return vista && vista.el;
}

function abrirNodo(id, opciones) {
  if (window.EstadoVista) EstadoVista.guardar(SELECCION, id);
  // Un solo nodo seleccionado a la vez, y el estado se refleja también en
  // aria-current: un lector de pantalla anuncia cuál está abierto.
  document.querySelectorAll("#lienzo .joint-cell.est-sel").forEach(g => {
    g.classList.remove("est-sel");
    g.removeAttribute("aria-current");
  });
  const g = grupoDe(id);
  if (g) {
    g.classList.add("est-sel");
    g.setAttribute("aria-current", "true");
    // El foco sigue a la selección, como en el demo: quien navega con teclado
    // continúa desde el nodo que acaba de abrir.
    if (opciones && opciones.enfocar) g.focus();
  }
  if (id === "corpus") { mostrarCorpus(); return; }
  const d = porId[id] && porId[id].prop("datos");
  if (d) panelNodo(d);
}

paper.on("element:pointerclick", v => abrirNodo(v.model.id));

// ---- Teclado: el lienzo deja de ser solo para ratón --------------------
// Cada nodo entra en el orden de tabulación con su rol y su nombre, y se
// abre con Enter o Espacio. Sin esto, toda la configuración del agente era
// inalcanzable sin ratón.
[...ESTADO.nodos.map(n => n.id), "corpus"].forEach(id => {
  const g = grupoDe(id);
  if (!g) return;
  const datos = porId[id] && porId[id].prop("datos");
  g.setAttribute("tabindex", "0");
  g.setAttribute("role", "button");
  // Sin prefijo cuando el nombre ya empieza por "Capa" ("Capa Capa informativa").
  const nombre = id === "corpus" ? "Corpus informativo" : (datos ? datos.nombre : id);
  const base = /^capa/i.test(nombre) ? nombre : `Capa ${nombre}`;
  // El ⚠ del lienzo es puramente visual: sin esto, un lector de pantalla
  // recorre los nodos sin enterarse de cuál está roto.
  const cuantos = (datos && datos.avisos || []).length;
  g.setAttribute("aria-label", cuantos
    ? `${base} — ${cuantos} aviso${cuantos > 1 ? "s" : ""} de configuración`
    : base);
  g.addEventListener("keydown", e => {
    if (e.key !== "Enter" && e.key !== " " && e.key !== "Spacebar") return;
    e.preventDefault();  // Espacio no debe desplazar la página
    abrirNodo(id);
  });
  // Llegar por teclado (Tab) también selecciona, como el onFocus del demo.
  g.addEventListener("focus", () => { if (!g.classList.contains("est-sel")) abrirNodo(id); });
});

// Al cargar, se reabre el último nodo que el usuario tenía abierto. Va en
// DOMContentLoaded porque estado-vista.js se carga con defer: cuando este
// script corre (durante el parseo) window.EstadoVista todavía no existe.
document.addEventListener("DOMContentLoaded", () => {
  if (!window.EstadoVista) return;
  const previo = EstadoVista.leer(SELECCION);
  if (previo && (previo === "corpus" || porId[previo])) abrirNodo(previo);
});

// ---- Corpus: chips con edición inline ----
const lista = document.getElementById("lista-parrafos");

function chipLectura(div, pf) {
  div.replaceChildren();
  const t = document.createElement("p"); t.textContent = pf.texto;   // sin inyección
  const b = document.createElement("button"); b.className = "btn-mini"; b.textContent = "Editar";
  b.onclick = () => chipEdicion(div, pf);
  const q = document.createElement("button"); q.className = "btn-mini"; q.textContent = "🗑";
  q.setAttribute("aria-label", "Quitar párrafo");
  q.onclick = () => { if (confirm("¿Quitar este párrafo del corpus?"))
    post(`/agente/corpus/${pf.id}`, { borrar: true }).then(() => location.reload()); };
  div.append(t, b, q);
}

function chipEdicion(div, pf) {
  div.replaceChildren();
  const ta = document.createElement("textarea"); ta.maxLength = 1200; ta.value = pf ? pf.texto : "";
  const g = document.createElement("button"); g.className = "btn-mini primario"; g.textContent = "Guardar";
  const c = document.createElement("button"); c.className = "btn-mini"; c.textContent = "Cancelar";
  const e = document.createElement("p"); e.className = "agente-error";
  g.onclick = () => (pf ? post(`/agente/corpus/${pf.id}`, { texto: ta.value })
                        : post("/agente/corpus", { texto: ta.value }))
    .then(() => location.reload()).catch(x => e.textContent = x.message);
  c.onclick = () => pf ? chipLectura(div, pf) : div.remove();
  div.append(ta, g, c, e);
  ta.focus();
}

ESTADO.parrafos.forEach(pf => {
  const div = document.createElement("div"); div.className = "parrafo-chip";
  chipLectura(div, pf); lista.append(div);
});
document.getElementById("btn-nuevo-parrafo").onclick = () => {
  const div = document.createElement("div"); div.className = "parrafo-chip";
  chipEdicion(div, null); lista.prepend(div);
};

// ---- Probador (el "Run" del demo, contra la cascada real) ----
const res = document.getElementById("probar-resultado");
document.getElementById("btn-probar").onclick = () => {
  const texto = document.getElementById("probar-texto").value.trim();
  if (!texto) return;
  res.replaceChildren(clonar("tpl-probar-cargando"));
  post("/agente/probar", { texto }).then(r => {
    // Por clase y no por atributo: así el ganador convive con la selección y
    // el foco en una sola cascada, en vez de dos sistemas pisándose el borde.
    document.querySelectorAll("#lienzo .joint-cell.est-ganador")
      .forEach(g => g.classList.remove("est-ganador"));
    // Sin entrada para "llm": esa capa ya no existe en el lienzo, y un evento
    // histórico suyo cae al fallback (escalada) en vez de no resaltar nada.
    const capaNodo = { nombre:"literal", sinonimo:"literal", keyword:"literal", ollama:"ollama",
      fuzzy:"fuzzy", categoria:"literal", multi:"literal", ninguna:"escalada" }[r.capa] || "escalada";
    const gana = r.respuesta_rag ? "rag" : capaNodo;
    grupoDe(gana)?.classList.add("est-ganador");
    res.replaceChildren(resultadoProbador(r));
  }).catch(e => res.replaceChildren(llenar(clonar("tpl-probar-error"), { error: e.message })));
};

// Cada pieza es un <template> en línea de agente.html que se agrega, en este
// orden, al <span class="ok"> del resultado.
function resultadoProbador(r) {
  const frag = llenar(clonar("tpl-probar-ok"), { capa: r.capa, ms: r.ms });
  const caja = frag.firstElementChild;
  const agregar = (id, valores) => caja.append(llenar(clonar(id), valores));
  if (r.servicio) agregar("tpl-probar-servicio", { servicio: r.servicio });
  if (r.categoria) agregar("tpl-probar-categoria", { categoria: r.categoria });
  if (r.es_vago) agregar("tpl-probar-vago");
  if (r.respuesta_rag) agregar("tpl-probar-rag", { respuesta: r.respuesta_rag });
  if (r.rag_descartada) agregar("tpl-probar-descartada", { motivo: r.rag_descartada });
  if (r.rag_sin_respuesta) agregar("tpl-probar-sin-respuesta");
  // Desglose de la recuperación: qué párrafos viajaron y por qué vía
  // (léxico/vectorial + coseno). Sin esto el umbral se calibra a ciegas.
  if (r.retrieval) {
    if (r.retrieval.docs && r.retrieval.docs.length) caja.append(recuperacion(r.retrieval));
    if (r.retrieval.error) agregar("tpl-probar-retrieval-error", { error: r.retrieval.error });
  }
  // El motivo exacto cuando el servidor no contestó: antes un timeout y un
  // "no sé" del modelo se veían idénticos desde aquí.
  if (r.ollama_error) agregar("tpl-probar-ollama", { error: r.ollama_error });
  if (r.sugerencias && r.sugerencias.length && !r.respuesta_rag)
    agregar("tpl-probar-menu", { opciones: r.sugerencias.join(", ") });
  if (r.le_tocaria_tools) agregar("tpl-probar-tools");
  // Lo que verían las reglas del folio y de la revisión (casos-analisis), aunque estén apagadas.
  if (r.caso) caja.append(pintarCaso(r.caso));
  return frag;
}

function recuperacion(rt) {
  const frag = llenar(clonar("tpl-probar-recuperacion"), { retriever: rt.retriever });
  if (rt.umbral !== undefined)
    campoDe(frag, "umbral").append(llenar(clonar("tpl-probar-umbral"), { umbral: rt.umbral }));
  rt.docs.forEach(d => {
    const cos = d.coseno === null ? "" : ` cos ${d.coseno}`;
    campoDe(frag, "docs").append(llenar(clonar("tpl-probar-doc"),
      { texto: d.texto, vias: `[${d.vias.join("+") || "fusión"}${cos}]` }));
  });
  return frag;
}

const VIAS_INFORMATIVO = {
  largo: "por largo",
  revision: "porque pide revisión",
  servicios: "porque nombra 2+ servicios",
};
function pintarCaso(c) {
  const servicios = c.servicios_nombrados.length
    ? c.servicios_nombrados.map(s => s.nombre).join(", ")
    : "ninguno";
  const frag = llenar(clonar("tpl-probar-caso"), {
    palabras: c.palabras,
    cuantos: c.servicios_nombrados.length,
    servicios,
    informativo: c.informativo ? "sí, " + (VIAS_INFORMATIVO[c.informativo_via] || "") : "no",
    revision: c.pide_revision ? "sí" : "no",
  });
  const extra = campoDe(frag, "extra");
  if (c.frases.length) extra.append(llenar(clonar("tpl-probar-frases"), { frases: c.frases.join(", ") }));
  if (c.colisiones.length)
    extra.append(llenar(clonar("tpl-probar-colisiones"), { colisiones: c.colisiones.join(", ") }));
  const apagadas = [];
  if (!c.contexto_folio_enabled) apagadas.push("folio");
  if (!c.revision_enabled) apagadas.push("revisión");
  if (apagadas.length) {
    const s = apagadas.length > 1 ? "s" : "";
    extra.append(llenar(clonar("tpl-probar-apagadas"),
      { apagadas: `Regla${s} apagada${s}: ${apagadas.join(" y ")} (se muestra lo que verían).` }));
  }
  return frag;
}
document.getElementById("probar-texto").addEventListener("keydown",
  e => { if (e.key === "Enter") document.getElementById("btn-probar").click(); });

// Antes eran oninput/onclick dentro del HTML que arman campo() y grupoCampos():
// la CSP ya no ejecuta manejadores en línea, así que se conectan aquí.
document.addEventListener("input", e => {
  const rango = e.target.closest && e.target.closest('input[type="range"][data-clave]');
  const salida = rango && document.getElementById(rango.id + "-out");
  if (salida) salida.value = rango.value;
});
document.addEventListener("click", e => {
  const boton = e.target.closest && e.target.closest('button[data-accion="guardar-grupo"]');
  if (boton) window.guardarGrupo(boton);
});
