"""El despliegue que hace Jenkins: ci/desplegar.sh de un lado y deploy/entrada-jenkins.sh del otro.

Jenkins (job «tramites-despliegue», ci/Jenkinsfile.despliegue) entra al VPS por ssh con una llave que
cualquier job de ese Jenkins puede atar. El VPS es el que pone el límite: esa llave solo corre
deploy/entrada-jenkins.sh (orden forzada en authorized_keys), y esa entrada solo acepta desplegar la punta
de production. Si algo de esto se afloja, la llave de Jenkins sirve para regresar producción a un commit
viejo o para pedir otra cosa que un deploy.

Se ejercitan los scripts REALES. La entrada vive dentro de un checkout de mentira, como en el VPS, con su
remoto, el pull-deploy.sh verdadero y `docker` y `curl` stubbeados. ci/desplegar.sh corre con un `ssh` de
mentira que anota con qué lo llamaron. No hacen falta red, demonio de docker ni sshd, así que corre igual
en Actions y en Jenkins.
"""

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parent.parent
ENTRADA = RAIZ / "deploy" / "entrada-jenkins.sh"
PULL_DEPLOY = RAIZ / "deploy" / "pull-deploy.sh"
DESPLEGAR = RAIZ / "ci" / "desplegar.sh"

# El verificar-deploy.sh del VPS de mentira: anota la fase y sale con lo que diga el entorno.
VERIFICAR_STUB = """#!/bin/bash
echo "$*" >> "$VERIFICAR_LOG"
case "$1" in
  antes)   exit "${VERIFICAR_ANTES_RC:-0}" ;;
  despues) exit "${VERIFICAR_DESPUES_RC:-0}" ;;
esac
exit 9
"""


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def _commit(trabajo: Path, contenido: str, mensaje: str) -> str:
    (trabajo / "f").write_text(contenido)
    _git(trabajo, "add", "-A")
    _git(trabajo, "commit", "-qm", mensaje)
    return _git(trabajo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture()
def vps(tmp_path):
    """GitHub de mentira (repo bare) con production en v1 → v2, y el checkout del «VPS» sirviendo v1.
    La entrada y pull-deploy.sh son copias de los reales, versionadas en ese checkout como en el VPS."""
    origen, trabajo, repo, binarios = (tmp_path / d for d in ("origen", "trabajo", "repo", "bin"))
    for d in (origen, trabajo, binarios):
        d.mkdir()
    _git(origen, "init", "-q", "--bare", "--initial-branch=production", ".")
    _git(trabajo, "init", "-q", "--initial-branch=production", ".")
    _git(trabajo, "config", "user.email", "t@t")
    _git(trabajo, "config", "user.name", "t")
    (trabajo / "deploy").mkdir()
    (trabajo / "deploy" / "entrada-jenkins.sh").write_text(ENTRADA.read_text())
    (trabajo / "deploy" / "pull-deploy.sh").write_text(PULL_DEPLOY.read_text())
    (trabajo / "deploy" / "verificar-deploy.sh").write_text(VERIFICAR_STUB)
    v1 = _commit(trabajo, "v1", "v1 sirve")
    v2 = _commit(trabajo, "v2", "v2 promovido")
    _git(trabajo, "remote", "add", "origin", str(origen))
    _git(trabajo, "push", "-q", "origin", "production")

    _git(tmp_path, "clone", "-q", str(origen), str(repo))
    _git(repo, "checkout", "-q", v1)
    (repo / "data").mkdir()
    (repo / "data" / "deploy-info").write_text(f"{v1} 2026-11-30T00:00:00-06:00\n")

    docker_log = tmp_path / "docker.log"
    (binarios / "docker").write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{docker_log}"\n'
        # Para la prueba de la sesión caída: el build espera hasta que la prueba lo suelte.
        'if [ "$1 $2" = "compose up" ] && [ -n "${PAUSA_EN_BUILD:-}" ]; then\n'
        '  touch "$PAUSA_EN_BUILD.empezo"\n'
        '  while [ ! -f "$PAUSA_EN_BUILD.sigue" ]; do command -p sleep 0.1; done\n'
        "fi\n"
        "exit 0\n"
    )
    (binarios / "curl").write_text('#!/bin/bash\nexit "${CURL_RC:-0}"\n')
    (binarios / "sleep").write_text("#!/bin/bash\nexit 0\n")  # el health check no espera 5 s por vuelta
    for f in binarios.iterdir():
        f.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{binarios}:{os.environ['PATH']}",
        "HOME": str(tmp_path),  # de aquí salen el candado y las bitácoras: ~/despliegues
        "VERIFICAR_LOG": str(tmp_path / "verificar.log"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    env.pop("REPO_DIR", None)
    return {"repo": repo, "v1": v1, "v2": v2, "env": env, "tmp": tmp_path, "docker_log": docker_log}


def _entrada(vps, orden: str | None, **env) -> subprocess.CompletedProcess:
    entorno = {**vps["env"], **env}
    if orden is None:
        entorno.pop("SSH_ORIGINAL_COMMAND", None)
    else:
        entorno["SSH_ORIGINAL_COMMAND"] = orden
    return subprocess.run(["bash", str(vps["repo"] / "deploy" / "entrada-jenkins.sh")], cwd=vps["tmp"],
                          env=entorno, capture_output=True, text=True, timeout=120, check=False)


def _head(vps) -> str:
    return _git(vps["repo"], "rev-parse", "HEAD").stdout.strip()


def _desplegado(vps) -> str:
    return (vps["repo"] / "data" / "deploy-info").read_text().split()[0]


def _fases(vps) -> list[str]:
    log = vps["tmp"] / "verificar.log"
    return log.read_text().splitlines() if log.exists() else []


def _docker_corrio(vps) -> bool:
    return vps["docker_log"].exists() and "compose up" in vps["docker_log"].read_text()


# ── deploy/entrada-jenkins.sh ─────────────────────────────────────────────────────────────────


def test_control_desplegar_la_punta_de_production_pasa_por_antes_deploy_y_despues(vps):
    """CONTROL POSITIVO del banco: sin él, las pruebas de rechazo de abajo pasarían aunque la entrada no
    desplegara nunca nada. La punta se despliega con el pull-deploy.sh real y se verifica con ESE sha."""
    r = _entrada(vps, f"desplegar {vps['v2']}")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _head(vps) == vps["v2"], "HEAD no llegó a la punta de production"
    assert _desplegado(vps) == vps["v2"], "data/deploy-info no dice el commit nuevo: pull-deploy.sh no terminó"
    assert _fases(vps) == ["antes", f"despues {vps['v2']}"], "el orden tiene que ser antes → deploy → despues <sha>"
    assert _docker_corrio(vps)
    assert "deploy OK" in r.stdout, "la bitácora de pull-deploy.sh no llegó a la consola de Jenkins"


@pytest.mark.parametrize("orden", [
    None,
    "",
    "bash",
    "desplegar",
    "desplegar abc123",
    "desplegar {v2} ; touch /tmp/x",
    "desplegar {v2} extra",
    "desplegar {V2}",
    "  desplegar {v2}",
    "verificar antes",
])
def test_la_llave_de_jenkins_solo_puede_pedir_desplegar_un_sha_de_40(vps, orden):
    """Cualquier otra cosa que mande el cliente (una shell, otra orden, un sha con algo pegado) se rechaza
    sin tocar el VPS. Es lo único que separa la llave de Jenkins de un acceso de shell al servidor."""
    orden = None if orden is None else orden.format(v2=vps["v2"], V2=vps["v2"].upper())
    r = _entrada(vps, orden)
    assert r.returncode == 64, (orden, r.returncode, r.stderr)
    assert "orden no permitida" in r.stderr
    assert _head(vps) == vps["v1"] and _fases(vps) == [] and not _docker_corrio(vps)


def test_un_commit_viejo_no_se_despliega_aunque_este_en_production(vps):
    """v1 está en la historia de production, pero ya no es la punta: desplegarlo sería regresar el bot a una
    versión vieja con la llave de Jenkins. Se niega sin correr ni «antes»."""
    _git(vps["repo"], "checkout", "-q", vps["v2"])  # el VPS ya sirve v2…
    (vps["repo"] / "data" / "deploy-info").write_text(f"{vps['v2']} x\n")
    r = _entrada(vps, f"desplegar {vps['v1']}")  # …y alguien pide v1
    assert r.returncode == 65, (r.returncode, r.stderr)
    assert "no es la punta" in r.stderr
    assert _head(vps) == vps["v2"] and _fases(vps) == [] and not _docker_corrio(vps)


def test_un_sha_que_github_no_conoce_no_se_despliega(vps):
    r = _entrada(vps, "desplegar " + "ab" * 20)
    assert r.returncode == 65, (r.returncode, r.stderr)
    assert _head(vps) == vps["v1"] and not _docker_corrio(vps)


def test_el_entorno_del_cliente_no_elige_el_repo(vps, tmp_path_factory):
    """sshd solo deja pasar LANG y LC_* del cliente, pero si un día alguien abre AcceptEnv, un REPO_DIR
    del cliente no puede mandar el deploy a otro checkout: la ruta sale de dónde vive la entrada."""
    otro = tmp_path_factory.mktemp("otro-checkout")
    r = _entrada(vps, f"desplegar {vps['v2']}", REPO_DIR=str(otro))
    assert r.returncode == 0, r.stdout + r.stderr
    assert _head(vps) == vps["v2"] and list(otro.iterdir()) == []


def test_si_antes_encuentra_fallos_no_se_toca_nada(vps):
    """«antes» ve un VPS en mal estado (deploy fallido pendiente, disco lleno, sin respaldo): encimar otro
    deploy es la regla que verificar-deploy.sh existe para impedir. Sale 66 y HEAD no se mueve."""
    r = _entrada(vps, f"desplegar {vps['v2']}", VERIFICAR_ANTES_RC="1")
    assert r.returncode == 66, (r.returncode, r.stderr)
    assert _head(vps) == vps["v1"], "HEAD se movió con «antes» en rojo"
    assert _fases(vps) == ["antes"] and not _docker_corrio(vps)


def test_un_deploy_que_no_levanta_hace_rollback_y_jenkins_lo_ve_rojo(vps):
    """El health check nunca responde: el pull-deploy.sh real regresa al commit anterior. La entrada tiene que
    devolver el fallo (Jenkins en rojo) y no correr «despues», que daría un veredicto sobre el commit viejo."""
    r = _entrada(vps, f"desplegar {vps['v2']}", CURL_RC="1")
    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert _head(vps) == vps["v1"], "no hubo rollback: HEAD quedó en el commit que no levantó"
    assert _desplegado(vps) == vps["v1"]
    assert "rollback a" in r.stdout, "la bitácora del rollback no llegó a la consola de Jenkins"
    assert _fases(vps) == ["antes"]


def test_volver_a_pedir_lo_que_ya_sirve_solo_lo_verifica(vps):
    """Repetir el build (o el primero tras dar de alta el job) no reconstruye nada: solo «despues»."""
    _git(vps["repo"], "checkout", "-q", vps["v2"])
    (vps["repo"] / "data" / "deploy-info").write_text(f"{vps['v2']} x\n")
    r = _entrada(vps, f"desplegar {vps['v2']}", VERIFICAR_DESPUES_RC="1")
    assert r.returncode == 1, "el veredicto de «despues» no llegó como salida"
    assert _fases(vps) == [f"despues {vps['v2']}"] and not _docker_corrio(vps)


def test_el_deploy_termina_aunque_la_sesion_ssh_se_caiga_a_la_mitad(vps):
    """Jenkins aborta el build, o la red se cae, a mitad del `--build`, y muere la sesión. Si el deploy
    muriera con ella, HEAD quedaría en el commit nuevo sin contenedor y sin rollback, y el siguiente intento
    vería LOCAL == REMOTE y saldría 0 con el bot caído. El deploy corre en su propia sesión (setsid) y
    tiene que terminar solo."""
    pausa = vps["tmp"] / "pausa"
    entorno = {**vps["env"], "SSH_ORIGINAL_COMMAND": f"desplegar {vps['v2']}", "PAUSA_EN_BUILD": str(pausa)}
    proc = subprocess.Popen(["bash", str(vps["repo"] / "deploy" / "entrada-jenkins.sh")], cwd=vps["tmp"],
                            env=entorno, start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        limite = time.monotonic() + 60
        while not Path(f"{pausa}.empezo").exists():
            assert time.monotonic() < limite, "el deploy nunca llegó al build"
            assert proc.poll() is None, "la entrada terminó antes del build"
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGKILL)  # se cae la sesión: muere todo su grupo de procesos
        proc.wait(timeout=10)
    finally:
        Path(f"{pausa}.sigue").touch()

    limite = time.monotonic() + 30
    while _desplegado(vps) != vps["v2"] and time.monotonic() < limite:
        time.sleep(0.1)
    assert _desplegado(vps) == vps["v2"], "el deploy murió con la sesión ssh"
    assert _head(vps) == vps["v2"]
    limite = time.monotonic() + 10
    while not list((vps["tmp"] / "despliegues").glob("*.rc")) and time.monotonic() < limite:
        time.sleep(0.1)
    finales = list((vps["tmp"] / "despliegues").glob("*.rc"))
    assert len(finales) == 1 and finales[0].read_text().strip() == "0"


def test_la_entrada_vive_en_una_funcion_que_la_ultima_linea_llama_y_sale():
    """Lo que corre después del `git reset --hard` tiene que estar ya leído cuando el reset cambia este
    archivo: todo vive en main() y la última línea la llama y sale. Mismo cuidado que pull-deploy.sh."""
    lineas = [linea for linea in ENTRADA.read_text().splitlines() if linea.strip()]
    assert lineas[-1] == 'main "$@"; exit $?'
    assert "set -euo pipefail" in ENTRADA.read_text()


# ── ci/desplegar.sh, el lado de Jenkins ──────────────────────────────────────────────────────

SHA = "0123456789abcdef0123456789abcdef01234567"
LLAVE_HOST = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPruebaPruebaPruebaPruebaPruebaPruebaPrueba"


@pytest.fixture()
def jenkins(tmp_path):
    """Un `ssh` de mentira que anota sus argumentos y el known_hosts que le dieron, y sale con SSH_RC."""
    binarios = tmp_path / "bin"
    binarios.mkdir()
    (binarios / "ssh").write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$@" > "{tmp_path}/ssh.args"\n'
        'for a in "$@"; do case "$a" in UserKnownHostsFile=*) '
        f'cp "${{a#UserKnownHostsFile=}}" "{tmp_path}/ssh.known_hosts";; esac; done\n'
        'exit "${SSH_RC:-0}"\n'
    )
    (binarios / "ssh").chmod(0o755)
    llave = tmp_path / "llave"
    llave.write_text("no es una llave\n")
    env = {**os.environ, "PATH": f"{binarios}:{os.environ['PATH']}", "TMPDIR": str(tmp_path),
           "SSH_LLAVE": str(llave), "SSH_USUARIO": "deploy", "SSH_HUELLA": f"203.0.113.7 {LLAVE_HOST}\n"}
    return {"tmp": tmp_path, "env": env}


