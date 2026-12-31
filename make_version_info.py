"""Write version_info.txt (Windows file properties) from APP_VERSION in NavTime.py."""
import re
src = open("NavTime.py", encoding="utf-8").read()
ver = re.search(r'APP_VERSION = "([^"]+)"', src).group(1)
parts = (ver.split(".") + ["0", "0", "0"])[:4]
tup = ", ".join(str(int(p)) for p in parts)
full = ".".join(str(int(p)) for p in parts)
open("version_info.txt", "w", encoding="utf-8").write(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers=({tup}), prodvers=({tup}), mask=0x3f, flags=0x0,
                    OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'NavTime'),
      StringStruct('FileDescription', 'NavTime {ver} - SMPTE Timecode Generator'),
      StringStruct('FileVersion', '{full}'),
      StringStruct('InternalName', 'NavTime'),
      StringStruct('LegalCopyright', 'Copyright (c) NavTime'),
      StringStruct('OriginalFilename', 'NavTime.exe'),
      StringStruct('ProductName', 'NavTime'),
      StringStruct('ProductVersion', '{full}'),
      StringStruct('Comments', 'LTC timecode generator, version {ver}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""")
print("version_info.txt written for", ver)
