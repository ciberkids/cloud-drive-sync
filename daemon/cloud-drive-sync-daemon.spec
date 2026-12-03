# PyInstaller build of the standalone daemon. CI and the release both use it, so
# what CI tests is what ships. Run it from daemon/, after installing the package
# with every extra:
#
#     pip install pyinstaller "./daemon[all-providers,mcp]"
#     cd daemon && pyinstaller --noconfirm cloud-drive-sync-daemon.spec
#
# Then check the result with scripts/smoke_frozen.py. #78: the release used to
# install the package without its extras, so the binaries could sync with
# Google Drive only, and nothing noticed.

from PyInstaller.utils.hooks import collect_all

datas = []
binaries = []
hiddenimports = [
    "cloud_drive_sync",
    "google.auth.transport.requests",
    "google.auth.transport._http_client",
]

# Packages whose data files or string imports the static analysis cannot see.
for package in ("googleapiclient",):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

a = Analysis(
    ["src/cloud_drive_sync/__main__.py"],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="cloud-drive-sync-daemon",
    console=True,
    upx=False,
)
