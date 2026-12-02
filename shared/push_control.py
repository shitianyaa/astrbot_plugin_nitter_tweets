"""The subscription check's stop signal at the platform boundary."""

from collections.abc import Callable
from contextvars import ContextVar
import inspect


class PushStopped(BaseException):
    """Unwind a subscription check without entering delivery fallback."""


platform_checkpoint: ContextVar[Callable[..., None] | None] = ContextVar(
    "subscription_platform_checkpoint", default=None
)
platform_tweet_ids: ContextVar[tuple[str, ...]] = ContextVar(
    "subscription_platform_tweet_ids", default=()
)
platform_chunk_completed: ContextVar[Callable | None] = ContextVar(
    "subscription_platform_chunk_completed", default=None
)
platform_submitting: ContextVar[Callable | None] = ContextVar(
    "subscription_platform_submitting", default=None
)
platform_wait: ContextVar[Callable | None] = ContextVar(
    "subscription_platform_wait", default=None
)


async def before_platform_send() -> None:
    checkpoint = platform_checkpoint.get()
    if checkpoint is not None:
        checkpoint(submission=False)
    if submitting := platform_submitting.get():
        await submitting(platform_tweet_ids.get())
    if checkpoint is not None:
        checkpoint(submission=True)


async def send_platform_chunk(status_ids: tuple[str, ...], send, *, receipt):
    """Keep chunk progress available if a later submission is stopped."""
    token = platform_tweet_ids.set(status_ids)
    try:
        outcome = await send()
        if completed := platform_chunk_completed.get():
            result = completed(receipt(status_ids, outcome))
            if inspect.isawaitable(result):
                await result
        return outcome
    finally:
        platform_tweet_ids.reset(token)


async def wait_before_platform_retry(seconds: float, sleeper) -> None:
    wait = platform_wait.get()
    if wait is None:
        await sleeper(seconds)
    else:
        await wait(seconds)
