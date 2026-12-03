# PyInstaller build description for the single-file `prepd` executable.
#
# release.yml and `make binary` run it from the repository root:
#
#   uv sync --locked --package prepd --group binary --no-editable
#   uv run --no-sync pyinstaller --clean --noconfirm clients/prepd/prepd.spec
#
# The result is dist/prepd (dist/prepd.exe on Windows). PyInstaller does not cross-compile:
# every operating system and CPU builds its own file on a machine of that kind.
import os

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

analysis = Analysis(
    [os.path.join(SPECPATH, "src", "prepd", "__main__.py")],
    pathex=[os.path.join(SPECPATH, "src")],
    # `prepd login` keeps the session in the operating system's credential store through
    # keyring, which finds its backends (Keychain, Credential Locker, Secret Service) by entry
    # point at run time. Nothing imports them by name, so they and keyring's metadata are
    # listed here; without them the executable would quietly fall back to a file.
    hiddenimports=collect_submodules("keyring.backends"),
    datas=copy_metadata("keyring"),
)

executable = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    name="prepd",
    console=True,
    upx=False,
)