def _desplegar(jenkins, *args, **env):
    return subprocess.run(["bash", str(DESPLEGAR), *args], env={**jenkins["env"], **env},
                          capture_output=True, text=True, timeout=30, check=False)


def _args_ssh(jenkins) -> list[str]:
    archivo = jenkins["tmp"] / "ssh.args"
    return archivo.read_text().splitlines() if archivo.exists() else []


def test_jenkins_pide_el_deploy_al_host_de_la_huella_y_exige_esa_llave(jenkins):
    """CONTROL POSITIVO, y lo que importa del lado de Jenkins: el host sale de la huella fijada, la llave de
    host se exige (StrictHostKeyChecking=yes, nunca accept-new) y lo único que se manda es la orden."""
    r = _desplegar(jenkins, SHA)
    assert r.returncode == 0, r.stderr
    args = _args_ssh(jenkins)
    for opcion in ("StrictHostKeyChecking=yes", "BatchMode=yes", "IdentitiesOnly=yes", "GlobalKnownHostsFile=/dev/null"):
        assert opcion in args, f"falta -o {opcion}: {args}"
    assert args[-2:] == ["deploy@203.0.113.7", f"desplegar {SHA}"]
    assert args[args.index("-p") + 1] == "22"
    assert (jenkins["tmp"] / "ssh.known_hosts").read_text().strip() == f"203.0.113.7 {LLAVE_HOST}"
    assert not list(jenkins["tmp"].glob("tmp.*")), "el known_hosts temporal no se borró"


