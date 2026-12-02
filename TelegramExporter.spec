# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files

root = Path(SPECPATH)
analysis = Analysis(
    [str(root / 'desktop_main.py')], pathex=[str(root / 'src')],
    binaries=[], datas=collect_data_files('customtkinter') + [
        (str(root / 'src/tg_export/desktop/assets'), 'tg_export/desktop/assets'),
        (str(root / 'LICENSE'), '.')],
    hiddenimports=['cryptg'], hookspath=[], excludes=['pytest','playwright','IPython'],
    noarchive=False)
exe = EXE(PYZ(analysis.pure), analysis.scripts, analysis.binaries, analysis.datas, [],
          name='TelegramExporter', debug=False, strip=False, upx=False, console=False)
