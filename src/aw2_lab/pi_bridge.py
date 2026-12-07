"""Run Pi with a loopback listener for the sandbox's single relay socket."""

import asyncio
import sys
from contextlib import closing


async def copy_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        upstream_reader, upstream_writer = await asyncio.open_unix_connection("/relay.sock")
        with closing(upstream_writer), closing(writer):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(copy_stream(reader, upstream_writer))
                tasks.create_task(copy_stream(upstream_reader, writer))
    except* OSError:
        writer.close()


async def main() -> int:
    async with await asyncio.start_server(connect, "127.0.0.1", int(sys.argv[1])):
        process = await asyncio.create_subprocess_exec(*sys.argv[2:])
        code = await process.wait()
        return code if code >= 0 else 128 - code


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
