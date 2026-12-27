"""Build an offline installer from a clean CPython 3.12 x64 project venv on Windows."""

import os
import re
import subprocess
import sys
import tempfile
import tomllib
from importlib.metadata import distribution
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text("utf8"))["project"]
BASE = Path(sys.base_prefix)
SITE = Path(sys.prefix) / "Lib/site-packages"
APP = ROOT / "src/terminal_agent"


def compile_exe(output, *options):
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    subprocess.run(
        [
            str(csc),
            "/nologo",
            "/target:exe" if "/define:VERIFY" in options else "/target:winexe",
            "/optimize+",
            "/reference:System.IO.Compression.dll,System.IO.Compression.FileSystem.dll",
            f"/win32icon:{APP / 'assets/tray-dark.ico'}",
            f"/out:{output}",
            *options,
            str(ROOT / "scripts/Desktop.cs"),
        ],
        check=True,
    )


def dependencies():
    pending = list(PROJECT["dependencies"])
    seen = set()
    while pending:
        req = Requirement(pending.pop())
        if req.marker and not req.marker.evaluate({"extra": ""}):
            continue
        dist = distribution(req.name)
        if dist.version not in req.specifier:
            raise ValueError(str(req))
        if dist.name in seen:
            continue
        seen.add(dist.name)
        pending.extend(dist.requires or [])
        for entry in dist.files or []:
            source = Path(os.path.abspath(entry.locate()))
            if source.is_relative_to(SITE) and source.is_file() and source.suffix != ".pyc":
                yield source


def payload(archive, launcher):
    archive.write(launcher, launcher.name)
    archive.writestr("version.txt", PROJECT["version"])
    archive.writestr("python312._pth", ".\nDLLs\nLib\nLib/site-packages\nimport site\n")
    for name in [
        "python.exe",
        "pythonw.exe",
        "LICENSE.txt",
        "python3.dll",
        "python312.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
    ]:
        archive.write(BASE / name, name)
    for directory in ["Lib", "DLLs"]:
        for folder, dirs, files in (BASE / directory).walk():
            dirs[:] = [
                d
                for d in dirs
                if d not in {"site-packages", "__pycache__", "test", "idlelib", "ensurepip"}
            ]
            for name in files:
                source = folder / name
                if source.suffix in {".py", ".pyd", ".dll", ".txt", ".pem"}:
                    archive.write(source, source.relative_to(BASE))
    for path in sorted(set(dependencies())):
        archive.write(path, path.relative_to(sys.prefix))
    index = (APP / "web/index.html").read_text("utf8")
    for asset in re.findall(r'/assets/(index-[^"/]+)', index):
        if not (APP / "web/assets" / asset).is_file():
            raise FileNotFoundError(asset)
    for source in APP.rglob("*"):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        if source.suffix not in {".py", ".ico", ".qml", ".json", ".svg", ".html", ".js", ".css"}:
            continue
        if re.match("index-.*", source.name) and source.name not in index:
            continue
        archive.write(source, Path("Lib/site-packages/terminal_agent") / source.relative_to(APP))


def main():
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12) or sys.prefix == sys.base_prefix:
        raise SystemExit("Use a Windows CPython 3.12 venv")
    output = ROOT / "dist" / f"TermLooper-{PROJECT['version']}-Setup.exe"
    output.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        temp = Path(folder)
        launcher = temp / "TermLooper.exe"
        compile_exe(launcher)
        bundle = temp / "runtime.zip"
        with ZipFile(bundle, "w", ZIP_DEFLATED, compresslevel=2) as archive:
            payload(archive, launcher)
        installer = temp / output.name
        compile_exe(installer, "/define:SETUP", f"/resource:{bundle},runtime")
        verifier = temp / "verify.exe"
        compile_exe(verifier, "/define:VERIFY")
        subprocess.run([str(verifier), str(installer), str(temp / "smoke")], check=True)
        subprocess.run(
            [
                str(temp / "smoke/python.exe"),
                "-c",
                "import terminal_agent.api, terminal_agent.tray_windows, win32gui, "
                "win32com.client, PySide6.QtQuick, lark_oapi; "
                "from terminal_agent import desktop; from pathlib import Path; import sys; "
                "root=Path(sys.executable).parent; "
                "assert Path(desktop.__file__).is_relative_to(root); "
                'assert (root/"Lib/site-packages/terminal_agent/web/index.html").exists(); '
                'print("Embedded runtime verified:", sys.version)',
            ],
            cwd=temp,
            check=True,
        )
        installer.replace(output)
    print(output)


if __name__ == "__main__":
    main()
