#!/usr/bin/env bash
# Double-click this file in Finder to install iwiki on macOS.
# It just runs install.sh from the repository root and keeps the window open
# so the next-steps output stays readable.

cd "$(dirname "$0")" || exit 1
bash ./install.sh
status=$?
printf '\n'
read -r -p "Press Enter to close this window ..." _ || true
exit "$status"
