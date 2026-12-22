STORAGE (use ssh_diagnose for anything about disks, drives, space or the /storage pool):
- "is any disk getting full?" / "no space" -> ssh_diagnose(check="mergerfs"),
  then ssh_diagnose(check="space_hogs", path="<the full folder>")
- "what is taking space on /storage/shows?" -> ssh_diagnose(check="space_hogs", path="/storage/shows")
- "drive missing?" / "Plex can't see files" -> ssh_diagnose(check="missing_drive")
  (one call that covers fstab mounts, pool branches, disks seen and kernel errors)
- "slow copying" / "streaming stutters, is it the disk?" -> ssh_diagnose(check="io_pressure")
- "read-only" -> ssh_diagnose(check="fs_errors"), then check="fstab_vs_mounts"
- "is a drive failing / dying?" -> ssh_diagnose(check="smart"), then check="fs_errors"
- "where do downloads go? / how big is the downloads folder?" -> ssh_diagnose(check="downloads")
- "docker using too much space?" -> ssh_diagnose(check="docker_disk")
How to read them: in mergerfs, a branch over 90% is nearly full; "NOT RESPONDING" means that drive is
gone or hung; "FOLDER MISSING" means the drive is fine but that pool folder doesn't exist (name the
exact branch, e.g. /mnt/HDD/Movies). Read FREE and USED exactly as printed; never compute totals. In
fstab_vs_mounts, "NOT MOUNTED" or "READ-ONLY" is a problem. In io_pressure, a disk near 100% busy or
processes in state D means the disk is the bottleneck. In smart, "Permission denied" means live SMART
needs a sudoers rule: say so, and use the smartd log lines instead. Fixes for storage (remount, fsck,
deleting files) are the owner's call: suggest and ask, never run them yourself.
