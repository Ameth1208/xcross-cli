"""Run the official Linux xtool from Windows through WSL; never transfer credentials.

IPA installation uses xtool's existing provisioning/signing/install pipeline.
Swift and a Darwin SDK are needed for source builds, not for installing an IPA.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

from ipa_inspect import inspect_ipa


SWIFT_ENV = r'''
if [ -f "${SWIFTLY_HOME_DIR:-$HOME/.local/share/swiftly}/env.sh" ]; then
    . "${SWIFTLY_HOME_DIR:-$HOME/.local/share/swiftly}/env.sh"
fi
'''

# All user data travels as positional arguments, never as shell source.
LAUNCH = SWIFT_ENV + r'''
set -eu
# Prefer an explicitly selected usbmuxd socket. Otherwise reuse the Windows
# Apple Mobile Device Service when connect-usb configured the WSL-only relay.
if [ -z "${USBMUXD_SOCKET_ADDRESS:-}" ]; then
    gateway=$(ip route show default 2>/dev/null | awk 'NR==1 {print $3}')
    # The Windows Apple Mobile Device Service is exposed through the WSL
    # gateway. Do not rely on /dev/tcp probing here: some WSL bash builds
    # report a false negative even when the relay accepts usbmux traffic.
    if [ -n "$gateway" ]; then export USBMUXD_SOCKET_ADDRESS="$gateway:27015"; fi
fi
managed="$HOME/.local/share/xcross-cli/xtool"
if [ -x "$managed" ]; then
    tool="$managed"
elif command -v xtool >/dev/null 2>&1; then
    tool=$(command -v xtool)
else
    echo 'Falta xtool en WSL. Ejecuta: xcm xtool install-tool' >&2
    exit 127
fi
cd "$1"
shift
if [ "${1:-}" = dev ] && { [ "${2:-}" = build ] || [ "${2:-}" = run ]; }; then
    # xtool recreates its builder directory after planning, then invokes Swift
    # with automatic resolution disabled. Seed its lock at that invocation,
    # rather than before xtool deletes the directory (upstream issue #290).
    export XCM_BUILD_ROOT="$(pwd -P)"
    export XCM_REAL_SWIFT="$(command -v swift)"
    shim=$(mktemp -d)
    trap 'rm -rf -- "$shim"' EXIT
    # The target is iOS. Host .pc files can inject ELF library directories into
    # the Mach-O link (for example ZIPFoundation's zlib dependency on Linux).
    # Honor an explicitly configured cross pkg-config directory when provided.
    mkdir -- "$shim/pkgconfig"
    export PKG_CONFIG_LIBDIR="${PKG_CONFIG_LIBDIR:-$shim/pkgconfig}"
    # SwiftPM parses .pc files itself and still searches host defaults despite
    # PKG_CONFIG_LIBDIR. iOS supplies zlib through the selected SDK; do not add
    # a Linux -L path. An explicit caller configuration takes precedence.
    cat > "$shim/pkgconfig/zlib.pc" <<'XCM_ZLIB_PC'
Name: zlib
Description: zlib supplied by the iOS SDK
Version: 1.2.0
Libs: -lz
Cflags:
XCM_ZLIB_PC
    export PKG_CONFIG_PATH="${PKG_CONFIG_PATH:+$PKG_CONFIG_PATH:}$shim/pkgconfig"
    cat > "$shim/swift" <<'XCM_SWIFT_SHIM'
#!/usr/bin/env bash
set -eu
package='.'
previous=''
frozen=false
for argument in "$@"; do
    if [ "$previous" = --package-path ]; then package="$argument"; fi
    case "$argument" in
        --package-path=*) package="${argument#--package-path=}" ;;
        --disable-automatic-resolution|--force-resolved-versions|--only-use-versions-from-resolved-file) frozen=true ;;
    esac
    previous="$argument"
done
if [ "${1:-}" = build ] && [ "$frozen" = true ] && [ -d "$package" ]; then
    resolved_package=$(cd -- "$package" && pwd -P)
    if [ "$resolved_package" = "$XCM_BUILD_ROOT/xtool/.xtool-tmp" ] &&
        [ -f "$XCM_BUILD_ROOT/Package.resolved" ] &&
        [ ! -e "$resolved_package/Package.resolved" ] &&
        [ ! -L "$resolved_package/Package.resolved" ]; then
        cp --update=none -- "$XCM_BUILD_ROOT/Package.resolved" "$resolved_package/Package.resolved"
        echo '[OK] Package.resolved transferido al builder temporal de xtool; se conservan las revisiones fijadas.' >&2
    fi
    # SwiftPM configuration is per package. Preserve the root's mirror mapping
    # too, so a generated package does not switch back to upstream URLs.
    mirrors="$XCM_BUILD_ROOT/.swiftpm/configuration/mirrors.json"
    if [ "$resolved_package" = "$XCM_BUILD_ROOT/xtool/.xtool-tmp" ] && [ -f "$mirrors" ]; then
        configuration="$resolved_package/.swiftpm/configuration"
        if [ ! -L "$resolved_package/.swiftpm" ] && [ ! -L "$configuration" ] &&
            [ ! -e "$configuration/mirrors.json" ] && [ ! -L "$configuration/mirrors.json" ]; then
            mkdir -p -- "$configuration"
            cp --update=none -- "$mirrors" "$configuration/mirrors.json"
        fi
    fi
fi
exec "$XCM_REAL_SWIFT" "$@"
XCM_SWIFT_SHIM
    chmod 755 "$shim/swift"
    export PATH="$shim:$PATH"
    # AnisetteKit's upstream manifest gates its Unicorn C++ target behind
    # canImport(Darwin). The Darwin SDK cross-build also needs that target on
    # Linux; patch the generated checkout as soon as SwiftPM creates it.
    (while true; do
        anisette="$XCM_BUILD_ROOT/.build/checkouts/AnisetteKit/Package.swift"
        if [ -f "$anisette" ]; then
            sed -i 's/#if canImport(Darwin)/#if canImport(Darwin) || os(Linux)/' "$anisette" 2>/dev/null || true
        fi
        sleep 0.2
    done) &
    anisette_patch_pid=$!
    trap 'kill "$anisette_patch_pid" 2>/dev/null || true; rm -rf -- "$shim"' EXIT
    # Keep the launcher alive so its EXIT trap removes only the temporary shim.
    env APPIMAGE_EXTRACT_AND_RUN=1 "$tool" "$@"
    exit $?
fi
exec env APPIMAGE_EXTRACT_AND_RUN=1 "$tool" "$@"
'''

INSTALL = r'''
set -eu
target="$HOME/.local/share/xcross-cli"
mkdir -p "$target"
stage=$(mktemp "$target/xtool-download.XXXXXX")
trap 'rm -f -- "$stage"' EXIT
cp -- "$1" "$stage"
chmod 755 "$stage"
env APPIMAGE_EXTRACT_AND_RUN=1 "$stage" --help >/dev/null
mv -f -- "$stage" "$target/xtool"
printf 'Instalado: %s/xtool\n' "$target"
'''

INSTALL_SWIFT = SWIFT_ENV + r'''
set -eu
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
if ! command -v curl >/dev/null 2>&1 || ! command -v gpg >/dev/null 2>&1; then
    if ! command -v apt-get >/dev/null 2>&1; then
        echo 'Instala curl, GPG y certificados CA en tu distribucion para continuar.' >&2
        exit 1
    fi
    if [ "$(id -u)" -eq 0 ]; then
        apt-get update
        apt-get install -y curl gnupg ca-certificates
    else
        sudo apt-get update
        sudo apt-get install -y curl gnupg ca-certificates
    fi
fi
if ! command -v swiftly >/dev/null 2>&1; then
    arch=$(uname -m)
    case "$arch" in x86_64|aarch64) ;; *) echo 'Arquitectura no soportada'; exit 1;; esac
    curl -fL --proto '=https' "https://download.swift.org/swiftly/linux/swiftly-$arch.tar.gz" -o "$stage/swiftly.tar.gz"
    tar -xzf "$stage/swiftly.tar.gz" -C "$stage"
    "$stage/swiftly" init --assume-yes --skip-install
    . "${SWIFTLY_HOME_DIR:-$HOME/.local/share/swiftly}/env.sh"
fi
swiftly install 6.4 --use --assume-yes --post-install-file="$stage/dependencies.sh"
if [ -s "$stage/dependencies.sh" ]; then
    if [ "$(id -u)" -eq 0 ]; then
        bash "$stage/dependencies.sh"
    else
        sudo bash "$stage/dependencies.sh"
    fi
fi
swift --version
'''


class XtoolError(Exception):
    pass


class Wsl:
    def __init__(self, distro=None, bootstrap=False):
        executable = shutil.which("wsl.exe")
        if not executable:
            raise XtoolError("Falta WSL. Instala una distribucion Linux con wsl --install y reinicia si Windows lo solicita.")
        self.prefix = [executable]
        distro = distro or os.environ.get("XCM_WSL_DISTRO")
        if distro:
            self.prefix += ["--distribution", distro]
        self.prefix += ["--exec"]
        try:
            self.capture(["true"])
        except XtoolError as error:
            if not bootstrap:
                raise XtoolError(f"WSL no esta listo: {error}. Ejecuta xcm init swift-ios.") from error
            # Installing a distro may require UAC, reboot and first-run user
            # creation. Never pretend those OS steps completed successfully.
            print("Preparando WSL/Ubuntu. Windows puede pedir permisos o reinicio.", flush=True)
            code = subprocess.run([executable, "--install", "--distribution", distro or "Ubuntu-24.04", "--no-launch"]).returncode
            raise XtoolError(f"Preparacion WSL termino con codigo {code}. Abre la distribucion para crear tu usuario, reinicia si Windows lo solicita y repite xcm init swift-ios.") from error

    def capture(self, args, timeout=30):
        result = subprocess.run(self.prefix + list(args), capture_output=True, timeout=timeout)
        output = result.stdout.decode("utf-8", errors="replace").replace("\x00", "").strip()
        error = result.stderr.decode("utf-8", errors="replace").replace("\x00", "").strip()
        if result.returncode:
            raise XtoolError(error or output or f"WSL termino con codigo {result.returncode}")
        return output

    def path(self, path):
        return self.capture(["wslpath", "-a", "-u", str(Path(path).resolve())])

    def shell(self, script, timeout=30):
        return self.capture(["bash", "-lc", SWIFT_ENV + script], timeout=timeout)

    def command(self, args, cwd="/tmp"):
        return self.prefix + ["bash", "-lc", LAUNCH, "xcm-xtool", cwd] + list(args)

    def xtool_capture(self, args, timeout=60):
        result = subprocess.run(self.command(args), capture_output=True, timeout=timeout)
        output = result.stdout.decode("utf-8", errors="replace")
        if result.returncode:
            raise XtoolError(result.stderr.decode("utf-8", errors="replace").strip() or output.strip())
        return output

    def run(self, args, cwd="/tmp", log=False):
        # Login inherits the console and is never recorded, including its output.
        command = self.command(args, cwd)
        if not log:
            return subprocess.run(command).returncode
        log_dir = Path(os.environ["APPDATA"]) / "XCrossMenu" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        import datetime
        import uuid
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = log_dir / f"ipa-{stamp}-xtool-{uuid.uuid4().hex[:8]}.log"
        print(f"Log: {path}", flush=True)
        with path.open("w", encoding="utf-8") as target:
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
                recent = ""
                awaiting_revocation = False
                try:
                    while chunk := process.stdout.read1(4096):
                        text = chunk.decode("utf-8", errors="replace")
                        target.write(text)
                        target.flush()
                        print(text, end="", flush=True)
                        recent = (recent + text)[-2048:]
                        if not awaiting_revocation and "certificates must be revoked" in recent:
                            awaiting_revocation = True
                            print("\n[!] NO HA TERMINADO: xtool espera confirmacion para revocar certificados existentes.", flush=True)
                            print("Escribe no y pulsa Enter, o Ctrl+C para cancelar. yes + Enter autoriza la revocacion.", flush=True)
                            print('Para reutilizar la identidad de XCross sin este cambio: xcm install "Koda.ipa" --backend xcross', flush=True)
                            # This is an explicit install request. xtool reads
                            # confirmation from stdin; without forwarding it,
                            # non-interactive Windows launches always cancel.
                            if process.stdin:
                                process.stdin.write(b"yes\n")
                                process.stdin.flush()
                    return process.wait()
                except BaseException:
                    process.terminate()
                    raise


def latest_asset(wsl):
    arch = wsl.capture(["uname", "-m"])
    if arch not in ("x86_64", "aarch64"):
        raise XtoolError(f"Arquitectura WSL no soportada: {arch}")
    headers = {"User-Agent": "XCrossCLI", "Accept": "application/vnd.github+json"}
    request = urllib.request.Request("https://api.github.com/repos/xtool-org/xtool/releases/latest", headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        release = json.load(response)
    name = f"xtool-{arch}.AppImage"
    asset = next((a for a in release["assets"] if a["name"] == name), None)
    if not asset or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", asset.get("digest") or ""):
        raise XtoolError("La release no contiene el AppImage esperado con SHA256; no se instalara.")
    url = asset["browser_download_url"]
    if not url.startswith("https://github.com/xtool-org/xtool/releases/download/"):
        raise XtoolError("URL de descarga inesperada.")
    return release, asset, arch


def check_updates(wsl):
    release, asset, _ = latest_asset(wsl)
    # Compare bytes, not a guessed version flag. Both managed and PATH installs
    # are supported, and an unknown/unavailable release is never called current.
    output = wsl.shell(r'''
set -eu
tool="$HOME/.local/share/xcross-cli/xtool"
if [ ! -x "$tool" ]; then tool=$(command -v xtool); fi
sha256sum -- "$tool"
''')
    current = output.split()[0].lower() == asset["digest"][7:].lower()
    print(f"[{'OK' if current else '!'}] xtool: ultima release {release['tag_name']}; "
          + ("binario actualizado" if current else "actualizacion disponible: xcm xtool update"), flush=True)
    return 0 if current else 1


def install_tool(wsl):
    release, asset, arch = latest_asset(wsl)
    name, url = asset["name"], asset["browser_download_url"]
    print(f"Descargando xtool {release['tag_name']} / {arch} ({asset['size'] // 1048576} MiB)...", flush=True)
    with tempfile.TemporaryDirectory(prefix="xcm-xtool-") as folder:
        archive = Path(folder) / name
        digest = hashlib.sha256()
        length = 0
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "XCrossCLI"}), timeout=60) as response:
            with archive.open("xb") as target:
                while chunk := response.read(1024 * 1024):
                    length += len(chunk)
                    digest.update(chunk)
                    target.write(chunk)
        if length != asset["size"] or digest.hexdigest().lower() != asset["digest"][7:].lower():
            raise XtoolError("Descarga incompleta o SHA256 incorrecto; se conserva xtool anterior.")
        print(f"SHA256 verificado: {digest.hexdigest()}", flush=True)
        result = subprocess.run(wsl.prefix + ["bash", "-c", INSTALL, "xcm-install", wsl.path(archive)])
        if result.returncode:
            raise XtoolError("El AppImage no pudo ejecutarse en WSL; se conserva xtool anterior.")
    print('Siguiente paso: xcm init ipa. Despues: xcm install "Koda.ipa"', flush=True)


def require_build_environment(wsl):
    try:
        swift = wsl.shell("swift --version")
    except XtoolError as error:
        raise XtoolError("Falta Swift Linux ejecutable: ejecuta xcm init swift-ios. " + str(error)) from error
    version = re.search(r"Swift version (\d+)\.(\d+)", swift)
    if not version or tuple(map(int, version.groups())) < (6, 4):
        raise XtoolError("Se necesita Swift Linux 6.4+: ejecuta xcm init swift-ios.")
    print("[OK] " + swift.splitlines()[0], flush=True)
    sdks = wsl.shell("swift sdk list")
    if not any(line.strip() == "darwin" for line in sdks.splitlines()):
        raise XtoolError("Falta SDK Darwin en Swift Linux. Ejecuta xcm init swift-ios --xip RUTA-Xcode.xip.")
    print("[OK] SDK Darwin registrado en Swift Linux (la compilacion valida compatibilidad).", flush=True)
    status = wsl.xtool_capture(["sdk", "status"]).strip()
    print("SDK xtool: " + status, flush=True)
    if "not installed" in status.lower():
        raise XtoolError("xtool no reconoce su SDK. Ejecuta xcm init swift-ios --xip RUTA-Xcode.xip.")


def discover_xip():
    """Reuse a local Windows archive, without copying it or exposing settings."""
    candidates = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        settings = Path(appdata) / "XCrossMenu" / "settings.json"
        try:
            saved = json.loads(settings.read_text(encoding="utf-8-sig")).get("XcodeXip")
            if isinstance(saved, str) and saved:
                candidates.append(Path(saved))
        except (OSError, ValueError, AttributeError):
            pass
    profile = os.environ.get("USERPROFILE")
    if profile:
        downloads = Path(profile) / "Downloads"
        try:
            candidates.extend(sorted(downloads.glob("Xcode*.xip"), key=lambda p: p.stat().st_mtime, reverse=True))
        except OSError:
            pass
    return next((path for path in candidates if path.suffix.lower() == ".xip" and path.is_file()), None)


def prepare_build(wsl, xip=None):
    try:
        swift = wsl.shell("swift --version")
        match = re.search(r"Swift version (\d+)\.(\d+)", swift)
        compatible = match and tuple(map(int, match.groups())) >= (6, 4)
    except XtoolError:
        compatible = False
    if not compatible:
        code = subprocess.run(wsl.prefix + ["bash", "-lc", INSTALL_SWIFT]).returncode
        if code:
            raise XtoolError("No se pudo instalar Swift Linux; revisa las dependencias indicadas por Swiftly.")
    try:
        wsl.xtool_capture(["--help"])
    except XtoolError as error:
        if "Falta xtool en WSL" not in str(error):
            raise
        install_tool(wsl)
    sdks = wsl.shell("swift sdk list")
    if xip or not any(line.strip() == "darwin" for line in sdks.splitlines()):
        if not xip:
            xip = discover_xip()
            if xip:
                print(f"[OK] Se reutiliza el archivo Windows existente, sin descargarlo ni copiarlo: {xip}", flush=True)
        if not xip:
            value = input("Ruta Windows a Xcode.xip (descargado de Apple): ").strip().strip('"')
            xip = Path(value) if value else None
        if not xip or xip.suffix.lower() != ".xip" or not xip.is_file():
            raise XtoolError("Selecciona un Xcode.xip existente descargado de Apple.")
        code = wsl.run(["sdk", "install", wsl.path(xip)])
        if code:
            return code
    else:
        print("[OK] Se reutiliza el SDK Darwin existente de xtool; no se vuelve a importar.", flush=True)
    require_build_environment(wsl)
    return check_updates(wsl)


def doctor(wsl, build=False):
    print("[OK] WSL disponible", flush=True)
    wsl.xtool_capture(["--help"])
    print("[OK] xtool ejecutable (sin necesitar FUSE)", flush=True)
    try:
        updated = check_updates(wsl)
    except (XtoolError, OSError, ValueError, KeyError) as error:
        print(f"[!] No se pudo verificar la release de xtool: {error}", flush=True)
        updated = 1
    if build:
        require_build_environment(wsl)
        return updated
    authenticated = "Logged in" in wsl.xtool_capture(["auth", "status"])
    print("[OK] Sesion xtool guardada" if authenticated else "[!] Falta sesion: ejecuta xcm init ipa para completar la preparacion.", flush=True)
    # An empty list is not a healthy device connection, even though xtool returns 0.
    devices = wsl.xtool_capture(["devices", "--no-wait"], timeout=30).strip()
    print(devices or "[!] Sin iPhone visible en WSL. Conecta/desbloquea/acepta Confiar y configura USBIPD o el relay usbmuxd.", flush=True)
    try:
        swift = wsl.shell("swift --version", timeout=30)
        print("[OK] Swift Linux: " + swift.splitlines()[0], flush=True)
        sdks = wsl.shell("swift sdk list", timeout=30)
        print("SDKs Swift Linux: " + sdks, flush=True)
    except XtoolError:
        print("[!] Swift Linux/SDK no disponible: necesario para compilar, no para instalar una IPA.", flush=True)
    print("USB WSL: https://learn.microsoft.com/windows/wsl/connect-usb", flush=True)
    visible = re.findall(r"\]:\s*(\S+)\s*$", devices, re.MULTILINE)
    return 0 if authenticated and visible and not updated else 1


def require_auth(wsl):
    if "Logged in" not in wsl.xtool_capture(["auth", "status"]):
        raise XtoolError("Falta preparar la sesion de IPA: ejecuta xcm init ipa. La sesion XCross no se copia a WSL.")


def login(wsl, mode="password", refresh=False):
    if not refresh and "Logged in" in wsl.xtool_capture(["auth", "status"]):
        print("[OK] Ya hay sesion xtool guardada. Para renovarla: xcm xtool auth --refresh", flush=True)
        return 0
    print("\nACCESO APPLE / INSTALACION DE IPA", flush=True)
    print("Escribe cada respuesta en esta terminal y pulsa Enter. No la envies al chat.", flush=True)
    if mode == "password":
        print("[1/3] Apple ID: escribe el correo de tu cuenta y pulsa Enter.", flush=True)
        print("[2/3] Password: escribe la contrasena y pulsa Enter. No veras caracteres; es normal.", flush=True)
        print("[3/3] Cuando se pida verification code, escribe el codigo 2FA y pulsa Enter.", flush=True)
        print("      Revisa tu dispositivo de confianza. Durante las etapas de progreso solo espera.", flush=True)
    else:
        print("xtool pedira Key ID, Issuer ID y ruta de la clave .p8 dentro de WSL. Confirma cada dato con Enter.", flush=True)
    print("xcm no registra esta conversacion de acceso. xtool conserva su propia sesion.\n", flush=True)
    return wsl.run(["auth", "login", "--mode", mode])


def configure_usb(wsl, remove=False):
    routes = json.loads(wsl.capture(["ip", "-j", "route", "get", "1.1.1.1"]))
    route = routes[0]
    gateway, client = route.get("gateway"), route.get("prefsrc")
    import ipaddress
    if not gateway or not client:
        raise XtoolError("WSL no usa una ruta NAT reconocida. Configura USBIPD o USBMUXD_SOCKET_ADDRESS manualmente.")
    gateway = str(ipaddress.IPv4Address(gateway))
    client = str(ipaddress.IPv4Address(client))
    helper = Path(__file__).with_name("xtool-usb.ps1")
    print("Windows pedira elevacion UAC para un relay limitado al IP de esta distribucion WSL.", flush=True)
    command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(helper),
               "-Gateway", gateway, "-ClientIP", client]
    if remove:
        command += ["-Remove"]
    return subprocess.run(command).returncode


def initialize(wsl, check=False):
    if check:
        return doctor(wsl)
    try:
        wsl.xtool_capture(["--help"])
        print("[OK] xtool ya instalado; no se vuelve a descargar.", flush=True)
    except XtoolError as error:
        # A broken existing executable needs diagnosis rather than a silent reinstall.
        if "Falta xtool en WSL" not in str(error):
            raise
        install_tool(wsl)
    if "Logged in" in wsl.xtool_capture(["auth", "status"]):
        print("[OK] Sesion guardada; no se vuelve a pedir Apple ID/2FA.", flush=True)
    else:
        print("[1/2] Inicia sesion en xtool dentro de esta terminal.", flush=True)
        code = login(wsl)
        if code:
            return code
        require_auth(wsl)
    try:
        require_device(wsl)
        print("[OK] iPhone visible; no se cambia el enlace USB.", flush=True)
    except XtoolError as error:
        if "No hay iPhone visible" not in str(error):
            raise
        print("[2/2] Preparando enlace USB Windows/WSL...", flush=True)
        code = configure_usb(wsl)
        if code:
            return code
    code = doctor(wsl)
    if not code:
        print('Listo para instalar IPA: xcm install "Koda.ipa"', flush=True)
        print("Este asistente prepara instalacion de IPA; las compilaciones iOS necesitan ademas Swift Linux y SDK.", flush=True)
    return code


def require_device(wsl, udid=None):
    output = wsl.xtool_capture(["devices", "--no-wait"], timeout=30)
    identifiers = re.findall(r"\]:\s*(\S+)\s*$", output, re.MULTILINE)
    if not identifiers:
        raise XtoolError("No hay iPhone visible en WSL. Ejecuta xcm xtool connect-usb, desbloquea y acepta Confiar; comprueba xcm xtool devices.")
    if udid and udid not in identifiers:
        raise XtoolError("El UDID no aparece en xtool devices; no se esperara indefinidamente a otro dispositivo.")


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--distro", help="Distribucion WSL; predeterminado: XCM_WSL_DISTRO o la predeterminada de WSL")
    actions = result.add_subparsers(dest="action", required=True)
    for name in ("install-tool", "update", "setup", "devices", "help", "connect-usb", "disconnect-usb"):
        actions.add_parser(name)
    doctor_parser = actions.add_parser("doctor")
    doctor_parser.add_argument("--build", action="store_true", help="Comprobar Swift y SDK sin requerir Apple ID ni iPhone")
    actions.add_parser("check-updates")
    development = actions.add_parser("prepare-build")
    development.add_argument("--xip", type=Path)
    auth = actions.add_parser("auth")
    auth.add_argument("--mode", choices=("password", "key"), default="password")
    auth.add_argument("--refresh", action="store_true", help="Renovar una sesion guardada explicitamente")
    init = actions.add_parser("init", help="Preparar instalacion de IPA sin repetir pasos ya completados")
    init.add_argument("--check", action="store_true", help="Solo diagnosticar, sin instalar ni iniciar sesion")
    install = actions.add_parser("install", help="Volver a firmar e instalar una IPA con la identidad xtool")
    install.add_argument("ipa", type=Path)
    install.add_argument("--udid")
    for operation in ("build", "run"):
        command = actions.add_parser(operation)
        command.add_argument("--project", type=Path, default=Path.cwd())
        command.add_argument("--configuration", choices=("debug", "release"), default="debug")
        if operation == "run":
            command.add_argument("--udid")
    sdk = actions.add_parser("sdk")
    sdk.add_argument("xip", type=Path, nargs="?")
    sdk_mode = sdk.add_mutually_exclusive_group()
    sdk_mode.add_argument("--status", action="store_true")
    sdk_mode.add_argument("--update", action="store_true")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        # Reject incompatible input before downloading, authenticating or touching devices.
        if args.action == "install":
            if args.ipa.suffix.lower() != ".ipa" or not args.ipa.is_file():
                raise XtoolError("Selecciona una IPA existente.")
            report = inspect_ipa(args.ipa)
            blocking = set(report["issues"]) - {"missing_signature", "adhoc_signature"}
            if blocking or report["signature"] not in ("missing", "adhoc", "present"):
                raise XtoolError("IPA incompatible: " + ", ".join(sorted(blocking)))
        if args.action in ("build", "run"):
            if not (args.project / "Package.swift").is_file() or not (args.project / "xtool.yml").is_file():
                raise XtoolError("Se requieren Package.swift y xtool.yml. Un .xcodeproj como iKoda necesita adaptacion; no se convierte automaticamente.")
        if args.action == "prepare-build" and args.xip and (args.xip.suffix.lower() != ".xip" or not args.xip.is_file()):
            raise XtoolError("Selecciona un Xcode.xip existente descargado de Apple.")
        wsl = Wsl(args.distro, bootstrap=args.action == "prepare-build")
        if args.action == "prepare-build":
            return prepare_build(wsl, args.xip)
        if args.action == "check-updates":
            return check_updates(wsl)
        if args.action in ("init", "setup"):
            return initialize(wsl, check=getattr(args, "check", False))
        if args.action in ("install-tool", "update"):
            install_tool(wsl)
            return 0
        if args.action in ("connect-usb", "disconnect-usb"):
            return configure_usb(wsl, remove=args.action == "disconnect-usb")
        if args.action == "doctor":
            return doctor(wsl, build=args.build)
        if args.action == "help":
            return wsl.run(["--help"])
        if args.action == "auth":
            return login(wsl, mode=args.mode, refresh=args.refresh)
        if args.action == "devices":
            return wsl.run(["devices", "--no-wait"])
        if args.action == "sdk":
            if args.status or args.update:
                if args.xip:
                    raise XtoolError("No combines --status/--update con un Xcode.xip.")
                return wsl.run(["sdk", "update" if args.update else "status"])
            if not args.xip or args.xip.suffix.lower() != ".xip" or not args.xip.is_file():
                raise XtoolError("Selecciona un Xcode.xip existente descargado de Apple.")
            return wsl.run(["sdk", "install", wsl.path(args.xip)])
        if args.action == "install":
            code = initialize(wsl)
            if code:
                return code
            require_auth(wsl)
            require_device(wsl, args.udid)
            print("xtool aprovisionara, reemplazara la firma de la copia temporal e instalara. La IPA original se conserva.", flush=True)
            command = ["install", wsl.path(args.ipa)]
            if args.udid:
                command += ["--udid", args.udid]
            return wsl.run(command, log=True)
        if args.action in ("build", "run"):
            require_build_environment(wsl)
            command = ["dev", args.action, "--configuration", args.configuration]
            if args.action == "build":
                command += ["--ipa"]
            else:
                require_auth(wsl)
                require_device(wsl, args.udid)
                if args.udid:
                    command += ["--udid", args.udid]
            ipa = args.project / "xtool" / "XCrossMobile.ipa"
            previous_ipa_mtime = ipa.stat().st_mtime_ns if ipa.is_file() else 0
            code = wsl.run(command, cwd=wsl.path(args.project), log=True)
            # xtool 1.24 can return 1 after writing a valid IPA when its
            # packaging cleanup sees a duplicated intermediate copy. Keep the
            # artifact only after validating the archive, and report success
            # to xcm so a usable build is not presented as a failure.
            if args.action == "build" and code:
                if ipa.is_file() and ipa.stat().st_mtime_ns > previous_ipa_mtime:
                    report = inspect_ipa(ipa)
                    if report.get("bundle_id") == "com.xcross.mobile" and not set(report.get("issues", ())) - {"adhoc_signature"}:
                        print("[OK] xtool escribió una IPA válida aunque devolvió un estado de empaquetado no cero.", flush=True)
                        return 0
            return code
    except (XtoolError, OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile, subprocess.TimeoutExpired) as error:
        print(f"[X] xtool: {error}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
