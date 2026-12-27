#!/bin/bash
# Runs inside the container at every start (linuxserver custom-init), before the app starts.
# Used by qBittorrent, Sonarr, Radarr and Bazarr.
#
# The container gets the PARENT folder: /storage -> /storage (rslave), so a
# mergerfs pool that is (re)mounted after the container started still shows up.
# Binding /storage/shows directly would keep pointing at the old, dead pool.
#
# The apps (and the bot: QBIT_SHOWS_PATH / QBIT_MOVIES_PATH) still use their old
# paths (/shows_downloads, /shows, ...), so recreate them as links.
# POOL_LINKS: "<path>:<pool>" pairs, path in / and pool in /storage. Default
# (qBittorrent): /shows_downloads -> /storage/shows, /movies_downloads -> /storage/movies.
for pair in ${POOL_LINKS:-shows_downloads:shows movies_downloads:movies}; do
    name="${pair%%:*}"
    pool="${pair#*:}"
    link="/$name"
    [ -L "$link" ] && continue
    if [ -d "$link" ] && [ -z "$(ls -A "$link")" ]; then
        rmdir "$link"
    fi
    if [ -e "$link" ]; then
        echo "[pool-links] $link exists and is not empty, leaving it alone"
    else
        ln -s "/storage/$pool" "$link" && echo "[pool-links] $link -> /storage/$pool"
    fi
done
