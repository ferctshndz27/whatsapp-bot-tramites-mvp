#!/bin/bash
# ci/desplegar.sh <sha>: la etapa «Despliegue al VPS» de ci/Jenkinsfile.despliegue. Le pide al VPS, por
# ssh y con la llave de Jenkins, que despliegue ese commit. Del otro lado sshd solo deja correr
# deploy/entrada-jenkins.sh (orden forzada), que exige que <sha> sea la punta de production y hace el
# antes → deploy → despues. Este script no sabe desplegar: solo pide y transmite el veredicto.
#
# Del entorno (withCredentials del Jenkinsfile; nada de esto vive en el repo):
#   SSH_LLAVE    archivo de la llave privada            (credencial vps-tramites)
#   SSH_USUARIO  usuario del deploy en el VPS           (credencial vps-tramites)
#   SSH_HUELLA   UNA línea de known_hosts, «<host> <tipo> <llave>» o «[<host>]:<puerto> <tipo> <llave>»
#                (credencial vps-tramites-huella). El host al que se conecta SALE de esta línea, así que
#                no hay forma de conectarse a un host con la huella de otro.
# Sin StrictHostKeyChecking=accept-new: una llave de host distinta de la fijada detiene el deploy.
set -euo pipefail

sha=${1:-}
if [[ ! "$sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "❌ uso: ci/desplegar.sh <sha de 40 caracteres> (llegó: «$sha»)" >&2
  exit 64
fi
: "${SSH_LLAVE:?falta SSH_LLAVE (credencial vps-tramites)}"
: "${SSH_USUARIO:?falta SSH_USUARIO (credencial vps-tramites)}"
: "${SSH_HUELLA:?falta SSH_HUELLA (credencial vps-tramites-huella)}"

huella=$(printf '%s\n' "$SSH_HUELLA" | sed '/^[[:space:]]*$/d')
if [ "$(printf '%s\n' "$huella" | wc -l)" -ne 1 ]; then
  echo "❌ SSH_HUELLA debe ser UNA línea de known_hosts (trae $(printf '%s\n' "$huella" | wc -l))" >&2
  exit 64
fi
read -r host tipo llave _ <<< "$huella"
if [ -z "${llave:-}" ]; then
  echo "❌ SSH_HUELLA no tiene la forma «<host> <tipo> <llave>»" >&2
  exit 64
fi
case "$host" in
  '|'* | *,*)
    echo "❌ la huella trae el host cifrado o varios hosts: hace falta uno en claro (ssh-keyscan sin -H)" >&2
    exit 64 ;;
  '['*']:'*) puerto=${host##*]:}; host=${host#[}; host=${host%]:*} ;;
  *) puerto=22 ;;
esac

conocidos=$(mktemp)
trap 'rm -f "$conocidos"' EXIT
printf '%s\n' "$huella" > "$conocidos"

echo "▶ pidiendo al VPS ($tipo fijada) que despliegue ${sha:0:12}"
rc=0
ssh -i "$SSH_LLAVE" -p "$puerto" \
  -o BatchMode=yes -o IdentitiesOnly=yes \
  -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$conocidos" -o GlobalKnownHostsFile=/dev/null \
  -o ConnectTimeout=20 -o ServerAliveInterval=30 -o ServerAliveCountMax=6 \
  "$SSH_USUARIO@$host" "desplegar $sha" || rc=$?

case $rc in
  0)   echo "✅ desplegado y verificado: ${sha:0:12}" ;;
  255) echo "❌ ssh no conectó, o la llave de host del VPS no es la fijada (salida 255; el mensaje de ssh está arriba)" >&2 ;;
  64)  echo "❌ el VPS rechazó la orden: ¿su authorized_keys apunta a deploy/entrada-jenkins.sh?" >&2 ;;
  65)  echo "❌ ${sha:0:12} ya no es la punta de production: el build de la punta despliega" >&2 ;;
  66)  echo "❌ «antes» encontró fallos en el VPS: no se desplegó nada (arriba, cada ❌)" >&2 ;;
  *)   echo "❌ el deploy terminó con $rc (arriba, el paso que falló)" >&2 ;;
esac
exit "$rc"
