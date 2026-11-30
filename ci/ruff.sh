#!/usr/bin/env bash
# Etapa «ruff» del Jenkinsfile y paso del job `lint` de GitHub Actions: la misma puerta en los dos.
# Qué reglas y por qué está en ruff.toml; la versión, en requirements-dev.txt. A mano, desde un venv
# con requirements-dev.txt: ci/ruff.sh
# Revisa solo los .py versionados: un `ruff check .` también vería los scripts sin versionar de quien
# lo corre a mano y pondría rojo lo que en CI no existe. --force-exclude aplica el extend-exclude de
# ruff.toml a la lista explícita (el harness, que no viaja por git).
set -euo pipefail
cd "$(dirname "$0")/.."
# El usuario del contenedor de Jenkins no trae HOME propio (igual que en ci/pytest.sh).
if [ ! -w "${HOME:-/nonexistent}" ]; then
  HOME="$(mktemp -d)"
  export HOME
fi
ruff --version
# -r: sin archivos, xargs correría `ruff check` solo, que revisa el árbol entero.
git ls-files -z -- '*.py' | xargs -0 -r ruff check --no-cache --force-exclude "$@"
