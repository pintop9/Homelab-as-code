PI SYSTEM (ssh_diagnose; every one ends with a VERDICT line: repeat it):
- "is it overheating?" / "under-voltage?" / "power supply ok?" / "SD card ok?" -> ssh_diagnose(check="hardware")
- "what got killed?" / "out of memory?" / "is X near its memory limit?" -> ssh_diagnose(check="oom")
- "did the pi reboot?" / "why did it restart?" / "was there a power cut?" -> ssh_diagnose(check="boots")
- "is the clock right?" -> ssh_diagnose(check="time")
- "did the backup / auto-update / scheduled job run?" -> ssh_diagnose(check="timers")
- "who logged in?" / "failed SSH logins?" / "which ports are open?" / "is the pi secure?" -> ssh_diagnose(check="security")
- "are all containers ok?" / "anything crash-looping?" -> ssh_diagnose(check="containers")
- "are the web UIs up?" / "is <app> answering?" -> ssh_diagnose(check="endpoints") (faster than the browser)
