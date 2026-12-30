"""Fixed HTTPS CONNECT destinations. TLS terminates in the calling service."""
import asyncio
from contextlib import suppress
import sys


def destination(line, role):
    hosts = {"admin": ("github.com", "api.github.com"), "worker": ("api.github.com",)}
    for host in hosts[role]:
        if line == f"CONNECT {host}:443 HTTP/1.1\r\n".encode():
            return host
    return None


async def pipe(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def serve(client, reply, role):
    upstream = None
    try:
        async with asyncio.timeout(60):
            async with asyncio.timeout(5):
                host = destination(await client.readline(), role)
                if not host:
                    reply.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                    await reply.drain()
                    return
                # Discard all proxy headers. Never forward or log them.
                await client.readuntil(b"\r\n\r\n")
                remote, upstream = await asyncio.open_connection(host, 443)
            reply.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await reply.drain()
            tasks = [asyncio.create_task(pipe(client, upstream)),
                     asyncio.create_task(pipe(remote, reply))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        for writer in (reply, upstream):
            if writer:
                writer.close()
                with suppress(OSError, TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), timeout=1)


async def main(role):
    if role not in ("admin", "worker"):
        raise ValueError
    server = await asyncio.start_server(
        lambda r, w: serve(r, w, role), "0.0.0.0", 8080, limit=8192
    )
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
