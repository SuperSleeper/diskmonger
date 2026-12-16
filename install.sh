#!/bin/sh
# Installs a `diskmonger` launcher in ~/.local/bin and a menu entry.
set -e
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications"
cat > "$HOME/.local/bin/diskmonger" <<SH
#!/bin/sh
PYTHONPATH="$here\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m diskmonger "\$@"
SH
chmod +x "$HOME/.local/bin/diskmonger"
sed "s|^Exec=diskmonger|Exec=$HOME/.local/bin/diskmonger|" "$here/diskmonger.desktop" \
    > "$HOME/.local/share/applications/diskmonger.desktop"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true

# COSMIC Files: add a right-click "Analyze Disk Space" action for folders.
cosmic="$HOME/.config/cosmic/com.system76.CosmicFiles/v1"
if command -v cosmic-files >/dev/null 2>&1; then
    if [ ! -e "$cosmic/context_actions" ]; then
        mkdir -p "$cosmic"
        cat > "$cosmic/context_actions" <<RON
[
    (
        name: "Analyze Disk Space with DiskMonger",
        confirm: false,
        selection: Folders,
        steps: ["$HOME/.local/bin/diskmonger %f"],
    ),
]
RON
        echo "Added COSMIC Files right-click action (restart Files to see it)."
    elif ! grep -q diskmonger "$cosmic/context_actions"; then
        echo "Note: $cosmic/context_actions already exists; add a DiskMonger entry by hand."
    fi
fi
echo "Installed. Run 'diskmonger [folder]' or find DiskMonger in your app menu."
