# -*- coding: utf-8 -*-
"""Snapshot the project into _backups/ (zip, excluding junk paths)."""
import os
import zipfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "_backups")
EXCLUDE_DIRS = {".venv", ".git", "__pycache__", "debug_probes", "dist",
                "build", "YTLC_DunningSimulationTool.git", "_backups"}
EXCLUDE_EXT = {".zip", ".exe", ".pyc", ".png"}

def main():
    os.makedirs(OUT, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    name = "DunningTool_v4_pre-l1-defer_%s.zip" % stamp
    path = os.path.join(OUT, name)
    n = 0
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for base, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
            for f in files:
                if os.path.splitext(f)[1].lower() in EXCLUDE_EXT:
                    continue
                full = os.path.join(base, f)
                rel = os.path.relpath(full, ROOT)
                z.write(full, rel)
                n += 1
    print("snapshot: %s (%d files, %d bytes)" % (name, n, os.path.getsize(path)))

if __name__ == "__main__":
    main()
