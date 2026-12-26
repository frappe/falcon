"""Decides which web pages may run code, from the origin their requests carry."""
import asyncio
import ipaddress
import socket
import time
from urllib.parse import urlsplit

import httpx

from . import config

# Seconds a site gets for each step of its answer, and for all of it.
STEP_TIMEOUT = 3
SITE_TIMEOUT = 9

# Seconds a Frappe site is remembered, as a page opens a session for each run, and how many are.
REMEMBER_TIME = 300
MAX_REMEMBERED = 1000

# When to forget each remembered origin.
remembered = {}

# Reserved names that nobody can register on the internet.
LOCAL_DOMAINS = ("localhost", "local", "test")

# IPv6 addresses that end in the IPv4 address they lead to.
NAT64 = ipaddress.ip_network("64:ff9b::/96")


async def is_allowed_origin(origin):
    """Local development, Falcon's own demo and Frappe sites may run code."""
    try:
        url = urlsplit(origin)
        host, port = url.hostname or "", url.port
    except ValueError:
        return False
    if url.scheme not in ("http", "https") or not host:
        return False
    if origin in config.get_allowed_origins() or host == "falcon.frappe.io":
        return True
    # Every Frappe Cloud v2 site has an address like acme.bom.frappe.cloud.
    if host.endswith(".frappe.cloud") or is_local(host):
        return True
    if remembered.get(origin, 0) > time.monotonic():
        return True

    try:
        headers = await asyncio.wait_for(get_site_headers(url.scheme, host, port), SITE_TIMEOUT)
    except Exception as e:
        print(f"Error validating origin {origin!r}: {e!r}", flush=True)
        return False

    if is_frappe_site(headers):
        if len(remembered) >= MAX_REMEMBERED:
            remembered.clear()
        remembered[origin] = time.monotonic() + REMEMBER_TIME
        return True
    print(f"Rejected origin {origin!r}, server header: {headers.get('server', '')}", flush=True)
    return False


def is_local(host):
    """A page on the visitor's own computer or network."""
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return host.rsplit(".", 1)[-1] in LOCAL_DOMAINS


async def get_site_headers(scheme, host, port):
    """Asks the site for its home page and returns only the headers.

    The caller chose the host, so it must not lead to a private address, and its
    response body is never read. The request goes to the address that was
    checked, as a second lookup of the name could give another one.
    """
    suffix = f":{port}" if port else ""
    error = None
    async with httpx.AsyncClient(timeout=STEP_TIMEOUT, trust_env=False) as client:
        for address in await get_public_addresses(host):
            try:
                async with client.stream(
                    "GET", f"{scheme}://{in_url(address)}{suffix}/",
                    headers={"Host": in_url(host) + suffix},
                    extensions={"sni_hostname": host},
                ) as response:
                    return response.headers
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                error = e
    raise error


def in_url(host):
    return f"[{host}]" if ":" in host else host


async def get_public_addresses(host):
    """Returns the addresses of a host, IPv4 first as not every server has IPv6."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    addresses = [info[4][0] for info in infos]
    for address in addresses:
        if not is_public(address):
            raise ValueError(f"{host} leads to the private address {address}")
    return sorted(set(addresses), key=lambda address: ":" in address)


def is_public(address):
    ip = ipaddress.ip_address(address)
    if ip in NAT64:
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


def is_frappe_site(headers):
    """Frappe Cloud v1 names itself in the Server header. Behind another proxy, such as a site
    on its own domain, that header is the proxy's and Frappe's request id is what is left."""
    return "Frappe Cloud" in headers.get("server", "") or "x-frappe-request-id" in headers
