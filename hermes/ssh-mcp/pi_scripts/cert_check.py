"""cert_check: is a site's TLS (HTTPS) certificate valid, trusted, for the right name, and when does it expire?

Runs ON the Pi (sent by hermes-ssh's network_check(check="cert")) as the SSH user, no sudo, standard library only.
Usage: python3 cert_check.py <host[:port]>   (port defaults to 443)

It does one verified TLS handshake. If the certificate is not trusted (expired, self-signed, wrong name),
it does a second, unverified handshake only to read the certificate and say what is wrong with it.
Nothing is sent after the handshake. analyze() is pure (no network) so it can be unit-tested.
"""
import os
import re
import socket
import ssl
import sys
import tempfile
import time

WARN_DAYS = 14   # Let's Encrypt renews 30 days ahead; under 14 days left means renewal is failing
TARGET = re.compile(r"^[A-Za-z0-9.-]{1,253}$")


def _name(rdns, key):
    for rdn in rdns or ():
        for k, v in rdn:
            if k == key:
                return v
    return ""


def analyze(cert, now, verify_error=None, host=""):
    """cert: the dict ssl.getpeercert() returns. Returns (lines, verdict)."""
    lines = []
    cn = _name(cert.get("subject"), "commonName")
    issuer = _name(cert.get("issuer"), "organizationName") or _name(cert.get("issuer"), "commonName")
    sans = [v for k, v in cert.get("subjectAltName", ()) if k in ("DNS", "IP Address")]
    lines.append(f"certificate for: {cn or '?'}" + (f" (also valid for {len(sans)} name(s): {', '.join(sans[:8])}"
                                                    + (" ..." if len(sans) > 8 else "") + ")" if sans else ""))
    lines.append(f"issued by: {issuer or '?'}" + (" (self-signed)" if cert.get("subject") == cert.get("issuer") else ""))
    days = None
    try:
        start = ssl.cert_time_to_seconds(cert["notBefore"])
        end = ssl.cert_time_to_seconds(cert["notAfter"])
        days = (end - now) / 86400
        lines.append(f"valid from {time.strftime('%Y-%m-%d', time.localtime(start))} "
                     f"to {time.strftime('%Y-%m-%d %H:%M', time.localtime(end))} (the Pi's local time)")
    except (KeyError, ValueError):
        lines.append("valid dates: unknown")
        start = None

    if days is not None and days < 0:
        verdict = f"PROBLEM: certificate EXPIRED {int(-days)} day(s) ago; browsers refuse the site. Renew it"
    elif start is not None and start > now:
        verdict = "PROBLEM: certificate is not valid yet (or the Pi's clock is wrong: system_check(check=\"time\"))"
    elif verify_error:
        v = verify_error.lower()
        if "hostname" in v or "ip address mismatch" in v:
            why = f"it is not valid for the name '{host}'"
        elif "self" in v and "signed" in v:
            why = "it is self-signed, so nothing trusts it"
        elif "issuer" in v or "chain" in v:
            why = "the server does not send the full chain, or the issuer is unknown"
        else:
            why = verify_error
        verdict = f"PROBLEM: certificate not trusted: {why}"
    elif days is not None and days < WARN_DAYS:
        verdict = f"WARNING: certificate expires in {days:.0f} day(s); automatic renewal looks broken"
    elif days is not None:
        verdict = f"OK: trusted, valid for {host or cn}, {days:.0f} days left"
    else:
        verdict = "OK: trusted (expiry date unknown)"
    if days is not None and days >= 0:
        lines.append(f"days left: {days:.0f}")
    return lines, verdict


def _decode_der(der):
    """Turn a DER certificate into the getpeercert() dict, with the standard library only."""
    pem = ssl.DER_cert_to_PEM_cert(der)
    fd, path = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(pem)
        return ssl._ssl._test_decode_cert(path)  # noqa: SLF001  (CPython's own decoder; no extra package on the Pi)
    finally:
        os.unlink(path)


def fetch(host, port, timeout=8, cafile=None):
    """Returns (cert dict, verify_error or None). Raises OSError when the site can't be reached."""
    ctx = ssl.create_default_context(cafile=cafile)
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            with ctx.wrap_socket(s, server_hostname=host) as t:
                return t.getpeercert(), None
    except ssl.SSLCertVerificationError as e:
        err = e.verify_message or str(e)
    raw = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    raw.check_hostname = False
    raw.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as s:
        with raw.wrap_socket(s, server_hostname=host) as t:
            der = t.getpeercert(binary_form=True)
    return _decode_der(der), err


def parse_target(target):
    """'example.com', 'example.com:8443' or 'https://example.com/path' -> (host, port) or None."""
    t = (target or "").strip()
    t = re.sub(r"^https?://", "", t, flags=re.I).split("/", 1)[0]
    host, _, port = t.partition(":")
    port = port or "443"
    if not TARGET.match(host) or host.startswith("-") or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    return host, int(port)


def main(target, cafile=None):
    parsed = parse_target(target)
    if not parsed:
        print("ERROR: target must be a hostname or host:port, e.g. jellyfin.example.com or 192.168.1.3:8920")
        return 2
    host, port = parsed
    print(f"== TLS certificate of {host}:{port}")
    try:
        cert, err = fetch(host, port, cafile=cafile)
    except (OSError, ssl.SSLError) as e:
        print(f"VERDICT: PROBLEM: no TLS connection to {host}:{port}: {e}. "
              f"Try network_check(check=\"port\", target=\"{host}:{port}\") and check=\"dns\"")
        return 1
    lines, verdict = analyze(cert, time.time(), err, host)
    for line in lines:
        print(line)
    print("VERDICT: " + verdict)
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("ERROR: usage: cert_check.py <host[:port]>")
    sys.exit(main(sys.argv[1]))
