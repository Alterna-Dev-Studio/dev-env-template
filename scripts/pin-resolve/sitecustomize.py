"""Resolve chosen host:port pairs to other addresses, so a process takes Taiga's public path.

`dv doctor` puts this directory on PYTHONPATH and sets DV_PIN_HOSTS for the processes it
starts (taiga-session, the Taiga MCP launcher and the pytaiga-mcp server they exec). Python
imports `sitecustomize` at startup, so the pin reaches every Python process in the chain.

DV_PIN_HOSTS holds `host:port=address:port` pairs separated by `;`, with IPv6 addresses in
brackets, e.g. `taiga.example:443=203.0.113.7:443;taiga.example:80=[2001:db8::7]:80`. It
names hosts and addresses only, never secrets. Only those exact host:port lookups change;
URLs, the Host header, TLS SNI and certificate checks keep the real host name.

Doctor itself uses `pinned(mapping)`, which installs the same rule in the current process
and restores the original resolver on exit.
"""
import contextlib
import os
import socket


def split(text):
    """(host, port) from `host:port` or `[v6]:port`."""
    text = text.strip()
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        port = rest.removeprefix(":")
    else:
        host, _, port = text.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"expected host:port, not {text!r}")
    return host.lower(), int(port)


def parse(text):
    """{(host, port): (address, port)} from a DV_PIN_HOSTS value."""
    mapping = {}
    for pair in text.split(";"):
        if pair.strip():
            source, _, target = pair.partition("=")
            mapping[split(source)] = split(target)
    return mapping


def format_pins(mapping):
    """The DV_PIN_HOSTS value for a mapping; the inverse of parse()."""
    def join(host, port):
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return ";".join(f"{join(*source)}={join(*target)}" for source, target in mapping.items())


def wrap(mapping, original):
    def getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        try:
            number = int(port) if port is not None else None
        except (TypeError, ValueError):
            number = None
        target = mapping.get((str(name).lower(), number)) if name is not None else None
        if target:
            return original(target[0], target[1], *args, **kwargs)
        return original(host, port, *args, **kwargs)
    return getaddrinfo


@contextlib.contextmanager
def pinned(mapping):
    """Pin `mapping` in this process until the block ends, even when it raises."""
    original = socket.getaddrinfo
    socket.getaddrinfo = wrap(dict(mapping), original)
    try:
        yield
    finally:
        socket.getaddrinfo = original


if os.environ.get("DV_PIN_HOSTS"):
    socket.getaddrinfo = wrap(parse(os.environ["DV_PIN_HOSTS"]), socket.getaddrinfo)
