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

# COSMIC Files: right-click actions. (Files only offers custom actions when
# something is selected, so "This Folder" works from any item inside it.)
cosmic="$HOME/.config/cosmic/com.system76.CosmicFiles/v1"
if command -v cosmic-files >/dev/null 2>&1; then
    # Only (re)write the file if it's absent or holds nothing but our actions.
    others=0
    if [ -e "$cosmic/context_actions" ]; then
        others=$(grep 'name:' "$cosmic/context_actions" | grep -vc DiskMonger || true)
    fi
    if [ "$others" -eq 0 ]; then
        mkdir -p "$cosmic"
        cat > "$cosmic/context_actions" <<RON
[
    (
        name: "DiskMonger: Analyze Selected Folder",
        confirm: false,
        selection: Folders,
        steps: ["$HOME/.local/bin/diskmonger %f"],
    ),
    (
        name: "DiskMonger: Analyze Current Folder (the one you are in)",
        confirm: false,
        selection: Any,
        steps: ["$HOME/.local/bin/diskmonger --parent %F"],
    ),
]
RON
        echo "Added COSMIC Files right-click actions (restart Files to see them)."
    else
        echo "Note: $cosmic/context_actions has other actions; add DiskMonger entries by hand."
    fi
fi
echo "Installed. Run 'diskmonger [folder]' or find DiskMonger in your app menu."
