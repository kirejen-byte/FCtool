# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['fc_gui.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('fire_alert.mp3', '.'),
        ('stargate_jumps.json', '.'),
        ('system_coords.json', '.'),
        ('map_layout.json', '.'),
        ('fit_types.json', '.'),
        ('fit_dogma.json.gz', '.'),
        ('variation_parents.json', '.'),
        ('inv_groups.json', '.'),
        ('inv_categories.json', '.'),
        ('assets/bursts/shield.png', 'assets/bursts'),
        ('assets/bursts/armor.png', 'assets/bursts'),
        ('assets/bursts/skirmish.png', 'assets/bursts'),
        ('assets/bursts/info.png', 'assets/bursts'),
        ('assets/bursts/shield_21.png', 'assets/bursts'),
        ('assets/bursts/armor_21.png', 'assets/bursts'),
        ('assets/bursts/skirmish_21.png', 'assets/bursts'),
        ('assets/bursts/info_21.png', 'assets/bursts'),
        ('assets/implant_icon_16.png', 'assets'),
        ('assets/tts/fleet_lost_10.mp3', 'assets/tts'),
        ('assets/tts/fleet_lost_25.mp3', 'assets/tts'),
        ('assets/tts/fleet_lost_50.mp3', 'assets/tts'),
        ('assets/tts/decloaked.mp3', 'assets/tts'),
        ('assets/alerts/zkill_sonar.mp3', 'assets/alerts'),
        ('assets/alerts/zkill_klaxon.mp3', 'assets/alerts'),
        ('assets/alerts/zkill_blip.mp3', 'assets/alerts'),
        ('assets/alerts/zkill_horn.mp3', 'assets/alerts'),
        ('assets/alerts/zkill_comms.mp3', 'assets/alerts'),
        # Discord ping emoji pack: lookup table, 22 px sprite sheet, and the
        # Twemoji CC-BY 4.0 attribution (NOTICE.txt must travel with the tiles).
        ('emoji_table.json.gz', '.'),
        ('assets/emoji/twemoji_22.png', 'assets/emoji'),
        ('assets/emoji/NOTICE.txt', 'assets/emoji'),
        # FCPreview EWAR icons: one sprite sheet of CCP module artwork plus the
        # licence notice it must travel with (CCP may require the art to be
        # pulled on seven days' notice, so it ships as a replaceable asset).
        ('assets/ewar/ewar_icons.png', 'assets/ewar'),
        ('assets/ewar/NOTICE.txt', 'assets/ewar'),
        # Vendored python-xlib + six for the Linux (Proton/Wine) preview helper;
        # dead weight on Windows, so it ships as ONE zip (built by
        # tools/build_x11helper_zip.py) to keep the one-file cold boot unchanged.
        ('vendor/x11helper.zip', 'vendor'),
        # Overview scan OCR: PP-OCRv6 tiny detector + recognizer and its
        # character table (Apache-2.0; NOTICE.txt must travel with them).
        ('assets/ocr/det.onnx', 'assets/ocr'),
        ('assets/ocr/rec.onnx', 'assets/ocr'),
        ('assets/ocr/dict.txt', 'assets/ocr'),
        ('assets/ocr/NOTICE.txt', 'assets/ocr'),
    ],
    # 'pygame.gfxdraw': belt-and-braces. map_render.py imports it statically,
    # but falls back to importlib.import_module() on a transient ModuleNotFoundError
    # (AV-poisoned FileFinder cache) — that dynamic path is invisible to the
    # analyzer, so it needs the hint too, or a frozen build can ship without gfxdraw.pyd.
    hiddenimports=['pygame.gfxdraw'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Pillow DECODES screenshots (image_source.py) and PNG-encodes the opt-in
    # OCR debug save (intel_flow_wiring; PngImagePlugin + zlib stay). Its AVIF
    # codec (~8 MB), colour management, font rendering, ImageMath and the
    # ImageTk glue are unused; Image.open() imports format plugins inside
    # try/except, so leaving them out only drops those formats.
    excludes=['PIL._avif', 'PIL.AvifImagePlugin', 'PIL._imagingcms',
              'PIL.ImageCms', 'PIL._imagingft', 'PIL.ImageFont',
              'PIL._imagingmath', 'PIL.ImageMath', 'PIL._imagingtk',
              'PIL.ImageTk',
              # onnxruntime's offline tooling subpackages (never used by the
              # frozen app, which only needs InferenceSession) import torch /
              # onnx / transformers / sympy, so PyInstaller drags the build
              # box's whole ML stack into the exe (331 MB). Keep it out.
              'onnxruntime.transformers', 'onnxruntime.quantization',
              'onnxruntime.tools', 'onnxruntime.datasets',
              'onnxruntime.backend', 'onnxruntime.training',
              'torch', 'torchgen', 'functorch', 'transformers', 'sympy',
              'mpmath', 'scipy', 'numba', 'llvmlite', 'pandas', 'sklearn',
              'nltk', 'networkx', 'sqlalchemy', 'huggingface_hub',
              'tokenizers', 'safetensors', 'tiktoken', 'onnx', 'tensorflow',
              'matplotlib', 'IPython', 'pytest', '_pytest', 'fastapi',
              'starlette', 'opentelemetry', 'grpc', 'paramiko', 'joblib'],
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
    name='FCTool',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    # Keep onnxruntime's native DLLs out of UPX: packing large native runtime
    # DLLs is a common cause of load failures in frozen builds, and UPX saves
    # little on them. Unverified on this build: test the exe before relying on it.
    upx_exclude=['onnxruntime.dll', 'onnxruntime_providers_shared.dll'],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='NONE',
    manifest='fctool.manifest',
)
