"""Independent Windows portable/installer builds; all generated files stay local-only.

No dependencies or compilers are downloaded or installed by this script.
Use --check for source-only validation: it never runs PyInstaller or ISCC.
"""
from __future__ import annotations

import argparse
import ast
import importlib.metadata
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / "local-only"
BUILD = LOCAL / "build"
RELEASE = LOCAL / "release"
ICON = BUILD / "icons" / "shiye.ico"
VERSION = "1.10.0"
APP = "ShiyeNotes"
ARCH = "x64"
REQUIRED_PACKAGES = {"PySide6": "6.8.3", "pyinstaller": "6.17.0", "Pillow": "11.3.0"}


class BuildError(RuntimeError):
    """An actionable build failure, without a Python traceback for end users."""


def validate_sources() -> None:
    """Parse Python/SVG sources without importing app code or running build tools."""
    for relative in (
        "scripts/build_windows.py", "scripts/generate_icon.py", "packaging/shiye.spec",
    ):
        path = ROOT / relative
        ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    svg = ET.parse(ROOT / "assets" / "shiye.svg").getroot()
    if svg.tag != "{http://www.w3.org/2000/svg}svg" or svg.get("viewBox") != "0 0 512 512":
        raise BuildError("assets/shiye.svg must be a 512-unit SVG icon.")
    # These are consistency checks, not an Inno Setup compilation.
    installer = (ROOT / "packaging" / "shiye.iss").read_text(encoding="utf-8-sig")
    for required in (
        "[Setup]", "[Files]", "[Icons]", "[Tasks]", "DefaultDirName=D:\\software\\ShiyeNotes",
        'Excludes: "portable.flag,data\\*"', 'AppVersion "1.10.0"',
    ):
        if required not in installer:
            raise BuildError(f"Installer definition is missing: {required}")
    for mode in ("portable", "installer"):
        wrapper = (ROOT / f"build-{mode}.cmd").read_text(encoding="ascii")
        if f'build_windows.py" {mode}' not in wrapper:
            raise BuildError(f"build-{mode}.cmd must invoke its matching build mode.")
    print("Static checks passed: Python/spec AST, SVG XML, wrapper/installer consistency.")
    print("ISCC/CMD parsing, packaging and runtime behavior have not been tested by --check.")


def require_environment() -> None:
    if os.name != "nt":
        raise BuildError("Windows builds must run on Windows.")
    if struct.calcsize("P") != 8 or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise BuildError("Use a 64-bit x64 Python environment to build this Windows x64 release.")
    expected_python = LOCAL / "venv" / "Scripts" / "python.exe"
    if Path(sys.executable).resolve() != expected_python.resolve():
        raise BuildError("Run build-portable.cmd or build-installer.cmd to use local-only/venv.")
    for package, expected in REQUIRED_PACKAGES.items():
        try:
            actual = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError as exc:
            raise BuildError(f"Missing {package}=={expected} in local-only/venv. Prepare requirements.txt first.") from exc
        if actual != expected:
            raise BuildError(f"Expected {package}=={expected}; found {actual}. Prepare requirements.txt first.")
    if not (ROOT / "main.py").is_file() or not (ROOT / "shiye").is_dir():
        raise BuildError("Application sources are incomplete: main.py and the shiye package are required.")


