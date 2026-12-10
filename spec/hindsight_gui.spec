# -*- mode: python -*-
import sys
sys.path.insert(0, SPECPATH)
from _version_info import make_version_info

block_cipher = None


a = Analysis(['../hindsight_gui.py'],
             pathex=['..'],
             binaries=[],
             datas=[('../pyhindsight/plugins', 'plugins'), ('../hindsight.py', 'hindsight.py')],
             hiddenimports=[
                "Cryptodome", "zstd", "pyhindsight", "pyhindsight.plugins.chrome_extensions", "pyhindsight.plugins.dnr_rules",
                "pyhindsight.plugins.generic_timestamps", "pyhindsight.plugins.google_analytics",
                "pyhindsight.plugins.google_searches", "pyhindsight.plugins.load_balancer_cookies",
                "pyhindsight.plugins.quantcast_cookies", "pyhindsight.plugins.query_string_parser",
                "pyhindsight.plugins.sync_metadata_links", "pyhindsight.plugins.time_discrepancy_finder",
                # zoneinfo falls back to the tzdata package when the system has no zoneinfo
                # database (Windows, slim containers). Nothing imports it by name, so
                # PyInstaller left it out of the Linux build; without it no timezone, not even
                # the default UTC, can be loaded (#440).
                "tzdata",
                ],
             hookspath=[],
             runtime_hooks=[],
             excludes=['unfurl', 'pycountry', 'numpy', 'pandas', 'networkx',
                       'maxminddb', 'publicsuffix2', 'tldextract',
                       'tkinter', '_tkinter',
                       'IPython', 'pytest', 'sphinx'],
             win_no_prefer_redirects=False,
             win_private_assemblies=False,
             cipher=block_cipher)
pyz = PYZ(a.pure, a.zipped_data,
             cipher=block_cipher)
exe = EXE(pyz,
          a.scripts,
          a.binaries,
          a.zipfiles,
          a.datas,
          Tree('../pyhindsight/templates', prefix='templates'),
          Tree('../pyhindsight/static', prefix='static'),
          Tree('../pyhindsight/lib', prefix='pyhindsight/lib'),
          name='hindsight_gui',
          debug=False,
          # Strip symbols from the bundled .so files on Linux (#441).
          # Windows binaries are not stripped; macOS is left as it was, as stripping there is untested.
          strip=sys.platform.startswith('linux'),
          upx=True,
          console=True,
          version=make_version_info('hindsight_gui.exe'),
          icon='../pyhindsight/static/h.ico')
