# shellcheck shell=bash
# ==============================================================================
#  hermes/ci/os.sh: what kind of Linux the runner installers are on. Sourced by install-ci-runner.sh
#  and install-pc-runner.sh (as root), never run by itself. Everything here is read from the OS, so
#  the same installers work inside WSL on Windows, on Pop!_OS/Ubuntu and on Arch/Omarchy.
#
#    IS_WSL      1 inside WSL (the kernel says "microsoft"), else 0
#    PKG         apt | pacman | "" (none of those: the installers ask you to install the tools)
#    os_name     the distro's own name, from /etc/os-release ("Omarchy", "Ubuntu 24.04.3 LTS")
#    pkgs        pkgs <apt names…> -- <pacman names…>: install with whichever manager is here
#    runner_deps runner_deps <unpacked runner dir>: the libraries the Actions runner (.NET) needs.
#                GitHub's installdependencies.sh only knows apt/dnf/yum/zypper, so pacman gets the
#                same libraries by name
#    lan_ip      this PC's address towards the Pi (PI_HOST, 192.168.1.3), where Hermes listens
#                when it runs natively
# ==============================================================================
IS_WSL=0
grep -qi microsoft /proc/version 2>/dev/null && IS_WSL=1
PKG=""
if command -v apt-get >/dev/null; then PKG=apt
elif command -v pacman >/dev/null; then PKG=pacman
fi

os_name() { (. /etc/os-release 2>/dev/null; echo "${PRETTY_NAME:-${NAME:-Linux}}"); }

pkgs() {
  local apt=() pac=() side=apt
  for p in "$@"; do
    if [[ $p == -- ]]; then side=pacman; continue; fi
    if [[ $side == apt ]]; then apt+=("$p"); else pac+=("$p"); fi
  done
  case "$PKG" in
    apt) apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${apt[@]}" >/dev/null ;;
    pacman) pacman -S --needed --noconfirm "${pac[@]}" >/dev/null ;;
    *) echo "✘ no apt-get or pacman on $(os_name): install ${pac[*]} yourself, then run this again"; return 1 ;;
  esac
}

runner_deps() {
  if [[ $PKG == pacman ]]; then
    pacman -S --needed --noconfirm icu krb5 openssl zlib >/dev/null
  else
    "$1/bin/installdependencies.sh" >/dev/null
  fi
}

lan_ip() {
  ip -4 route get "${PI_HOST:-192.168.1.3}" 2>/dev/null | sed -nE 's/.* src ([0-9.]+).*/\1/p'
}
