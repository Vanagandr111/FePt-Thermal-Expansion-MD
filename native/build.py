# -*- coding: utf-8 -*-
"""Сборка Rust-ускорения FePt (fast-anything trial a1).

cargo build --release native/fept_native -> native/bin/fept_native.dll
На Windows cargo нужен MSVC-линкер, поэтому подхватываем vcvars64.bat.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CRATE = HERE / "fept_native"
BIN = HERE / "bin"
MANIFEST = CRATE / "Cargo.toml"
VCVARS = r"C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat"


def cargo_build():
    if sys.platform == "win32" and os.path.exists(VCVARS):
        line = ('call "{}" >nul && cargo build --release --manifest-path "{}"'
                .format(VCVARS, MANIFEST))
        return subprocess.run(line, shell=True)
    return subprocess.run(["cargo", "build", "--release",
                           "--manifest-path", str(MANIFEST)])


def main():
    BIN.mkdir(parents=True, exist_ok=True)
    r = cargo_build()
    if r.returncode != 0:
        print("cargo build failed", r.returncode)
        return r.returncode
    name = "fept_native.dll" if sys.platform == "win32" else "libfept_native.so"
    src = CRATE / "target" / "release" / name
    dst = BIN / name
    shutil.copy2(src, dst)
    print("built:", dst)
    return 0


if __name__ == "__main__":
    sys.exit(main())
