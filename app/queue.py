"""Redis connection and the minimal job queue.

Only job IDs travel through Redis; audio/image files stay on disk under
``data/storage/``.
"""

from flask import current_app
from redis import Redis

QUEUE_KEY = "piper:jobs:queue"

# BRPOP blocks server-side for DEQUEUE_TIMEOUT seconds. The socket read
# timeout must be longer, otherwise redis-py raises TimeoutError on an idle
# queue (and an item popped at the boundary could be lost).
DEQUEUE_TIMEOUT = 5
SOCKET_TIMEOUT = 10


def get_redis() -> Redis:
    injected = current_app.config.get("REDIS_CLIENT")
    if injected is not None:
        return injected
    client = current_app.extensions.get("redis")
    if client is None:
        client = Redis.from_url(
            current_app.config["REDIS_URL"],
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=SOCKET_TIMEOUT,
        )
        current_app.extensions["redis"] = client
    return client


def enqueue_job(job_id: str) -> None:
    get_redis().lpush(QUEUE_KEY, job_id)


def dequeue_job(timeout: int = DEQUEUE_TIMEOUT) -> str | None:
    item = get_redis().brpop(QUEUE_KEY, timeout=timeout)
    if not item:
        return None
    return item[1]
