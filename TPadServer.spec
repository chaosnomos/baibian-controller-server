# -*- mode: python ; coding: utf-8 -*-

block_cipher = None

a = Analysis(
    ['server.py'],
    pathex=[],
    binaries=[],
    datas=[('宝剑1.jpg', '.')],
    hiddenimports=['pystray', 'pystray._win32', 'PIL.Image', 'PIL.ImageTk', 'websockets', 'pynput', 'pynput.mouse', 'pynput.keyboard', 'qrcode', 'qrcode.image.pil',
                   'i18n', 'lang_en', 'lang_ja', 'lang_ko', 'lang_fr', 'lang_de', 'lang_es', 'lang_it', 'lang_pt', 'lang_ru', 'lang_ar', 'lang_th', 'lang_zh_hant'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='BaibianController-Server',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
