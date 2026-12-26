"""Egress proxy: yalnızca izinli host'ların 443 portuna CONNECT kabul eder; gerisini reddeder ve loglar."""
import asyncio
import os

ALLOWED = {h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()}


async def pipe(r, w):
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
    except OSError:
        pass
    finally:
        w.close()


async def handle(r, w):
    try:
        head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 15)
        method, target, *_ = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
        host, _, port = target.rpartition(":")
        if method != "CONNECT" or host.lower() not in ALLOWED or port != "443":
            print(f"RED {method} {target[:200]}", flush=True)
            w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await w.drain()
            return w.close()
        ur, uw = await asyncio.wait_for(asyncio.open_connection(host, 443), 20)
        w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await w.drain()
        await asyncio.gather(pipe(r, uw), pipe(ur, w))
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
        w.close()


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", 8080)
    print("izinli: " + ", ".join(sorted(ALLOWED)), flush=True)
    async with server:
        await server.serve_forever()


asyncio.run(main())
