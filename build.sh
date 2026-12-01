#!/usr/bin/env bash
# Package the add-on as an installable Kodi zip.
set -euo pipefail
cd "$(dirname "$0")"
id=script.firewire.live
version=$(grep -oP '<addon[^>]*\sversion="\K[^"]+' "$id/addon.xml")
mkdir -p dist
rm -f "dist/$id-$version.zip"
python3 - "$id" "dist/$id-$version.zip" <<'EOF'
import os, sys, zipfile
src, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            if not f.endswith(".pyc"):
                z.write(os.path.join(root, f))
EOF
echo "dist/$id-$version.zip"
