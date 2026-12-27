"""When a family bot's run on a handoff fails, ask the default bot to diagnose.

A handoff (``bridge.dispatch_handoff``) is posted once per stall. If the bot it
names runs out of quota halfway, nothing retries: on 2026-12-26 the first real
one ended that way after eight minutes. This module re-reads the bridge's own
recent handoffs and, for one whose run failed, posts one diagnosis-only request
to the default bot.

What counts as failed, from how dispatch_beam marks a request:

* 🚦 without 👀 from that bot: refused by its hourly cap, and never replayed.
  (With 👀 the run was accepted once, and is judged as below.)
* ❌ from that bot AND its thread's last end notice says the run failed or was
  reaped. ❌ alone is not enough: a run stopped with ``!d stop`` gets one too.
  The notice can trail the reaction, so a ❌ without one is looked at again on
  the next pass.

It stays out when a person has written in the thread: they are dealing with it.

Not covered: a run whose bot died without marking the request, and a failed run
of the default bot itself, which has no one to fall back to.

State is Discord's own history plus one row per request, written BEFORE the
send: a crash in between loses that one diagnosis rather than starting a second
run. The row is released only when the send is known to have failed. The text is built from the
repository and PR number in the bridge's own message, validated again.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
import discord

from bridge.cache import BridgeCache
from bridge.dispatch_handoff import HandoffConfig, handoff_pr
from bridge.tasks import cancel_tasks, create_logged_task

log = logging.getLogger(__name__)

SWEEP_INTERVAL_SECONDS = 120.0
LOOKBACK = timedelta(hours=24)

ACCEPTED_EMOJI = "👀"
FAILED_EMOJI = "❌"
REFUSED_EMOJI = "🚦"

# The line dispatch_beam ends a run with (lib/dispatch/discord/render.ex).
_END_NOTICE_RE = re.compile(r"^(❌ run failed|⏱ reaped|🛑 stopped|✅ finished)", re.MULTILINE)
_FAILED_NOTICES = frozenset({"❌ run failed", "⏱ reaped"})


def fallback_text(repo: str, number: int, config: HandoffConfig) -> str:
    """The request to the default bot. Fixed text around a validated PR."""
    return (
        f"{config.mention} An agent was asked to look at a stalled draft PR, "
        f"{repo}#{number}, and its run ended without finishing.\n"
        f"https://github.com/{repo}/pull/{number}\n"
        "Please find out why its CI is failing and what would fix it. Diagnose "
        "only: do not push to its branch. The earlier run may have left "
        "uncommitted work in that PR's worktree: do not change, commit, move or "
        "delete it, and say in your diagnosis what is there. Leave the diagnosis "
        "as a comment on the PR. Do not merge it or mark it ready.\n"
        "(Sent by the Discord bridge. Only the repository and PR number vary; "
        "the rest is fixed text.)"
    )


async def _reacted(message: Any, emoji: str, user_id: int) -> bool:
    for reaction in message.reactions:
        if str(reaction.emoji) == emoji:
            async for user in reaction.users():
                if user.id == user_id:
                    return True
    return False


async def _run_failed(message: Any, user_id: int, fetch_thread: Any) -> bool:
    """True when ``user_id``'s run on ``message`` is known to have failed."""
    refused = await _reacted(message, REFUSED_EMOJI, user_id) and not await _reacted(
        message, ACCEPTED_EMOJI, user_id
    )
    if not refused and not await _reacted(message, FAILED_EMOJI, user_id):
        return False
    # A thread started from a message has that message's id. A refused request
    # has none unless a person opened it.
    try:
        thread = await fetch_thread(message.id)
    except discord.NotFound:
        return refused
    notice = None
    async for post in thread.history(limit=None, oldest_first=False):
        if not post.author.bot:
            return False
        if notice is None and post.author.id == user_id:
            found = _END_NOTICE_RE.findall(post.content or "")
            notice = found[-1] if found else None
    return refused or notice in _FAILED_NOTICES


class FailedRunWatcher:
    """Sweeps the family channels for handoffs whose run failed."""

    def __init__(
        self,
        cache: BridgeCache,
        config: HandoffConfig,
        default_channel: Any,
        family_channels: Mapping[str, Any],
        *,
        self_id: int,
        fetch_thread: Any,
        interval: float = SWEEP_INTERVAL_SECONDS,
    ) -> None:
        self.cache = cache
        self.config = config
        self.default_channel = default_channel
        self.self_id = self_id
        self.fetch_thread = fetch_thread
        self.interval = interval
        self._task: asyncio.Task | None = None
        # A route to the default bot itself has nobody to fall back to.
        self.watched = {
            family: (channel, config.family_routes[family].user_id)
            for family, channel in family_channels.items()
            if config.family_routes[family].user_id != config.user_id
        }

    async def start(self) -> None:
        self._task = create_logged_task(self._loop(), name="handoff-failed-run-watcher")

    async def stop(self) -> None:
        await cancel_tasks(self._task)

    async def _loop(self) -> None:
        while True:
            await self.sweep()
            await asyncio.sleep(self.interval)

    async def sweep(self) -> None:
        """One pass. A problem with one channel or request never stops the rest."""
        after = datetime.now(UTC) - LOOKBACK
        for family, (channel, user_id) in self.watched.items():
            try:
                messages = [
                    m async for m in channel.history(
                        limit=None, after=after, oldest_first=False
                    )
                    if m.author.id == self.self_id
                ]
            except Exception as exc:  # noqa: BLE001 - retried next sweep
                log.warning("Failed-run watcher: cannot read the %s channel: %r", family, exc)
                continue
            for message in messages:
                try:
                    await self._check(message, user_id)
                except Exception as exc:  # noqa: BLE001 - retried next sweep
                    log.warning("Failed-run watcher: request %s: %r", message.id, exc)

    async def _check(self, message: Any, user_id: int) -> None:
        pr = handoff_pr(message.content, user_id, self.config.owners)
        if pr is None:
            return
        key = f"handoff_fallback:{message.id}"
        if await self.cache.get_kv(key):
            return
        if not await _run_failed(message, user_id, self.fetch_thread):
            return
        await self.cache.set_kv(key, "claimed")
        try:
            await self.default_channel.send(
                content=fallback_text(*pr, self.config),
                # If a send reported as failed did land, the retry on the next
                # sweep returns that copy (Discord keeps nonces for minutes).
                nonce=f"hf{message.id}",
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, replied_user=False,
                    users=[discord.Object(id=self.config.user_id)],
                ),
            )
        except discord.DiscordServerError:
            raise  # a 5xx may follow a post that landed: keep the claim
        except (discord.HTTPException, aiohttp.ClientConnectorError):
            await self.cache.set_kv(key, "")
            raise
        log.info("Failed-run watcher: %s#%d handed to the default bot for a diagnosis", *pr)
