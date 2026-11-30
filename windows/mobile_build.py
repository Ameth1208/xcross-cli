#!/usr/bin/env python3
"""Compile XCross Mobile on this PC with Linux xtool (WSL on Windows).

Builds use the local Package.swift and never upload source, run GitHub Actions,
require a Git repository, or authenticate to Apple/GitHub. Public dependencies
are downloaded when needed. Personal signing remains a separate xcm command.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import uuid
import zipfile

from mobile_workflow import MobileError, validate_ipa


BUNDLE_ID = "com.xcross.mobile"
IPA_NAME = "XCrossMobile.ipa"
XTOOL_VERSION = "1.24.0"
SWIFT_VERSION = "6.4.3"
MIN_SWIFT = (6, 4)
SDK_VERSION = "epoch=4,darwinTools=1.1.0,oam=1.4.1"
PREPARER = "scripts/xcross/prepare-local-build.py"
OUTPUT_FILES = (IPA_NAME, "SHA256SUMS", "build-manifest.json", "LICENSE", "NOTICE.md")
# Official xtool 1.24.0 release asset digests, verified 2026-11-28.
# https://api.github.com/repos/xtool-org/xtool/releases/tags/1.24.0
XTOOL_ASSETS = {
    "x86_64": (54135288, "dbfd9d7216f077c84c171b688c4173c37c23ca76bf7fd185d1a9ae8a53dab59f"),
    "aarch64": (52525576, "4bc0515fed71efb86e82564f358efa0c4c6d76bf1bcfd4c5f256727b53ec59c8"),
}

# Shell source is fixed. Project paths and other user input are positional data.
LAUNCH = r'''
set -eu
swiftly_env="${SWIFTLY_HOME_DIR:-$HOME/.local/share/swiftly}/env.sh"
if [ -f "$swiftly_env" ]; then . "$swiftly_env"; fi
export GIT_TERMINAL_PROMPT=0
export GCM_INTERACTIVE=never
cd -- "$1"
shift
if [ "$1" = '__xcm_xtool__' ]; then
    shift
    pinned="$HOME/.local/share/xcross-mobile/xtool-1.24.0"
    legacy="$HOME/.local/share/xcross-cli/xtool"
    if [ -x "$pinned" ]; then tool="$pinned"
    elif [ -x "$legacy" ]; then tool="$legacy"
    elif command -v xtool >/dev/null 2>&1; then tool=$(command -v xtool)
    else echo 'Falta xtool. Ejecuta xcm deps.' >&2; exit 127
    fi
    exec env APPIMAGE_EXTRACT_AND_RUN=1 "$tool" "$@"
fi
exec "$@"
'''

INSTALL_SYSTEM = r'''
set -eu
if ! command -v apt-get >/dev/null 2>&1 || ! command -v dpkg-query >/dev/null 2>&1; then
    echo 'Preparacion automatica: Ubuntu/Debian. En otra distribucion instala Swift 6.4+, Python 3.10+, git, curl, gpg, zip/unzip y las dependencias de https://www.swift.org/install/linux/; repite doctor.' >&2
    exit 1
fi
packages=(ca-certificates curl gnupg python3 git unzip zip build-essential binutils
    libc6-dev libcurl4-openssl-dev libedit-dev libicu-dev libncurses-dev
    libpython3-dev libsqlite3-dev libxml2-dev libz3-dev zlib1g-dev pkg-config tzdata uuid-dev)
missing=()
for package in "${packages[@]}"; do
    status=$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)
    if [ "$status" != 'install ok installed' ]; then missing+=("$package"); fi
done
if [ "${#missing[@]}" -eq 0 ]; then
    echo '[OK] Dependencias Linux ya instaladas.'
    exit 0
fi
as_root() {
    if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo "$@"; fi
}
echo 'Instalando dependencias en esta distribucion Linux. sudo puede pedir su contrasena local.'
as_root apt-get update
as_root apt-get install -y "${missing[@]}"
'''

INSTALL_SWIFT = r'''
set -eu
version="$1"
if ! command -v swiftly >/dev/null 2>&1; then
    arch=$(uname -m)
    case "$arch" in x86_64|aarch64) ;; *) echo 'Arquitectura Swiftly no soportada.' >&2; exit 1;; esac
    stage=$(mktemp -d)
    trap 'rm -rf -- "$stage"' EXIT
    url="https://download.swift.org/swiftly/linux/swiftly-$arch.tar.gz"
    curl --fail --location --proto '=https' --tlsv1.2 "$url" -o "$stage/swiftly.tar.gz"
    curl --fail --location --proto '=https' --tlsv1.2 "$url.sig" -o "$stage/swiftly.tar.gz.sig"
    curl --fail --location --proto '=https' --tlsv1.2 'https://www.swift.org/keys/all-keys.asc' -o "$stage/keys.asc"
    mkdir -m 700 "$stage/keyring"
    gpg --batch --no-autostart --homedir "$stage/keyring" --import "$stage/keys.asc"
    gpg --batch --no-autostart --homedir "$stage/keyring" --verify "$stage/swiftly.tar.gz.sig" "$stage/swiftly.tar.gz"
    tar -xzf "$stage/swiftly.tar.gz" -C "$stage" --no-same-owner swiftly
    "$stage/swiftly" init --assume-yes --skip-install --no-modify-profile
    . "${SWIFTLY_HOME_DIR:-$HOME/.local/share/swiftly}/env.sh"
fi
# The project's .swift-version selects this toolchain without changing other
# projects' selection. Signature verification is explicitly retained.
swiftly install "$version" --verify --assume-yes
'''

INSTALL_XTOOL = r'''
set -eu
folder="$HOME/.local/share/xcross-mobile"
mkdir -p "$folder"
stage=$(mktemp "$folder/xtool-stage.XXXXXX")
trap 'rm -f -- "$stage"' EXIT
cp -- "$1" "$stage"
chmod 755 "$stage"
actual=$(env APPIMAGE_EXTRACT_AND_RUN=1 "$stage" --version)
if [ "$actual" != 'xtool 1.24.0' ]; then echo 'Version inesperada en el AppImage.' >&2; exit 1; fi
mv -f -- "$stage" "$folder/xtool-1.24.0"
echo '[OK] xtool 1.24.0 instalado para builds locales; se conserva el xtool del CLI.'
'''


class BuildError(Exception):
    pass


def redacted_message(value):
    value = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b", "[token omitido]", str(value))
    return re.sub(r"(?i)(https?://)[^\s/@]+:[^\s/@]+@", r"\1[credenciales omitidas]@", value)


class Runner:
    def run(self, arguments, *, stream=False, timeout=60, log_path=None):
        command = [str(value) for value in arguments]
        try:
            if stream and log_path is None:
                result = subprocess.run(command, check=False, timeout=timeout)
                if result.returncode:
                    raise BuildError(f"La herramienta local fallo (codigo {result.returncode}). Revisa la salida anterior.")
                return ""
            if stream:
                import codecs
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                with Path(log_path).open("a", encoding="utf-8") as log:
                    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
                        try:
                            while chunk := process.stdout.read1(4096):
                                output = decoder.decode(chunk)
                                print(output, end="", flush=True)
                                log.write(output)
                                log.flush()
                            tail = decoder.decode(b"", final=True)
                            if tail:
                                print(tail, end="", flush=True)
                                log.write(tail)
                            code = process.wait()
                        except BaseException:
                            process.terminate()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait()
                            raise
                if code:
                    raise BuildError(f"La compilacion local fallo (codigo {code}). Log: {log_path}")
                return ""
            result = subprocess.run(command, capture_output=True, check=False, timeout=timeout)
            output = result.stdout.decode("utf-8", errors="replace").replace("\x00", "")
            error = result.stderr.decode("utf-8", errors="replace").replace("\x00", "")
            if result.returncode:
                detail = redacted_message((error or output).strip())[-6000:]
                raise BuildError(detail or f"La herramienta local fallo (codigo {result.returncode}).")
            return output.strip()
        except FileNotFoundError as error:
            raise BuildError(f"No se encuentra {Path(command[0]).name}.") from error
        except subprocess.TimeoutExpired as error:
            raise BuildError("La herramienta local no respondio a tiempo. Revisa la distribucion WSL y vuelve a intentarlo.") from error


class LinuxEnvironment:
    def __init__(self, runner, distro=None, *, windows=None):
        self.runner = runner
        self.windows = os.name == "nt" if windows is None else windows
        self.prefix = []
        if self.windows:
            executable = shutil.which("wsl.exe")
            if not executable:
                raise BuildError("Falta WSL. Ejecuta wsl --install -d Ubuntu, reinicia si se solicita, abre Ubuntu y crea tu usuario. Despues repite xcm deps.")
            self.prefix = [executable]
            selected = distro or os.environ.get("XCM_WSL_DISTRO")
            if selected:
                self.prefix += ["--distribution", selected]
            self.prefix += ["--exec"]
        elif not sys.platform.startswith("linux"):
            raise BuildError("Este backend local requiere Linux o Windows con WSL.")
        elif distro:
            raise BuildError("--distro selecciona WSL desde Windows; dentro de Linux omite esa opcion.")
        try:
            self.runner.run(self.prefix + ["true"])
        except BuildError as error:
            raise BuildError("No hay una distribucion Linux preparada. En Windows: wsl --install -d Ubuntu; abre Ubuntu, completa su usuario/reinicio y repite xcm deps.\n" + str(error)) from error

    def path(self, path):
        absolute = str(Path(path).expanduser().resolve())
        if self.windows:
            return self.runner.run(self.prefix + ["wslpath", "-a", "-u", absolute])
        return absolute

    def command(self, arguments, *, cwd="/tmp"):
        return self.prefix + ["bash", "-lc", LAUNCH, "xcm-local", cwd] + [str(value) for value in arguments]

    def run(self, arguments, *, cwd="/tmp", **options):
        return self.runner.run(self.command(arguments, cwd=cwd), **options)

    def xtool(self, arguments, **options):
        return self.run(["__xcm_xtool__"] + list(arguments), **options)

    def script(self, script, arguments=(), **options):
        return self.run(["bash", "-c", script, "xcm-local-install"] + list(arguments), **options)


def read_project(path):
    project = Path(path).expanduser().resolve()
    marker = project / "xcross-project.json"
    try:
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 16384:
            raise BuildError("El marcador local no es un archivo regular valido.")
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BuildError("Abre el proyecto XCross Mobile 0.2.0 que contiene xcross-project.json.") from error
    expected = {"schema": 1, "name": "XCross Mobile", "bundleIdentifier": BUNDLE_ID, "buildBackend": "xtool-local"}
    if not isinstance(data, dict) or type(data.get("schema")) is not int or any(data.get(key) != value for key, value in expected.items()):
        raise BuildError("El marcador no corresponde a XCross Mobile con backend xtool-local.")
    for name in ("Package.swift", "xtool.yml", PREPARER):
        file = project / name
        if file.is_symlink() or not file.is_file():
            raise BuildError(f"Falta el archivo local requerido: {name}. Usa la carpeta completa de la version 0.2.0.")
    return project


def swift_version(output):
    match = re.search(r"\bSwift version (\d+)\.(\d+)(?:\.(\d+))?", output)
    if not match or "linux" not in output.lower():
        raise BuildError("No se detecto Swift para Linux. Swift instalado en Windows no sustituye la toolchain de WSL.")
    version = tuple(int(value or 0) for value in match.groups())
    if version[:2] < MIN_SWIFT:
        raise BuildError("Se necesita Swift 6.4 o posterior en Linux. Ejecuta xcm deps para preparar Swiftly.")
    return version


def xtool_version(output):
    if output.strip() != "xtool " + XTOOL_VERSION:
        raise BuildError(f"Este proyecto requiere xtool {XTOOL_VERSION}; ejecuta xcm deps para instalar la version fijada sin reemplazar tu otro xtool.")
    return XTOOL_VERSION


def sdk_version(output):
    versions = re.findall(r"^\s*Version:\s*(\S+)\s*$", output, re.MULTILINE)
    if "Darwin SDK is installed" not in output or versions != [SDK_VERSION]:
        raise BuildError('Falta el SDK Darwin compatible. Descarga Xcode 27.1.xip desde Apple y ejecuta xcm mobile deps --install --xcode-xip "C:\\ruta\\Xcode_27.1.xip". Dentro de Linux usa la ruta Linux del archivo.')
    return versions[0]


@dataclass(frozen=True)
class Toolchain:
    swift: str
    xtool: str
    sdk: str


def preflight(environment, project):
    cwd = environment.path(project)
    swift = environment.run(["swift", "--version"], cwd=cwd)
    swift_version(swift)
    tool = xtool_version(environment.xtool(["--version"], cwd=cwd))
    sdk = sdk_version(environment.xtool(["sdk", "status"], cwd=cwd))
    environment.run(["python3", "-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"], cwd=cwd)
    environment.run(["git", "--version"], cwd=cwd)
    return Toolchain(swift.splitlines()[0], tool, sdk)


def hash_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_xtool(architecture, destination):
    if architecture not in XTOOL_ASSETS:
        raise BuildError("Arquitectura Linux no soportada: " + architecture)
    expected_size, expected_sha = XTOOL_ASSETS[architecture]
    url = f"https://github.com/xtool-org/xtool/releases/download/{XTOOL_VERSION}/xtool-{architecture}.AppImage"
    request = urllib.request.Request(url, headers={"User-Agent": "XCrossMobile-local-build"})
    size = 0
    digest = hashlib.sha256()
    with urllib.request.urlopen(request, timeout=60) as response, Path(destination).open("xb") as target:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > expected_size:
                raise BuildError("El AppImage supera el tamano de la version verificada.")
            digest.update(chunk)
            target.write(chunk)
    if size != expected_size or digest.hexdigest() != expected_sha:
        raise BuildError("El AppImage no coincide con el tamano/SHA-256 fijado. No se instalara.")


def install_xtool(environment):
    architecture = environment.run(["uname", "-m"]).strip()
    with tempfile.TemporaryDirectory(prefix="xcm-local-xtool-") as temporary:
        appimage = Path(temporary) / "xtool.AppImage"
        print(f"Descargando xtool {XTOOL_VERSION} para {architecture}; se verificara su SHA-256.", flush=True)
        download_xtool(architecture, appimage)
        environment.script(INSTALL_XTOOL, [environment.path(appimage)], stream=True, timeout=300)


def validate_xip(path):
    file = Path(path).expanduser().resolve()
    if file.suffix.lower() != ".xip" or not file.is_file():
        raise BuildError("--xcode-xip requiere un archivo .xip local descargado de Apple.")
    with file.open("rb") as source:
        if source.read(4) != b"xar!":
            raise BuildError("El archivo no tiene la cabecera XIP de Xcode.")
    return file


def dependencies(args, runner):
    project = read_project(args.project)
    if args.xcode_xip and not args.install:
        raise BuildError("Usa --install junto con --xcode-xip para importar el SDK.")
    xip = validate_xip(args.xcode_xip) if args.xcode_xip else None
    environment = LinuxEnvironment(runner, args.distro)
    cwd = environment.path(project)
    if args.install:
        environment.script(INSTALL_SYSTEM, stream=True, timeout=None, cwd=cwd)
        try:
            swift_version(environment.run(["swift", "--version"], cwd=cwd))
            print("[OK] Swift Linux compatible; se reutiliza.")
        except BuildError:
            environment.script(INSTALL_SWIFT, [SWIFT_VERSION], stream=True, timeout=None, cwd=cwd)
            swift_version(environment.run(["swift", "--version"], cwd=cwd))
        try:
            xtool_version(environment.xtool(["--version"], cwd=cwd))
            print("[OK] xtool 1.24.0 disponible; se reutiliza.")
        except BuildError:
            install_xtool(environment)
        try:
            sdk_version(environment.xtool(["sdk", "status"], cwd=cwd))
            print("[OK] SDK Darwin compatible; se conserva.")
        except BuildError:
            if xip is None:
                raise BuildError('Herramientas locales preparadas. Falta importar el SDK: xcm mobile deps --install --xcode-xip "C:\\ruta\\Xcode_27.1.xip". Descargalo personalmente desde https://developer.apple.com/download/all/?q=Xcode .')
            environment.xtool(["sdk", "install", environment.path(xip)], cwd=cwd, stream=True, timeout=None)
    tools = preflight(environment, project)
    print("[OK] " + tools.swift)
    print("[OK] xtool " + tools.xtool + " / SDK " + tools.sdk)
    print("Listo para iniciar un build local: xcm build --configuration release")
    print("La comprobacion no acredita todavia que la app compile ni que funcione en un iPhone.")
    return tools


@contextmanager
def build_lock(project):
    folder = project / ".xcross-build"
    if folder.is_symlink():
        raise BuildError(".xcross-build no puede ser un enlace.")
    folder.mkdir(exist_ok=True)
    lock = folder / "local-build.lock"
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise BuildError("Ya hay un build local o un bloqueo pendiente en .xcross-build/local-build.lock. Comprueba que no quede un build activo antes de quitar ese archivo.") from error
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            json.dump({"pid": os.getpid(), "created": datetime.now(timezone.utc).isoformat()}, target)
        yield folder
    finally:
        lock.unlink(missing_ok=True)


def regular_file(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise BuildError(f"No se genero un archivo regular: {path.name}")
    return path


def validate_built_ipa(path):
    regular_file(path)
    try:
        main_plist, info = validate_ipa(path)
    except MobileError as error:
        raise BuildError(str(error)) from error
    if info.get("CFBundleIdentifier") != BUNDLE_ID or info.get("CFBundleExecutable") != "XCrossMobile":
        raise BuildError("La IPA generada no tiene la identidad/ejecutable de XCross Mobile.")
    if info.get("CFBundleSupportedPlatforms") != ["iPhoneOS"]:
        raise BuildError("La IPA no declara la plataforma iPhoneOS.")
    if not isinstance(info.get("CFBundleVersion"), str) or not info["CFBundleVersion"]:
        raise BuildError("La IPA no declara su numero de build.")
    with zipfile.ZipFile(path) as archive:
        with archive.open(str(PurePosixPath(main_plist).parent / "XCrossMobile")) as executable:
            header = executable.read(16)
    # Thin arm64 MH_EXECUTE is the output of xtool's default arm64-apple-ios.
    if len(header) != 16 or header[:4] != b"\xcf\xfa\xed\xfe" or int.from_bytes(header[4:8], "little") != 0x0100000C or int.from_bytes(header[12:16], "little") != 2:
        raise BuildError("El ejecutable no es un Mach-O arm64 de aplicacion. No se publica una IPA incompleta.")
    return info


def publish_artifact(folder, destination):
    if destination.is_symlink():
        raise BuildError("La carpeta de salida no puede ser un enlace.")
    destination.mkdir(parents=True, exist_ok=True)
    names = [name for name in OUTPUT_FILES if (folder / name).exists()]
    for name in names:
        regular_file(folder / name)
        target = destination / name
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise BuildError(f"El destino {name} no es un archivo regular; se conserva la IPA anterior.")
    with tempfile.TemporaryDirectory(prefix=".xcross-publish-", dir=destination) as temporary:
        stage, backup = Path(temporary) / "new", Path(temporary) / "old"
        stage.mkdir(); backup.mkdir()
        originals, replaced = set(), []
        for name in names:
            shutil.copy2(folder / name, stage / name)
            if (destination / name).exists():
                shutil.copy2(destination / name, backup / name)
                originals.add(name)
        try:
            for name in names:
                os.replace(stage / name, destination / name)
                replaced.append(name)
        except BaseException:
            for name in reversed(replaced):
                if name in originals:
                    os.replace(backup / name, destination / name)
                else:
                    (destination / name).unlink(missing_ok=True)
            raise


def run_build(args, runner):
    project = read_project(args.project)
    environment = LinuxEnvironment(runner, args.distro)
    tools = preflight(environment, project)
    cwd = environment.path(project)
    output = Path(args.output_dir).expanduser() if args.output_dir else project / "dist"
    if not output.is_absolute():
        output = project / output
    if output.is_symlink():
        raise BuildError("La carpeta de salida no puede ser un enlace.")
    output = output.resolve()
    if output in (project, project / "xtool"):
        raise BuildError("Selecciona una carpeta de salida separada, como dist.")
    generated = project / "xtool" / IPA_NAME
    if generated.parent.is_symlink():
        raise BuildError("La carpeta xtool no puede ser un enlace.")
    with build_lock(project) as cache:
        log_directory = cache / "logs"
        if log_directory.is_symlink():
            raise BuildError("La carpeta de logs no puede ser un enlace.")
        log_directory.mkdir(exist_ok=True)
        identity = uuid.uuid4().hex
        log = log_directory / ("local-build-" + identity + ".log")
        log.write_text("Backend: xtool-local\n" + tools.swift + "\nxtool " + tools.xtool + "\n", encoding="utf-8")
        print(f"Compilando localmente en este PC. Log: {log}", flush=True)
        preparer = environment.path(project / PREPARER)
        environment.run(["python3", preparer, "--project", cwd], cwd=cwd, stream=True, timeout=None, log_path=log)
        input_hashes = {name: hash_file(project / name) for name in ("Package.swift", "xtool.yml", "xcross-project.json")}
        previous = cache / ("previous-ipa-" + identity)
        if generated.exists() or generated.is_symlink():
            regular_file(generated)
            os.replace(generated, previous)
        succeeded = False
        try:
            environment.xtool(["dev", "build", "--configuration", args.configuration, "--ipa"], cwd=cwd, stream=True, timeout=None, log_path=log)
            environment.run(["python3", preparer, "--project", cwd, "--verify"], cwd=cwd, stream=True, timeout=None, log_path=log)
            if any(hash_file(project / name) != digest for name, digest in input_hashes.items()):
                raise BuildError("Un manifiesto cambio durante el build. Repite la compilacion con los archivos actuales.")
            info = validate_built_ipa(generated)
            checksum = hash_file(generated)
            with tempfile.TemporaryDirectory(prefix="local-artifact-", dir=cache) as temporary:
                stage = Path(temporary)
                shutil.copy2(generated, stage / IPA_NAME)
                if hash_file(stage / IPA_NAME) != checksum:
                    raise BuildError("La IPA cambio durante la copia; se conserva la salida anterior.")
                metadata = {"schema": 1, "backend": "xtool-local", "ipa": IPA_NAME,
                            "bundleIdentifier": BUNDLE_ID, "version": info.get("CFBundleShortVersionString"),
                            "build": info["CFBundleVersion"], "configuration": args.configuration,
                            "swift": tools.swift, "xtool": tools.xtool, "sdk": tools.sdk,
                            "sha256": checksum, "createdAt": datetime.now(timezone.utc).isoformat(),
                            "requiresPersonalSigning": True,
                            "inputManifests": input_hashes}
                (stage / "build-manifest.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
                (stage / "SHA256SUMS").write_text(checksum + "  " + IPA_NAME + "\n", encoding="utf-8")
                for name in ("LICENSE", "NOTICE.md"):
                    if (project / name).is_file():
                        shutil.copy2(project / name, stage / name)
                publish_artifact(stage, output)
            succeeded = True
        finally:
            if previous.exists():
                if succeeded:
                    previous.unlink()
                else:
                    os.replace(previous, generated)
    print(f"[OK] Compilacion local terminada. IPA comprobada: {output / IPA_NAME}")
    print("SHA-256: " + checksum)
    print(f'Firma e instalacion en Windows: xcm mobile setup "{output / IPA_NAME}"')
    return output / IPA_NAME


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    actions = result.add_subparsers(dest="action", required=True)
    for name in ("build", "doctor", "deps"):
        command = actions.add_parser(name)
        command.add_argument("--project", default=".", help="Carpeta raiz del proyecto SwiftPM XCross Mobile.")
        command.add_argument("--distro", help="Distribucion WSL al ejecutar desde Windows; tambien XCM_WSL_DISTRO.")
        if name == "deps":
            command.add_argument("--install", action="store_true", help="Preparar dependencias Linux, Swift y xtool si faltan.")
            command.add_argument("--xcode-xip", help="Archivo local de Xcode descargado de Apple para importar el SDK.")
        if name == "build":
            command.add_argument("--configuration", choices=("release", "debug"), default="release")
            command.add_argument("--output-dir", help="Salida local; por defecto dist dentro del proyecto.")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    if sys.version_info < (3, 10):
        print("[X] Se necesita Python 3.10 o posterior.", file=sys.stderr)
        return 1
    runner = Runner()
    try:
        if args.action == "deps":
            dependencies(args, runner)
        elif args.action == "doctor":
            project = read_project(args.project)
            tools = preflight(LinuxEnvironment(runner, args.distro), project)
            print("[OK] " + tools.swift)
            print("[OK] xtool " + tools.xtool + " / SDK " + tools.sdk)
            print("Backend: compilacion local Linux/WSL. No se necesita subir el proyecto ni iniciar sesion para compilar.")
            print("El diagnostico no compila ni acredita una instalacion en iPhone.")
        else:
            run_build(args, runner)
        return 0
    except KeyboardInterrupt:
        print("\nOperacion local interrumpida; no se confirma una nueva IPA.", file=sys.stderr)
        return 130
    except (BuildError, OSError, ValueError, zipfile.BadZipFile) as error:
        print("[X] " + redacted_message(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
