# -*- coding: utf-8 -*-
"""Post-change backup: exclude _backups, .git, __pycache__, .venv."""
import datetime
import os
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project root
SKIP_DIRS = {"_backups", ".git", "__pycache__", ".venv", "build", "dist"}
name = "DunningTool_v4_post-skg-compact-date_%s.zip" % \
    datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
dest = os.path.join(ROOT, "_backups", name)

count = 0
with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if fn == os.path.basename(__file__):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, ROOT)
            zf.write(full, rel)
            count += 1
print("backup: %s (%d files)" % (name, count))
