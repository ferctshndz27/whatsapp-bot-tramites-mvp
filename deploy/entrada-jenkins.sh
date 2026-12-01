#!/bin/bash
# deploy/entrada-jenkins.sh: lo ÚNICO que la llave de Jenkins puede correr en el VPS.
#
# Va como orden forzada en el ~/.ssh/authorized_keys del usuario del deploy, en una sola línea:
#   restrict,command="/bin/bash /opt/whatsapp-bot-tramites/deploy/entrada-jenkins.sh" ssh-ed25519 AAAA… jenkins-tramites
# `restrict` quita pty, reenvíos y agente. `command=` hace que, pida lo que pida el cliente, corra esto,
# y que lo pedido llegue en SSH_ORIGINAL_COMMAND. Se acepta una sola orden:
#   desplegar <sha de 40>     y el sha tiene que ser la punta de production en GitHub
# Con la llave de Jenkins robada solo se puede volver a desplegar lo que GitHub ya promovió. No da shell,
# no despliega un commit viejo (sería un rollback encubierto) ni uno que no pasó por promote. La llave es
# una credencial GLOBAL del Jenkins del equipo: cualquier Jenkinsfile de cualquier job de ese Jenkins
# puede atarla. Por eso el límite vive de este lado.
# Nada se toma del entorno del cliente: la ruta del repo sale de dónde vive este archivo, y el candado y
# las bitácoras de $HOME, que sshd pone desde /etc/passwd.
#
# Pasos: verificar-deploy.sh antes → pull-deploy.sh → verificar-deploy.sh despues <sha>.
# pull-deploy.sh corre con setsid, fuera de la sesión ssh. Si Jenkins aborta el build o la red se cae a
# mitad del --build, el deploy termina igual, con su rollback si hace falta. Sin esto moriría con HEAD
# ya movido y el contenedor a medias, que es justo el estado que rollback() existe para evitar.
#
# Salida: la de verificar-deploy.sh despues (0 = sin ❌), o bien 64 orden no permitida · 65 el sha no es
# la punta de production · 66 «antes» con ❌ (no se tocó nada) · 1 pull-deploy.sh falló (y ya hizo rollback).
#
# Si un commit rompe ESTE archivo, Jenkins ya no puede desplegar el arreglo. Se despliega a mano, en el VPS:
#   flock ~/despliegues/.candado bash /opt/whatsapp-bot-tramites/deploy/pull-deploy.sh
set -euo pipefail

REPO_DIR=$(cd "$(dirname "$0")/.." && pwd)
BRANCH=production
BITACORAS="$HOME/despliegues"
# Un deploy a la vez. Quien despliegue a mano usa este mismo candado (la línea de arriba).
CANDADO="$BITACORAS/.candado"
export GIT_SSH_COMMAND="ssh -i ~/.ssh/tramites_deploy_key -o IdentitiesOnly=yes"

# ponytail: todo vive en main() y la última línea la llama y sale. Mismo cuidado que pull-deploy.sh con
# deploy() y rollback(): lo que corre después del `git reset --hard` ya está leído, así que da igual lo
# que el reset deje en este archivo.
main() {
  local orden=${SSH_ORIGINAL_COMMAND:-} sha punta head desplegado
  if [[ ! "$orden" =~ ^desplegar\ ([0-9a-f]{40})$ ]]; then
    echo "❌ orden no permitida: esta llave solo puede pedir «desplegar <sha de 40>»" >&2
    return 64
  fi
  sha=${BASH_REMATCH[1]}
  cd "$REPO_DIR"
  export REPO_DIR

  git fetch origin "$BRANCH" --quiet
  punta=$(git rev-parse "origin/$BRANCH")
  if [ "$sha" != "$punta" ]; then
    echo "❌ ${sha:0:7} no es la punta de $BRANCH en GitHub (${punta:0:7}): no se despliega. Si es más viejo, sería" >&2
    echo "   un rollback encubierto; si production avanzó, el build de la punta lo despliega." >&2
    return 65
  fi

  head=$(git rev-parse HEAD 2>/dev/null || echo none)
  desplegado=$(awk '{print $1}' data/deploy-info 2>/dev/null || true)
  if [ "$head" = "$sha" ] && [ "$desplegado" = "$sha" ]; then
    echo "== ${sha:0:7} ya sirve: no hay deploy que hacer, solo la verificación"
    local v=0
    bash deploy/verificar-deploy.sh despues "$sha" || v=$?
    return "$v"
  fi

  echo "== 1/3 antes: estado y respaldo de la base"
  if ! bash deploy/verificar-deploy.sh antes; then
    echo "❌ «antes» encontró fallos: no se despliega nada (el VPS quedó como estaba)" >&2
    return 66
  fi

  echo "== 2/3 deploy de ${sha:0:7} (pull-deploy.sh, fuera de esta sesión ssh)"
  mkdir -p "$BITACORAS"
  local bitacora fin pid rc
  bitacora="$BITACORAS/$(date +%Y%m%d-%H%M%S)-${sha:0:12}.log"
  fin="$bitacora.rc"
  # Las bitácoras de más de 60 días se borran; las recientes son la historia de los deploys.
  find "$BITACORAS" -maxdepth 1 -name '*.log*' -mtime +60 -delete 2>/dev/null || true
  # Comillas simples a propósito: $1, $2 y $3 los expande el bash de adentro, no este.
  # shellcheck disable=SC2016
  setsid -w bash -c 'flock -w 900 "$1" bash "$2/deploy/pull-deploy.sh"; echo $? > "$3"' \
    _ "$CANDADO" "$REPO_DIR" "$fin" > "$bitacora" 2>&1 < /dev/null &
  pid=$!
  tail -n +1 -f --pid="$pid" "$bitacora" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  rc=$(cat "$fin" 2>/dev/null || echo "?")
  if [ "$rc" != 0 ]; then
    echo "❌ pull-deploy.sh salió con $rc. Si hizo rollback, está arriba. Bitácora: $bitacora" >&2
    return 1
  fi

  echo "== 3/3 despues: que sea ${sha:0:7} el que sirve"
  local v=0
  bash deploy/verificar-deploy.sh despues "$sha" || v=$?
  return "$v"
}
main "$@"; exit $?