def find_iscc() -> Path:
    """Discover an existing Inno Setup 6; never fetch or install a compiler."""
    candidates: list[Path] = [LOCAL / "tools" / "InnoSetup6" / "ISCC.exe"]
    override = os.environ.get("ISCC_PATH")
    if override:
        explicit = Path(override.strip('"')).expanduser()
        if not explicit.is_file() or explicit.name.lower() != "iscc.exe":
            raise BuildError("ISCC_PATH must point to an existing Inno Setup 6 ISCC.exe.")
        return explicit.resolve()
    located = shutil.which("ISCC.exe")
    if located:
        candidates.append(Path(located))
    # Include custom installation paths registered by both per-user and admin installs.
    import winreg

    uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, uninstall, 0, winreg.KEY_READ | view) as key:
                    install_dir, _ = winreg.QueryValueEx(key, "InstallLocation")
                    candidates.append(Path(install_dir) / "ISCC.exe")
            except OSError:
                continue
    for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        value = os.environ.get(variable)
        if value:
            base = Path(value)
            candidates.extend((base / "Inno Setup 6" / "ISCC.exe",
                               base / "Programs" / "Inno Setup 6" / "ISCC.exe"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise BuildError(
        "Inno Setup 6 ISCC.exe was not found. Install Inno Setup 6 from "
        "https://jrsoftware.org/isinfo.php, then rerun build-installer.cmd. "
        "For a custom location, set ISCC_PATH to the full ISCC.exe path. "
        "This script does not download or install build tools."
    )


def build_environment() -> dict[str, str]:
    environment = os.environ.copy()
    cache = LOCAL / "cache"
    temporary = BUILD / "temp"
    cache.mkdir(parents=True, exist_ok=True)
    temporary.mkdir(parents=True, exist_ok=True)
    environment.update({
        "PYINSTALLER_CONFIG_DIR": str(cache / "pyinstaller"),
        "PIP_CACHE_DIR": str(cache / "pip"),
        "XDG_CACHE_HOME": str(cache),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TEMP": str(temporary),
        "TMP": str(temporary),
    })
    return environment


def run(command: list[str], environment: dict[str, str]) -> None:
    # Arguments are passed as an array, not interpolated into cmd.exe.
    print("Running:", subprocess.list2cmdline(command), flush=True)
    subprocess.run(command, cwd=ROOT, env=environment, check=True)


def build_onedir(mode: str, environment: dict[str, str]) -> Path:
    target = BUILD / mode
    # The build directory is disposable and distinct from any previous release/data.
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    run([sys.executable, "-I", "-B", str(ROOT / "scripts" / "generate_icon.py"),
         "--output", str(ICON)], environment)
    run([sys.executable, "-I", "-B", "-m", "PyInstaller", "--noconfirm", "--clean",
         "--distpath", str(target / "dist"), "--workpath", str(target / "work"),
         str(ROOT / "packaging" / "shiye.spec")], environment)
    application = target / "dist" / APP
    if not (application / f"{APP}.exe").is_file():
        raise BuildError("PyInstaller did not produce ShiyeNotes.exe.")
    if not (application / "_internal" / "assets" / "shiye.svg").is_file():
        raise BuildError("The packaged application is missing assets/shiye.svg.")
    if (application / "portable.flag").exists() or (application / "data").exists():
        raise BuildError("The fresh build unexpectedly contains runtime data or portable.flag.")
    return application


def package_portable(application: Path) -> Path:
    (application / "portable.flag").write_text("", encoding="ascii")
    (application / "data").mkdir()
    output = RELEASE / f"{APP}-{VERSION}-windows-{ARCH}-portable.zip"
    # Write in the release directory, then replace atomically; keep old packages if a build fails.
    handle, temporary_name = tempfile.mkstemp(prefix="portable-", suffix=".zip", dir=RELEASE)
    os.close(handle)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            archive.writestr(f"{APP}/data/", "")
            for path in sorted(application.rglob("*")):
                if path.is_file():
                    archive.write(path, (Path(APP) / path.relative_to(application)).as_posix())
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return output


def package_installer(application: Path, compiler: Path, environment: dict[str, str]) -> Path:
    # Separate staging keeps a failed compilation from replacing an existing release.
    staging = BUILD / "installer" / "setup"
    staging.mkdir(parents=True, exist_ok=True)
    run([str(compiler), f"/DAppSource={application}", f"/DReleaseDir={staging}",
         f"/DAppIcon={ICON}", f"/DBuildArchitecture={ARCH}",
         str(ROOT / "packaging" / "shiye.iss")], environment)
    filename = f"{APP}-{VERSION}-windows-{ARCH}-setup.exe"
    created = staging / filename
    if not created.is_file():
        raise BuildError("Inno Setup did not produce the expected installer.")
    output = RELEASE / filename
    created.replace(output)
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("portable", "installer"))
    parser.add_argument("--check", action="store_true", help="Source-only checks; run no build tools")
    args = parser.parse_args()
    try:
        validate_sources()
        if args.check:
            return 0
        require_environment()
        # Fail before spending time building if the installer compiler is absent.
        compiler = find_iscc() if args.mode == "installer" else None
        RELEASE.mkdir(parents=True, exist_ok=True)
        environment = build_environment()
        application = build_onedir(args.mode, environment)
        if args.mode == "portable":
            output = package_portable(application)
        else:
            assert compiler is not None
            output = package_installer(application, compiler, environment)
        print(f"Build complete: {output}")
        return 0
    except (BuildError, OSError, SyntaxError, ET.ParseError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
