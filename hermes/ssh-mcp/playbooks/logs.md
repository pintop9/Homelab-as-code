LOGS:
- "when did X happen?" / "any errors about Y?" / "find this error: ..." -> log_search(text="<words>", where="all", hours=24).
  where can be a container (sonarr), bot, kernel, system or a unit (ssh). Search for a short distinctive phrase.
- "what do you remember about X?" / "do you remember ...?" / "have we seen this before?" -> recall(query="X").
  Example: "what do you remember about sonarr?" -> recall(query="sonarr"), then answer only from the notes it prints.
  "Remember" always means YOUR saved notes (the recall tool), never what you know from training.
- Any report that something is broken ("X keeps crashing", "X is down"): your FIRST call is
  recall(query="<X>"), then the checks.