def test_un_puerto_distinto_sale_de_la_huella(jenkins):
    r = _desplegar(jenkins, SHA, SSH_HUELLA=f"[203.0.113.7]:2222 {LLAVE_HOST}")
    assert r.returncode == 0, r.stderr
    args = _args_ssh(jenkins)
    assert args[args.index("-p") + 1] == "2222" and args[-2] == "deploy@203.0.113.7"


@pytest.mark.parametrize("huella", [
    f"203.0.113.7 {LLAVE_HOST}\n203.0.113.8 {LLAVE_HOST}",
    f"|1|c2FsdA==|aGFzaA== {LLAVE_HOST}",
    f"203.0.113.7,otro.example {LLAVE_HOST}",
    "203.0.113.7 ssh-ed25519",
])
def test_una_huella_ambigua_no_conecta(jenkins, huella):
    """Dos hosts, un host cifrado o una línea incompleta: no hay un solo host del cual salga la conexión."""
    r = _desplegar(jenkins, SHA, SSH_HUELLA=huella)
    assert r.returncode == 64, (huella, r.returncode, r.stderr)
    assert _args_ssh(jenkins) == [], "se intentó conectar con una huella ambigua"


@pytest.mark.parametrize("sha", ["", "HEAD", SHA[:12], SHA.upper(), SHA + "0"])
def test_sin_un_sha_completo_no_se_pide_nada(jenkins, sha):
    r = _desplegar(jenkins, sha)
    assert r.returncode == 64 and _args_ssh(jenkins) == []


@pytest.mark.parametrize("rc, explicacion", [
    (255, "llave de host"), (64, "rechazó la orden"), (65, "punta de production"), (66, "«antes»"), (1, "terminó con 1"),
])
def test_el_veredicto_del_vps_llega_tal_cual_a_jenkins(jenkins, rc, explicacion):
    r = _desplegar(jenkins, SHA, SSH_RC=str(rc))
    assert r.returncode == rc
    assert explicacion in r.stderr
