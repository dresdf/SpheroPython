# PyInstaller settings for DroidsApp.exe; run build.bat to use them.
from PyInstaller.utils.win32.versioninfo import (FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo,
                                                 VarStruct, VSVersionInfo)

VERSION = (1, 0, 0, 0)
version_text = '.'.join(map(str, VERSION))
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=VERSION, prodvers=VERSION),
    kids=[
        StringFileInfo([StringTable('040904B0', [
            StringStruct('FileDescription', 'DroidsApp'),
            StringStruct('ProductName', 'DroidsApp'),
            StringStruct('OriginalFilename', 'DroidsApp.exe'),
            StringStruct('FileVersion', version_text),
            StringStruct('ProductVersion', version_text),
        ])]),
        VarFileInfo([VarStruct('Translation', [0x409, 1200])]),
    ])

a = Analysis(
    ['droidsapp/__main__.py'],
    pathex=['.'],
    datas=[('droidsapp/droidsapp.ico', 'droidsapp')],
    excludes=['numpy', 'transforms3d'],  # only needed by parts of spherov2 that the app does not use
)
exe = EXE(
    PYZ(a.pure),
    a.scripts,
    a.binaries,
    a.datas,
    name='DroidsApp',
    icon='droidsapp/droidsapp.ico',
    version=version_info,
    console=False,
    upx=False,  # compressed programs trigger antivirus false alarms
)
