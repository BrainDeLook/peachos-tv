"""Read-only DNS-SD discovery. A TV announcement does not imply ADB is enabled."""
import asyncio
import ipaddress
import subprocess
from dataclasses import dataclass

from core import wifi_services

REMOTE = '_androidtvremote2._tcp.local.'
ADB = '_adb._tcp.local.'
TLS = '_adb-tls-connect._tcp.local.'
MAX_SERVICES = 64


@dataclass(frozen=True)
class TvChoice:
    address: str
    name: str = ''
    adb_announced: bool = False

    @property
    def label(self):
        status = 'ADB обнаружен' if self.adb_announced else 'Проверьте отладку на ТВ'
        return f'{self.name + " · " if self.name else ""}{self.address} · {status}'


async def local_services(seconds):
    from zeroconf import Error, IPVersion, ServiceStateChange
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

    records = {}
    pending = {}

    try:
        resolver = AsyncZeroconf(ip_version=IPVersion.All)
    except OSError:
        # Some Windows installations have IPv6 disabled at the adapter or OS level.
        resolver = AsyncZeroconf(ip_version=IPVersion.V4Only)
    async with resolver as dns:
        async def resolve(service, name):
            try:
                info = await dns.async_get_service_info(service, name, timeout=900)
            except (Error, OSError):
                return
            if info is None:
                return
            label = info.properties.get(b'fn') or info.properties.get(b'md')
            label = label.decode('utf-8', 'replace') if label else name.removesuffix('.' + service)
            label = ''.join(char for char in ' '.join(label.split()) if char.isprintable())[:80]
            records[service, name] = [(host, service, info.port, label)
                                      for host in info.parsed_addresses()[:8] if '%' not in host]

        def changed(zeroconf, service_type, name, state_change):
            key = service_type, name
            if state_change == ServiceStateChange.Removed:
                records.pop(key, None)
                if task := pending.pop(key, None):
                    task.cancel()
                return
            if key in pending:
                return
            if key in records or len(records.keys() | pending.keys()) < MAX_SERVICES:
                def resolved(task):
                    if pending.get(key) is task:
                        pending.pop(key)
                    if not task.cancelled():
                        task.result()

                pending[key] = asyncio.create_task(resolve(*key))
                pending[key].add_done_callback(resolved)

        browser = AsyncServiceBrowser(dns.zeroconf, [REMOTE, ADB, TLS], handlers=[changed])
        try:
            await asyncio.sleep(seconds)
        finally:
            await browser.async_cancel()
            tasks = tuple(pending.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    return [record for items in records.values() for record in items]


def tv_choices(records, endpoints):
    names = {}
    addresses = {}
    for host, service, port, label in records:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local:
            continue
        endpoint_host = str(ip) if ip.version == 4 else f'[{ip}]'
        if service == REMOTE and ip.version == 4:
            names[endpoint_host] = label
        elif service in (ADB, TLS) and 1 <= port <= 65535:
            addresses.setdefault(endpoint_host, set()).add(f'{endpoint_host}:{port}')
    for endpoint in endpoints:
        host = endpoint.rsplit(':', 1)[0]
        addresses.setdefault(host, set()).add(endpoint)
    return tuple(TvChoice(endpoint, names.get(host, ''), True)
                 for host, ports in sorted(addresses.items()) for endpoint in sorted(ports)) + tuple(
                     TvChoice(host, names[host]) for host in sorted(names.keys() - addresses.keys()))


def find_tvs(adb, seconds=2.0):
    async def search():
        try:
            from zeroconf import Error
        except ImportError:
            return ()
        try:
            return await local_services(seconds)
        except (Error, OSError, RuntimeError):
            return ()

    async def adb_advertisements():
        try:
            return await asyncio.to_thread(wifi_services, adb)
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            return ()

    async def scan():
        records, endpoints = await asyncio.gather(search(), adb_advertisements())
        return tv_choices(records, endpoints)

    return asyncio.run(scan())
