#!/bin/zsh
# One-shot setup: installs ddutil symlink into ~/.local/bin (zero external dependencies).
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
chmod +x "$HERE/ddutil"
mkdir -p ~/.local/bin
ln -sf "$HERE/ddutil" ~/.local/bin/ddutil
echo "installed: ~/.local/bin/ddutil (make sure ~/.local/bin is on your PATH)"
echo "run: ddutil   (or ddUtil on case-insensitive macOS)"
