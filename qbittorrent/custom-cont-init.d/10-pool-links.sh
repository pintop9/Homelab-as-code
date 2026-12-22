#!/bin/bash
# Runs inside the qbittorrent container at every start (linuxserver custom-init),
# before qBittorrent itself starts.
#
# The container gets the PARENT folder: /storage -> /storage (rslave), so a
# mergerfs pool that is (re)mounted after the container started still shows up.
# Binding /storage/shows directly would keep pointing at the old, dead pool.
#
# Torrents (and the bot: QBIT_SHOWS_PATH / QBIT_MOVIES_PATH) still use the old
# paths /shows_downloads and /movies_downloads, so recreate them as links.
for name in shows movies; do
    link="/${name}_downloads"
    [ -L "$link" ] && continue
    if [ -d "$link" ] && [ -z "$(ls -A "$link")" ]; then
        rmdir "$link"
    fi
    if [ -e "$link" ]; then
        echo "[pool-links] $link exists and is not empty, leaving it alone"
    else
        ln -s "/storage/$name" "$link" && echo "[pool-links] $link -> /storage/$name"
    fi
done
