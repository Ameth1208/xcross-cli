#!/usr/bin/env python3
"""XCross Mobile USB bootstrap. Signing remains owned by XCross CLI / xtool.

No Apple password, certificate or pairing record is sent to a third-party server.
Device authentication and Apple authentication run in their existing tools.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import zipfile
from xml.parsers.expat import ExpatError


MOBILE_BUNDLE_ID = "com.xcross.mobile"
BOOTSTRAP_FILE = "XCrossBootstrap-pairing.plist"
INTEGRATION_MARKER = "XCM_MOBILE_INTEGRATION_VERSION = '1'"
MAX_UNPACKED_BYTES = 8 * 1024**3
MAX_PAIRING_BYTES = 2 * 1024**2
LOCKDOWN_KEYS = {
    "WiFiMACAddress", "SystemBUID", "RootPrivateKey", "HostPrivateKey", "HostID",
    "RootCertificate", "UDID", "EscrowBag", "HostCertificate", "DeviceCertificate",
}
REMOTE_KEYS = {"private_key", "public_key", "identifier"}


class MobileError(Exception):
    """An actionable error whose message contains no signing secrets."""


def run_checked(command, *, capture=False, timeout=None, private=False):
    """Never interpolate untrusted filenames into a shell command."""
    try:
        result = subprocess.run(
            [str(part) for part in command], check=False,
            capture_output=capture or private, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, shell=False,
            env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"),
        )
    except FileNotFoundError as error:
        raise MobileError(f"No se encuentra la herramienta: {Path(command[0]).name}") from error
    except subprocess.TimeoutExpired as error:
        raise MobileError("La herramienta no respondio a tiempo. Desbloquea el iPhone y vuelve a intentarlo.") from error
    if result.returncode:
        # Captured output can include device/account data. Do not persist it or
        # echo it here; an interactive sign/install command already shows errors.
        raise MobileError(
            f"{Path(command[0]).name} fallo (codigo {result.returncode}). "
            "Revisa la conexion USB, Confiar y la salida de la herramienta."
        )
    return result.stdout if capture else None


def json_output(text):
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError) as error:
        raise MobileError("La herramienta no devolvio JSON valido; actualiza pymobiledevice3 y ejecuta doctor.") from error


def pairing_payload(data: bytes, device: dict, *, require_remote_device=False) -> tuple[bytes, str]:
    """Validate against the pinned Minimuxer pairing-file schema."""
    if len(data) > MAX_PAIRING_BYTES:
        raise MobileError("El archivo de emparejamiento supera 2 MiB.")
    try:
        record = plistlib.loads(data)
    except (ValueError, TypeError, plistlib.InvalidFileException, ExpatError) as error:
        raise MobileError("El emparejamiento debe ser un plist valido, no JSON ni texto copiado.") from error
    if not isinstance(record, dict):
        raise MobileError("El plist de emparejamiento no contiene un diccionario.")
    # pymobiledevice3's device-initiated pair-host writes host_identifier.
    # Minimuxer names the SAME host identity identifier. Keep every original
    # field and add the explicit equivalent; never invent an identity or key.
    if "host_identifier" in record and {"private_key", "public_key"} <= record.keys():
        if "identifier" in record and record["identifier"] != record["host_identifier"]:
            raise MobileError("Remote Pairing contiene dos identidades de host diferentes.")
        record["identifier"] = record["host_identifier"]
    is_remote = REMOTE_KEYS <= record.keys()
    looks_lockdown = {"HostID", "SystemBUID"} <= record.keys()
    if is_remote and looks_lockdown:
        raise MobileError("El archivo mezcla Remote Pairing y Lockdown; exporta un unico protocolo.")
    if is_remote:
        peer = record.get("peer_udid")
        if (peer is not None or require_remote_device) and peer != device["UniqueDeviceID"]:
            raise MobileError("Remote Pairing no corresponde al iPhone USB seleccionado; no se enviara.")
        if not isinstance(record["identifier"], str) or not record["identifier"].strip():
            raise MobileError("Remote Pairing no contiene un identificador valido.")
        if any(not isinstance(record[key], bytes) or not record[key] for key in ("private_key", "public_key")):
            raise MobileError("Remote Pairing no contiene claves binarias validas.")
        mode = "remote"
    elif looks_lockdown:
        udid = device["UniqueDeviceID"]
        if record.get("UDID") not in (None, "", udid):
            raise MobileError("El emparejamiento pertenece a otro iPhone; no se enviara.")
        record["UDID"] = udid
        if not record.get("WiFiMACAddress") and device.get("WiFiAddress"):
            record["WiFiMACAddress"] = device["WiFiAddress"]
        missing = sorted(LOCKDOWN_KEYS - record.keys())
        if missing:
            raise MobileError("Emparejamiento Lockdown incompleto. Faltan: " + ", ".join(missing))
        for key in ("RootPrivateKey", "HostPrivateKey", "RootCertificate", "HostCertificate", "DeviceCertificate", "EscrowBag"):
            if not isinstance(record[key], bytes) or not record[key]:
                raise MobileError(f"Emparejamiento Lockdown invalido: {key}.")
        for key in ("WiFiMACAddress", "SystemBUID", "HostID", "UDID"):
            if not isinstance(record[key], str) or not record[key].strip():
                raise MobileError(f"Emparejamiento Lockdown invalido: {key}.")
        mode = "lockdown"
    else:
        raise MobileError("No es un emparejamiento compatible de Lockdown o Remote Pairing.")
    return plistlib.dumps(record, fmt=plistlib.FMT_XML, sort_keys=True), mode


def resolved_pairing_mode(requested: str, product_version: str) -> str:
    if requested != "auto":
        return requested
    match = re.match(r"^(\d+)", str(product_version or ""))
    if not match:
        raise MobileError("No se pudo determinar la version de iOS; selecciona --pairing-mode remote o lockdown.")
    return "remote" if int(match.group(1)) >= 27 else "lockdown"


def remote_record_path(lines: list[str]) -> Path:
    """Read only the path explicitly returned by the official CLI."""
    found = []
    for line in lines:
        plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line).strip()
        prefix = "Pairing record written to "
        if plain.startswith(prefix):
            found.append(Path(plain[len(prefix):]))
    if len(found) != 1 or not found[0].is_absolute():
        raise MobileError("No se recibio una unica ruta de emparejamiento de pymobiledevice3. Revisa su salida y usa repair --pairing-file con el archivo exacto.")
    return found[0]


def validate_ipa(path: Path) -> tuple[str, dict]:
    """Inspect ZIP structure without extracting it, including Windows aliases."""
    if path.suffix.lower() != ".ipa" or not path.is_file():
        raise MobileError("Selecciona una IPA existente.")
    total = 0
    seen = set()
    main_plists = []
    try:
        with zipfile.ZipFile(path) as archive:
            for entry in archive.infolist():
                total += entry.file_size
                if total > MAX_UNPACKED_BYTES:
                    raise MobileError("La IPA supera 8 GiB descomprimida.")
                name = entry.filename
                parts = PurePosixPath(name).parts
                if (not parts or name.startswith("/") or "\\" in name or "\x00" in name
                        or ".." in parts or any(":" in part for part in parts)
                        or any(part.rstrip(" .") != part for part in parts)):
                    raise MobileError("La IPA contiene una ruta insegura.")
                normalized = "/".join(parts).casefold()
                if normalized in seen:
                    raise MobileError("La IPA contiene nombres duplicados o ambiguos para Windows.")
                seen.add(normalized)
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise MobileError("La IPA contiene enlaces o archivos especiales.")
                if entry.flag_bits & 1:
                    raise MobileError("La IPA contiene archivos ZIP cifrados.")
                if len(parts) == 3 and parts[0] == "Payload" and parts[1].endswith(".app") and parts[2] == "Info.plist":
                    main_plists.append(name)
            if len(main_plists) != 1:
                raise MobileError("Se esperaba exactamente una aplicacion en Payload.")
            info_entry = archive.getinfo(main_plists[0])
            if info_entry.file_size > MAX_PAIRING_BYTES:
                raise MobileError("Info.plist es demasiado grande.")
            info = plistlib.loads(archive.read(main_plists[0]))
            if not isinstance(info, dict) or not isinstance(info.get("CFBundleIdentifier"), str):
                raise MobileError("Info.plist no tiene un identificador valido.")
            identifier = info["CFBundleIdentifier"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", identifier):
                raise MobileError("Identificador de aplicacion invalido.")
            executable = info.get("CFBundleExecutable")
            if not isinstance(executable, str) or not executable or "/" in executable or "\\" in executable:
                raise MobileError("Info.plist no tiene un ejecutable valido.")
            executable_path = str(PurePosixPath(main_plists[0]).parent / executable)
            if executable_path not in archive.namelist():
                raise MobileError("Falta el ejecutable de la aplicacion.")
            return main_plists[0], info
    except (zipfile.BadZipFile, KeyError, ValueError, plistlib.InvalidFileException, ExpatError) as error:
        raise MobileError("La IPA esta danada o su Info.plist no es valido.") from error


def prepare_mobile_ipa(source: Path, output: Path, udid: str) -> dict:
    main_plist, original = validate_ipa(source)
    if original["CFBundleIdentifier"] != MOBILE_BUNDLE_ID:
        raise MobileError("setup requiere la IPA de este proyecto (com.xcross.mobile). Usa install para otra app.")
    info = dict(original)
    # Retained as bootstrap metadata; current engine obtains UDID from its
    # authenticated device connection. This is not a device-validation bypass.
    info["ALTDeviceID"] = udid
    info["XCrossBootstrapVersion"] = 1
    with zipfile.ZipFile(source) as incoming, zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED) as outgoing:
        for entry in incoming.infolist():
            if entry.filename == main_plist:
                outgoing.writestr(entry, plistlib.dumps(info, fmt=plistlib.FMT_XML))
            else:
                with incoming.open(entry) as src, outgoing.open(entry, "w") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
    return info


def signing_identity_matches(identifier: str, original: str) -> bool:
    """Recognize desktop prefixes and the mobile engine's Apple team suffix.

    xtool/XCross prepend a signing-identity component. The mobile provisioning
    engine can append a ten-character team identifier. An arbitrary extension
    suffix (such as .AltWidget) must not match the manager itself.
    """
    if not isinstance(identifier, str):
        return False
    candidates = [identifier]
    stem, separator, tail = identifier.rpartition(".")
    if separator and re.fullmatch(r"[A-Z0-9]{10}", tail):
        candidates.append(stem)
    return any(
        candidate == original or candidate.endswith("." + original) or candidate.endswith("-" + original)
        for candidate in candidates
    )


def installed_identity(apps: dict, expected: dict) -> str:
    """Verify a recognized identity and exact build, refusing ambiguity."""
    if not isinstance(apps, dict):
        raise MobileError("No se pudo interpretar la lista de apps del iPhone.")
    original = expected["CFBundleIdentifier"]
    matches = []
    for key, info in apps.items():
        if not isinstance(info, dict):
            continue
        identifier = info.get("CFBundleIdentifier", key)
        if not isinstance(identifier, str):
            continue
        if not signing_identity_matches(identifier, original):
            continue
        if str(info.get("CFBundleVersion", "")) != str(expected.get("CFBundleVersion", "")):
            continue
        if info.get("CFBundleExecutable") and info["CFBundleExecutable"] != expected["CFBundleExecutable"]:
            continue
        matches.append(identifier)
    if len(matches) != 1:
        raise MobileError("No se pudo verificar una unica instalacion con el identificador y build esperados. No se enviara el emparejamiento.")
    return matches[0]


@contextlib.contextmanager
def private_directory():
    """Pairing keys exist only in a user-restricted temporary directory."""
    with tempfile.TemporaryDirectory(prefix="xcm-mobile-") as name:
        path = Path(name)
        if os.name == "nt":
            identity = run_checked(["whoami.exe", "/user", "/fo", "csv", "/nh"], capture=True, timeout=10)
            rows = list(csv.reader(io.StringIO(identity)))
            sid = rows[-1][-1] if rows and rows[-1] else ""
            if not re.fullmatch(r"S-\d+(?:-\d+)+", sid):
                raise MobileError("No se pudo proteger la carpeta temporal del usuario.")
            run_checked(["icacls.exe", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"], private=True, timeout=10)
        else:
            path.chmod(0o700)
        yield path


class Workflow:
    def __init__(self, args):
        self.args = args
        explicit = Path(args.xcm_script).resolve() if args.xcm_script else None
        local = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "XCrossCLI" / "windows-cli.ps1"
        nearby = Path(__file__).resolve().with_name("windows-cli.ps1")
        found = shutil.which("xcm")
        candidates = [explicit, nearby, local]
        if found:
            candidates.append(Path(found).resolve().with_name("windows-cli.ps1"))
        self.xcm_script = next((path for path in candidates if path is not None and path.is_file()), None)
        self.pymd = [shutil.which("pymobiledevice3")] if shutil.which("pymobiledevice3") else [sys.executable, "-m", "pymobiledevice3"]
        self.udid = args.udid

    def require_xcm(self):
        if self.xcm_script is None:
            raise MobileError("No encuentro XCross CLI. Instala xcm v1.5.4 y ejecuta integration/install-xcm-mobile.ps1.")
        if os.name != "nt":
            raise MobileError("La integracion USB de XCross CLI se ejecuta en Windows. Las pruebas del codigo funcionan en otras plataformas.")
        if self.args.backend == "xcross" and INTEGRATION_MARKER not in self.xcm_script.read_text(encoding="utf-8-sig"):
            raise MobileError("Falta la integracion explicita --resign. Ejecuta integration/install-xcm-mobile.ps1 antes de setup.")

    def xcm(self, *arguments, capture=False):
        self.require_xcm()
        command = ["powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", self.xcm_script, *arguments]
        return run_checked(command, capture=capture)

    def pmd(self, *arguments, capture=False, private=False, timeout=60):
        return run_checked([*self.pymd, *arguments], capture=capture, private=private, timeout=timeout)

    def detect(self):
        devices = json_output(self.pmd("usbmux", "list", capture=True, timeout=30))
        if not isinstance(devices, list):
            raise MobileError("La lista USB no tiene el formato esperado.")
        devices = [device for device in devices if isinstance(device, dict) and device.get("ConnectionType") == "USB"]
        if self.udid:
            devices = [device for device in devices if self.udid in (device.get("Identifier"), device.get("UniqueDeviceID"))]
        if len(devices) != 1:
            raise MobileError("Conecta un unico iPhone desbloqueado por USB, acepta Confiar, o selecciona --udid.")
        self.udid = devices[0].get("UniqueDeviceID") or devices[0].get("Identifier")
        if not isinstance(self.udid, str) or not re.fullmatch(r"[A-Za-z0-9-]{8,80}", self.udid):
            raise MobileError("No se pudo obtener el identificador del iPhone.")
        info = json_output(self.pmd("lockdown", "info", "--udid", self.udid, capture=True))
        if not isinstance(info, dict) or info.get("UniqueDeviceID") != self.udid:
            raise MobileError("La respuesta del iPhone no coincide con el dispositivo seleccionado.")
        print(f"[OK] iPhone conectado; iOS {info.get('ProductVersion', 'desconocido')}.")
        return info

    def check_transfer_commands(self):
        for action in ("push", "pull"):
            help_text = self.pmd("apps", action, "--help", capture=True, timeout=30)
            if "--documents" not in help_text:
                raise MobileError("Esta version de pymobiledevice3 no admite apps push/pull --documents. Actualizala y repite doctor.")

    def create_remote_pairing(self, device: dict) -> bytes:
        # Use the installed tool's own interpreter/dependencies. An unrelated
        # `py -3` environment may not have the same pymobiledevice3 installation.
        help_text = self.pmd("remote", "pair-host", "--help", capture=True, timeout=30)
        if "--name" not in help_text or "--timeout" not in help_text:
            raise MobileError("Tu pymobiledevice3 no tiene remote pair-host compatible. Actualizalo y repite setup.")
        timeout = self.args.pair_timeout
        print("[INFO] iOS 27+: se creara Remote Pairing para este iPhone.", flush=True)
        print("1. Activa Modo de desarrollador y conecta PC/iPhone a la misma red Wi-Fi.", flush=True)
        print("2. En el iPhone: Ajustes > Desarrollador > Macs enlazados (Paired Macs).", flush=True)
        print("3. Elige XCross Mobile en Otros dispositivos e introduce el PIN que aparecera aqui.", flush=True)
        print("Si no aparece un PIN en un nuevo intento, elimina la entrada anterior XCross Mobile en esa pantalla y repite.", flush=True)
        command = [*self.pymd, "remote", "pair-host", "--name", "XCross Mobile", "--timeout", str(timeout)]
        lines = []
        expired = threading.Event()
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              encoding="utf-8", errors="replace", shell=False, bufsize=1,
                              env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")) as process:
            def stop_if_stalled():
                expired.set()
                if process.poll() is None:
                    process.kill()
            timer = threading.Timer(timeout + 20, stop_if_stalled)
            timer.daemon = True
            timer.start()
            try:
                for line in process.stdout:
                    # This is the official one-time device PIN and pairing
                    # progress, never Apple login or private key material.
                    print(line, end="", flush=True)
                    lines.append(line)
                code = process.wait()
            except BaseException:
                if process.poll() is None:
                    process.kill()
                process.wait()
                raise
            finally:
                timer.cancel()
        if expired.is_set() or code:
            raise MobileError("Remote Pairing no termino. Abre Paired Macs en el iPhone, verifica la red y repite; no se cambiara a Lockdown automaticamente.")
        path = remote_record_path(lines)
        if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_PAIRING_BYTES:
            raise MobileError("La ruta devuelta no es un archivo de emparejamiento regular valido.")
        data = path.read_bytes()
        # Bind the returned record to our live USB selection before any transfer.
        normalized, mode = pairing_payload(data, device, require_remote_device=True)
        if mode != "remote":
            raise MobileError("La herramienta no devolvio un emparejamiento remoto.")
        return normalized

    def export_pairing(self, folder: Path, device: dict):
        source = self.args.pairing_file
        if source:
            source = Path(source).resolve()
            if not source.is_file() or source.stat().st_size > MAX_PAIRING_BYTES:
                raise MobileError("Selecciona un archivo de emparejamiento existente menor de 2 MiB.")
            data = source.read_bytes()
        elif resolved_pairing_mode(self.args.pairing_mode, device.get("ProductVersion", "")) == "remote":
            data = self.create_remote_pairing(device)
        else:
            exported = folder / "host-pairing.plist"
            self.pmd("lockdown", "save-pair-record", "--udid", self.udid, str(exported), private=True)
            if not exported.is_file():
                raise MobileError("pymobiledevice3 no exporto el emparejamiento. Desbloquea y acepta Confiar.")
            data = exported.read_bytes()
        content, mode = pairing_payload(data, device)
        if source and self.args.pairing_mode != "auto" and mode != self.args.pairing_mode:
            raise MobileError("El archivo no coincide con --pairing-mode; elige su protocolo o usa auto.")
        path = folder / BOOTSTRAP_FILE
        path.write_bytes(content)
        if os.name != "nt":
            path.chmod(0o600)
        if mode == "lockdown":
            # The phone must accept wireless lockdown connections for the
            # local VPN transport. Both writes use the explicitly chosen device.
            self.pmd("lockdown", "set", "--udid", self.udid, "True", "com.apple.mobile.wireless_lockdown", "EnableWifiConnections", private=True)
            self.pmd("lockdown", "set", "--udid", self.udid, repr(self.udid), "com.apple.mobile.wireless_lockdown", "WirelessBuddyID", private=True)
            print("[INFO] Emparejamiento Lockdown preparado. Su compatibilidad local debe comprobarse en el iPhone.")
        else:
            print("[INFO] Remote Pairing validado para la transferencia.")
        return path

    def installed_apps(self):
        return json_output(self.pmd("apps", "list", "--udid", self.udid, capture=True, timeout=60))

    def transfer_pairing(self, path: Path, bundle_id: str, folder: Path):
        remote = "/Documents/" + BOOTSTRAP_FILE
        # A previous interrupted setup can leave the destination behind.
        # Remove it first so AFC does not return the misleading "already exists" error.
        try:
            self.pmd("apps", "rm", "--udid", self.udid, "--documents", bundle_id, remote, private=True, timeout=30)
        except MobileError:
            pass
        self.pmd("apps", "push", "--udid", self.udid, "--documents", bundle_id, str(path), remote, private=True, timeout=90)
        received = folder / "pairing-readback.plist"
        self.pmd("apps", "pull", "--udid", self.udid, "--documents", bundle_id, remote, str(received), private=True, timeout=90)
        if not received.is_file() or hashlib.sha256(received.read_bytes()).digest() != hashlib.sha256(path.read_bytes()).digest():
            raise MobileError("No se pudo verificar el emparejamiento enviado. Cierra la app antes de repetir repair.")
        print("[OK] Emparejamiento enviado por USB y verificado; la app lo importara al abrirse.")

    def sign_install(self, ipa: Path):
        arguments = ["install", str(ipa), "--backend", self.args.backend, "--udid", self.udid]
        if self.args.backend == "xcross":
            arguments.append("--resign")
        self.xcm(*arguments)

    def setup(self):
        source = Path(self.args.ipa).resolve()
        _, source_info = validate_ipa(source)
        if source_info["CFBundleIdentifier"] != MOBILE_BUNDLE_ID:
            raise MobileError("setup requiere XCrossMobile.ipa con identificador com.xcross.mobile.")
        self.require_xcm()
        self.check_transfer_commands()
        device = self.detect()
        # Authentication is interactive; stdout/stderr are never captured here.
        self.xcm("init", "ipa") if self.args.backend == "xcross" else self.xcm("xtool", "init")
        print("[INFO] Manten XCross Mobile cerrada durante la instalacion y la copia del emparejamiento.")
        with private_directory() as folder:
            pairing = self.export_pairing(folder, device)
            prepared = folder / "XCrossMobile-prepared.ipa"
            expected = prepare_mobile_ipa(source, prepared, self.udid)
            self.sign_install(prepared)
            actual = installed_identity(self.installed_apps(), expected)
            self.transfer_pairing(pairing, actual, folder)
        print("[OK] Instalacion y copia por USB verificadas. Abre XCross Mobile, configura la VPN local e inicia sesion con tu cuenta Apple.")
        print("[INFO] Comprueba Renovar ahora una vez. Segundo plano y autorrenovacion necesitan una prueba real en tu version de iOS.")

    def install(self):
        source = Path(self.args.ipa).resolve()
        _, info = validate_ipa(source)
        if info["CFBundleIdentifier"] == MOBILE_BUNDLE_ID:
            # Identity/pairing metadata must be prepared before signing the
            # manager itself; use the same safe path for installation and update.
            return self.setup()
        self.require_xcm()
        self.detect()
        with private_directory() as folder:
            staged = folder / "Application.ipa"
            shutil.copyfile(source, staged)
            self.sign_install(staged)
            installed_identity(self.installed_apps(), info)
        print("[OK] Instalacion de la app verificada en el iPhone.")
        print("[INFO] Para gestionarla desde XCross Mobile, importa tambien su IPA en la app; instalar por USB no la registra en su base de datos.")

    def doctor(self):
        self.require_xcm()
        self.pmd("version", capture=True, timeout=15)
        self.check_transfer_commands()
        device = self.detect()
        if resolved_pairing_mode("auto", device.get("ProductVersion", "")) == "remote":
            remote_help = self.pmd("remote", "pair-host", "--help", capture=True, timeout=30)
            if "--name" not in remote_help or "--timeout" not in remote_help:
                raise MobileError("iOS 27 necesita remote pair-host compatible para la preparacion automatica; actualiza pymobiledevice3.")
            print("[OK] Comando Remote Pairing disponible; el emparejamiento requiere el PIN en el iPhone.")
        self.xcm("init", "ipa", "--check") if self.args.backend == "xcross" else self.xcm("xtool", "doctor")
        if self.args.ipa:
            _, info = validate_ipa(Path(self.args.ipa).resolve())
            if info["CFBundleIdentifier"] != MOBILE_BUNDLE_ID:
                raise MobileError("La IPA indicada no es XCross Mobile.")
            print("[OK] Estructura de IPA valida. La firma aun debe verificarse en el dispositivo.")
        installed = self.installed_apps()
        found = [key for key in installed if signing_identity_matches(key, MOBILE_BUNDLE_ID)]
        print("[OK] XCross Mobile instalada." if found else "[INFO] XCross Mobile todavia no esta instalada.")
        print(f"[INFO] Este diagnostico de Windows no comprueba VPN, firma en el telefono ni tareas en segundo plano (iOS {device.get('ProductVersion', '?')}).")

    def repair(self):
        self.require_xcm()
        self.check_transfer_commands()
        device = self.detect()
        apps = self.installed_apps()
        candidates = [identifier for identifier in apps if signing_identity_matches(identifier, MOBILE_BUNDLE_ID)]
        if self.args.bundle_id:
            candidates = [identifier for identifier in candidates if identifier == self.args.bundle_id]
        if len(candidates) != 1:
            raise MobileError("No se encuentra una unica XCross Mobile. Usa --bundle-id para seleccionar una instalacion verificada.")
        print("[INFO] Cierra XCross Mobile antes de copiar; vuelve a abrirla cuando termine.")
        with private_directory() as folder:
            path = self.export_pairing(folder, device)
            self.transfer_pairing(path, candidates[0], folder)
        print("[OK] Archivo de emparejamiento reemplazado. Abre XCross Mobile para importarlo y prueba la conexion.")


def parser():
    result = argparse.ArgumentParser(description="Instalacion inicial y reparacion por USB de XCross Mobile.")
    result.add_argument("--xcm-script", help=argparse.SUPPRESS)
    actions = result.add_subparsers(dest="action", required=True)
    for action in ("setup", "install", "doctor", "repair"):
        command = actions.add_parser(action)
        command.add_argument("--udid", help="Selecciona un iPhone cuando hay varios conectados.")
        command.add_argument("--backend", choices=("xcross", "xtool"), default="xtool")
        if action in ("setup", "install"):
            command.add_argument("ipa", help="IPA compilada; el archivo original se conserva.")
        elif action == "doctor":
            command.add_argument("--ipa", help="Revisar una IPA antes de instalarla.")
        if action != "doctor":
            command.add_argument("--pairing-file", help="Emparejamiento Lockdown o Remote Pairing exportado para el iPhone.")
            command.add_argument("--pairing-mode", choices=("auto", "remote", "lockdown"), default="auto",
                                 help="auto usa Remote Pairing en iOS 27+ y Lockdown en versiones anteriores.")
            command.add_argument("--pair-timeout", type=int, choices=range(30, 601), metavar="30-600", default=120,
                                 help="Segundos para completar el emparejamiento remoto (predeterminado: 120).")
        if action == "repair":
            command.add_argument("--bundle-id", help="Identificador instalado, si hay varias copias de XCross Mobile.")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        workflow = Workflow(args)
        getattr(workflow, args.action)()
        return 0
    except (MobileError, OSError, zipfile.BadZipFile) as error:
        print(f"[X] {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelado. La IPA original se conserva.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
