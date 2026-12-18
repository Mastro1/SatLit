"""Try IPv4 addresses before IPv6 for every connection in this process.

Python connects to resolved addresses one by one. On networks that advertise
IPv6 but don't route it, each IPv6 address costs a ~21s connect timeout before
IPv4 is tried (ee.Initialize hit 13 of them: ~270s). IPv6 stays as a fallback,
so IPv6-only networks are unaffected.
"""
import socket

_getaddrinfo = socket.getaddrinfo


def _ipv4_first(*args, **kwargs):
    # sorted() is stable: the resolver's order is kept within each family.
    return sorted(_getaddrinfo(*args, **kwargs), key=lambda r: r[0] != socket.AF_INET)


def prefer_ipv4():
    """Idempotent: safe under Streamlit's module reloads."""
    socket.getaddrinfo = _ipv4_first


if __name__ == "__main__":
    prefer_ipv4()
    fams = [r[0] for r in socket.getaddrinfo("localhost", 80, type=socket.SOCK_STREAM)]
    assert fams == sorted(fams, key=lambda f: f != socket.AF_INET), fams
    print("ok", [f.name for f in fams])
