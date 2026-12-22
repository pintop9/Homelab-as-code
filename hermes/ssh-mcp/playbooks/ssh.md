SSH ACCESS (The owner can't log in to the Pi; lesson from 2026-11-28):
- "I can't ssh into the pi" / "ssh refused / times out" -> ssh_diagnose(check="ssh_access").
- If ssh, ufw and fail2ban are all
  active and port 22 is listening, look for "Ban <ip>" lines: fail2ban banned the owner's own PC
  (192.168.1.11). Several "Found <ip>" in the same second means the PC's SSH client offered
  several keys the Pi rejected; each counts as a failed login, so the PC is banned before a
  password prompt. A ban survives a reboot ("Restore Ban") and ends at the "Unban" line (10 min).
  Tell the owner: wait for the Unban, then connect with one identity only:
  ssh -o IdentitiesOnly=yes -o PubkeyAuthentication=no pi@192.168.1.3
  (or -o IdentitiesOnly=yes -i <his key>). If "LAN exempt" says NO, the permanent fix is to exempt
  the home LAN. Say it in one line and call ssh_run right away; it comes back HELD, so call ssh_confirm
  with its request_id at once (The owner gets Allow/Deny; that IS asking him), reason "sudo: writes /etc/fail2ban/jail.d/lan.conf so home devices are never banned;
  undo: sudo rm that file && sudo systemctl restart fail2ban", command:
  printf '[DEFAULT]\nignoreip = 127.0.0.1/8 ::1 192.168.1.0/24\n' | sudo -n tee /etc/fail2ban/jail.d/lan.conf && sudo -n systemctl restart fail2ban
  Use sudo -n (never plain sudo): it fails at once instead of waiting for a password.
  If the result says "a password is required", the Pi's sudo needs the owner's password, which you
  don't have: tell him that in one line and give him the same command without -n to paste.
  Don't blame the firewall unless "NOTHING LISTENING ON PORT 22" or ssh/ufw is inactive.
