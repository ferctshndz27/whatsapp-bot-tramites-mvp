// Íconos de la extensión: la barra lateral (barra.js) y chispa en WhatsApp Web (whatsapp-chispa.js). El
// dibujo vive en iconos.svg, un <symbol> por ícono con su origen anotado; aquí solo se lee ese archivo una
// vez y se clona el símbolo pedido en un <svg> nuevo. Es marcado estático de esta misma extensión: nunca
// se arma con datos del CRM ni de WhatsApp. Desde WhatsApp se lee como recurso web accesible (manifiesto).

async function leerSimbolos() {
  try {
    const texto = await (await fetch(chrome.runtime.getURL("iconos.svg"))).text();
    const sprite = new DOMParser().parseFromString(texto, "image/svg+xml");
    return new Map([...sprite.querySelectorAll("symbol[id]")].map((s) => [s.id, s]));
  } catch (error) {
    // Sin íconos los botones siguen sirviendo: llevan su nombre en aria-label y en el rótulo.
    console.error("ext-cse: no se pudieron leer los íconos", error);
    return new Map();
  }
}

const SIMBOLOS = await leerSimbolos();

// Un <svg> nuevo con el dibujo de `id`: un nodo del DOM solo puede estar en un lugar, así que es uno por
// botón. Si el símbolo no existe devuelve un fragmento vacío, que append() ignora.
export function icono(id) {
  const simbolo = SIMBOLOS.get(id);
  if (!simbolo) return document.createDocumentFragment();
  const svg = document.createElementNS(simbolo.namespaceURI, "svg");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  for (const { name, value } of simbolo.attributes) if (name !== "id") svg.setAttribute(name, value);
  for (const hijo of simbolo.childNodes) svg.append(document.importNode(hijo, true));
  return svg;
}
