# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

# P2P Watch Together: aiortc and PyAV ship compiled modules and DLLs
# (FFmpeg) that PyInstaller does not find on its own.
_p2p_datas, _p2p_bins, _p2p_hidden = [], [], []
for _pkg in ('aiortc', 'aioice', 'av', 'pylibsrtp'):
    try:
        _d, _b, _h = collect_all(_pkg)
    except Exception:
        continue
    _p2p_datas += _d
    _p2p_bins += _b
    _p2p_hidden += _h


a = Analysis(
    ['random_clip_player.py'],
    pathex=[],
    binaries=([('lib/libmpv.dylib', 'lib')] if __import__('sys').platform == 'darwin' else []) + _p2p_bins,
    datas=[('lib', 'lib')] + _p2p_datas,

    hiddenimports=['p2p_panel', 'p2p.session', 'p2p.watchcopy'] + _p2p_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['session_client', 'legacy'],   # archived server mode, see legacy/
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='RandomClipPlayer',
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

app = BUNDLE(
    exe,
    name='RandomClipPlayer.app',
    icon=None,
    bundle_identifier='com.rdm.randomclipplayer',
    info_plist={
        'NSHighResolutionCapable': True,
        'LSUIElement': False,
        'CFBundleShortVersionString': '5.0.1',
    },
)
