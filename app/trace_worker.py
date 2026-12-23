"""Standalone Redis Streams consumer for durable asynchronous trace writes."""
import asyncio
import os

from .main import RDB, trace_worker


def main():
    if RDB is None:
        raise RuntimeError("REDIS_URL is required by the trace worker")
    if not os.getenv("DATABASE_URL"):
        raise RuntimeError("DATABASE_URL is required by the trace worker")
    asyncio.run(trace_worker())


if __name__ == "__main__":
    main()
