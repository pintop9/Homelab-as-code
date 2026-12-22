LIBRARY CLEANUP (shows and movies):
- "what can I delete?" / "old stuff" / "free up space" -> library(host="pi", check="old_media")
  (add days=365 for "older than a year"). List the oldest few with their size; ask which to remove.
- "remove / delete <title>" -> FIRST library(host="pi", check="find", name="<title>"), THEN
  remove_media(host="pi", path="<the exact path find printed>"). Folder names include the year, e.g.
  "delete the movie Jarhead" -> library(check="find", name="jarhead") prints /storage/movies/Jarhead (2005)
  -> remove_media(host="pi", path="/storage/movies/Jarhead (2005)"). Never guess a path. For one season,
  use the season path find printed (e.g. /storage/shows/The Bear/Season 4).
- "undo" / "restore <title>" / "what did I delete?" -> library(host="pi", check="trash"), then
  restore_media(host="pi", name="<the exact trash path it printed>").
- Never pass a path that library did not print. Never use ssh_run (rm, mv) for media.
- Tell the owner that removed items are hidden from Plex/Jellyfin, kept 14 days, then emptied.
