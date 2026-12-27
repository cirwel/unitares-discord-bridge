import asyncio
import logging
import logging.handlers
import os
from datetime import datetime, timezone

import discord
from discord.ext import commands

from bridge.config import (
    DISCORD_TOKEN, GUILD_ID, GOVERNANCE_URL, ANIMA_URL,
    GOVERNANCE_TOKEN, ANIMA_TOKEN, GOVERNANCE_OPERATOR_TOKEN,
    EVENT_POLL_INTERVAL, HUD_UPDATE_INTERVAL, SENSOR_POLL_INTERVAL, DB_PATH,
    SELF_ITERATION_ENABLED, SELF_ITERATION_POLL_INTERVAL,
    CLASS_ROUTING_ENABLED, LEASE_PLANE_PHASE_B_CHANNEL_ID,
    RESIDENT_FINDING_CHANNELS, SYNC_CHANNEL_TOPICS,
    DIGEST_ENABLED, DIGEST_INTERVAL, DIGEST_WINDOW, DIGEST_CHECK_INTERVAL,
    DIGEST_RELATIONAL_THRESHOLD, LUMEN_OFFLINE_MENTION,
    AGENT_TAGS_TTL_SECONDS, AGENT_TAGS_NONRESIDENT_TTL_SECONDS,
    AGENT_TAGS_FAILURE_TTL_SECONDS, RESIDENT_AGENT_TAGS, EMBODIED_STATE_CHANNEL,
    BRIDGE_LOG_PATH,
    DISPATCH_HANDOFF_CHANNEL_ID, DISPATCH_HANDOFF_MENTION, DISPATCH_HANDOFF_REPO_OWNERS,
    DISPATCH_HANDOFF_BACKUP_FAMILY,
    DISPATCH_HANDOFF_FAMILY_ROUTES,
    DISPATCH_HANDOFF_VIGIL_AGENT_UUID,
)
from bridge.dispatch_fallback import FailedRunWatcher
from bridge.dispatch_handoff import (
    HandoffConfig,
    HandoffRoute,
    parse_config as parse_handoff_config,
    parse_vigil_agent_uuid,
)
from bridge.agent_labels import AgentLabelCache
from bridge.agent_tags import AgentTagResolver
from bridge.cache import BridgeCache, FindingDeliveryCache
from bridge.mcp_client import GovernanceClient, AnimaClient
from bridge.server_setup import ensure_server_structure
from bridge.event_poller import EventPoller
from bridge.hud import HUDUpdater
from bridge.lumen import LumenPoller
from bridge.iterations import LumenIterationPoller
from bridge.digest import LumenDigestPoller
from bridge.acks import setup_acks
from bridge.commands import setup_commands
from bridge.ws_events import WSEventSubscriber

_LOG_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"
_log_handler: logging.Handler | None = None


def configure_logging(log_path: str = "") -> logging.Handler:
    """Install the bridge's single root log handler and return it.

    ``log_path`` set: a WatchedFileHandler on that path, which notices when
    newsyslog renames the file and reopens the path, so the live log keeps
    filling after rotation. Unset: stderr, as before.

    httpx logs every request at INFO ("HTTP Request: ... 200 OK"); that was
    96% of the log (304,740 of 316,327 lines). Its failures still surface
    through our own warnings, so keep only its WARNING and above.

    Safe to call again: the handler this function installed last is replaced,
    never stacked.
    """
    global _log_handler
    root = logging.getLogger()
    if _log_handler is not None:
        root.removeHandler(_log_handler)
        _log_handler.close()
    if log_path:
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        handler: logging.Handler = logging.handlers.WatchedFileHandler(log_path)
    else:
        handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    _log_handler = handler
    return handler


configure_logging(BRIDGE_LOG_PATH)
log = logging.getLogger("bridge")


class BridgeBot(commands.Bot):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._shutdown_started = False

    async def close(self) -> None:
        if not self._shutdown_started:
            self._shutdown_started = True
            await shutdown_bridge()
        await super().close()

    async def on_command_error(self, context, exception) -> None:
        # Text that merely looks like a command (another bot's prefix, a typo)
        # is not ours to answer. discord.py's default handler logs a full
        # traceback for every one of them, which buried real errors in noise.
        if isinstance(exception, commands.CommandNotFound):
            log.debug("Ignoring text command the bridge does not own: %s", exception)
            return
        await super().on_command_error(context, exception)


intents = discord.Intents.default()
intents.message_content = True
# Every operator command is a slash command (bridge/commands.py); the bridge
# registers no text commands. A "!" prefix only made it parse other bots'
# traffic: dispatch_beam's "!d ..." messages each raised CommandNotFound "d".
# Answer an explicit @mention only, so shared prefixes never reach this bot.
bot = BridgeBot(command_prefix=commands.when_mentioned, intents=intents)

gov_client = GovernanceClient(
    GOVERNANCE_URL,
    token=GOVERNANCE_TOKEN,
    operator_token=GOVERNANCE_OPERATOR_TOKEN,
)
anima_client = AnimaClient(ANIMA_URL, token=ANIMA_TOKEN)

cache: BridgeCache | None = None
event_poller: EventPoller | None = None
ws_subscriber: WSEventSubscriber | None = None
hud_updater: HUDUpdater | None = None
lumen_poller: LumenPoller | None = None
iteration_poller: LumenIterationPoller | None = None
digest_poller: LumenDigestPoller | None = None
failed_run_watcher: FailedRunWatcher | None = None
audit_channel: discord.TextChannel | None = None
_initialized: bool = False


def _load_handoff_config() -> HandoffConfig | None:
    """Parse module-level dispatch handoff settings; log why when disabled."""
    cfg = parse_handoff_config(
        DISPATCH_HANDOFF_CHANNEL_ID,
        DISPATCH_HANDOFF_MENTION,
        DISPATCH_HANDOFF_REPO_OWNERS,
        DISPATCH_HANDOFF_VIGIL_AGENT_UUID,
        DISPATCH_HANDOFF_FAMILY_ROUTES,
        DISPATCH_HANDOFF_BACKUP_FAMILY,
    )
    if cfg is not None:
        return cfg
    valid_vigil_uuid, _ = parse_vigil_agent_uuid(DISPATCH_HANDOFF_VIGIL_AGENT_UUID)
    if not valid_vigil_uuid:
        log.warning(
            "BRIDGE_DISPATCH_HANDOFF_VIGIL_AGENT_UUID is malformed — dispatch "
            "handoff disabled (expected a canonical UUID or unset)"
        )
    elif (
        DISPATCH_HANDOFF_CHANNEL_ID
        or DISPATCH_HANDOFF_MENTION
        or DISPATCH_HANDOFF_REPO_OWNERS
        or DISPATCH_HANDOFF_VIGIL_AGENT_UUID
        or DISPATCH_HANDOFF_FAMILY_ROUTES
        or DISPATCH_HANDOFF_BACKUP_FAMILY
    ):
        log.warning(
            "Dispatch handoff settings are incomplete or malformed — handoff "
            "disabled (need a channel id, one <@user> mention and repo owners; "
            "family routes, if set, as family=channel_id:user_id; a backup family, "
            "if set, with a route to another bot than the default)"
        )
    return None


async def _is_other_bot(ch: discord.TextChannel, user_id: int) -> bool:
    """True when ``user_id`` is another bot that can read ``ch``; False if unknown.

    Looked up as a server member, not a Discord user: an account that has left
    the server still exists, but a mention of it starts nothing.
    """
    try:
        target = await asyncio.wait_for(ch.guild.fetch_member(user_id), timeout=5.0)
        return (
            bool(target.bot)
            and (bot.user is None or target.id != bot.user.id)
            and bool(ch.permissions_for(target).view_channel)
        )
    except Exception as exc:  # noqa: BLE001 - unverifiable target disables it
        log.warning("Dispatch handoff: could not look up the mentioned bot: %r", exc)
        return False


async def _resolve_family_channels(
    cfg: HandoffConfig, alerts_ch: discord.TextChannel | None
) -> dict[str, discord.TextChannel]:
    """Channels of the family routes that are usable now.

    Same checks as the default route. A route that fails one is left out, so
    its PRs go to the default bot.
    """
    async def check(family: str, route: HandoffRoute):
        ch = bot.get_channel(route.channel_id)
        if (
            not isinstance(ch, discord.TextChannel)
            or (alerts_ch is not None and ch.id == alerts_ch.id)
            # A post refused for permissions is dropped, not rerouted.
            or not ch.permissions_for(ch.guild.me).send_messages
            or not await _is_other_bot(ch, route.user_id)
        ):
            log.warning("Dispatch handoff: %s route unusable — using the default bot", family)
            return None
        log.info("Dispatch handoff: %s PRs go to #%s (%d)", family, ch.name, ch.id)
        return family, ch

    # Together, so three slow lookups cost the startup one timeout, not three.
    found = await asyncio.gather(*(check(f, r) for f, r in cfg.family_routes.items()))
    return dict(item for item in found if item is not None)


@bot.event
async def on_ready():
    global cache, event_poller, ws_subscriber, hud_updater, lumen_poller, iteration_poller, digest_poller, failed_run_watcher, audit_channel, _initialized

    if _initialized:
        log.info("Reconnected as %s (skipping re-init)", bot.user)
        return

    log.info("Bridge online as %s", bot.user)
    guild = bot.get_guild(GUILD_ID)
    if not guild:
        log.error("Guild %d not found", GUILD_ID)
        return

    # Open persistent HTTP clients before fetching the taxonomy so the HTTP
    # client is ready (ensure_server_structure is Discord-only and doesn't
    # need them).
    await gov_client.open()
    await anima_client.open()

    # Mint this process-instance's governance identity (declared lineage to
    # the previous instance via the sidecar file). Best-effort: an unbound
    # bridge still works, it just polls anonymously.
    identity_path = os.path.join(
        os.path.dirname(DB_PATH) or "data", "governance_identity.json",
    )
    await gov_client.onboard(identity_path)

    # Fetch the violation taxonomy before creating channels so the VIOLATIONS
    # category is populated (if class routing is enabled). Best-effort — a
    # missing taxonomy just skips the violations category.
    taxonomy = None
    if CLASS_ROUTING_ENABLED:
        taxonomy = await gov_client.fetch_taxonomy()
        if taxonomy:
            log.info(
                "Class routing enabled — %d classes loaded from governance",
                len(taxonomy.get("classes") or []),
            )
        else:
            log.warning("Class routing enabled but taxonomy fetch failed")

    channels = await ensure_server_structure(
        guild,
        taxonomy=taxonomy,
        resident_channels=RESIDENT_FINDING_CHANNELS,
        sync_topics=SYNC_CHANNEL_TOPICS,
    )
    log.info("Server structure ready: %d channels", len(channels))

    # Open the SQLite cache for event cursors, HUD state, etc.
    os.makedirs(os.path.dirname(DB_PATH) or "data", exist_ok=True)
    cache = BridgeCache(DB_PATH)
    await cache.__aenter__()

    # Start the event poller if all required channels exist
    activity_ch = channels.get("activity")
    signals_ch = channels.get("signals")
    alerts_ch = channels.get("alerts")
    residents_ch = channels.get("residents")
    audit_channel = channels.get("audit-log")

    # Residents with a channel of their own (Sentinel, Doctor) — their findings
    # go there instead of the shared #residents feed. A key whose channel is
    # missing just falls back, so a partial map is safe.
    resident_channels: dict[str, discord.TextChannel] = {
        key: ch
        for key in RESIDENT_FINDING_CHANNELS
        if isinstance(ch := channels.get(key), discord.TextChannel)
    }

    # Dispatch handoff: off unless all required settings (and optional Vigil
    # UUID, if set) parse AND the channel is a text channel this bot can see.
    # Looked up by id; the operator names it.
    handoff_config = _load_handoff_config()
    handoff_ch: discord.TextChannel | None = None
    handoff_family_chs: dict[str, discord.TextChannel] = {}
    if handoff_config is not None:
        ch = bot.get_channel(handoff_config.channel_id)
        if not isinstance(ch, discord.TextChannel):
            log.warning(
                "BRIDGE_DISPATCH_HANDOFF_CHANNEL_ID=%d resolved to %r; expected "
                "TextChannel — dispatch handoff disabled",
                handoff_config.channel_id, ch,
            )
            handoff_config = None
        elif alerts_ch is not None and ch.id == alerts_ch.id:
            # #alerts posts jump the send queue and may evict routine embeds;
            # a handoff must never push out the finding it is about.
            log.warning("Dispatch handoff channel is #alerts — dispatch handoff disabled")
            handoff_config = None
        else:
            # The mention must be a bot other than this one: a person's id
            # would ping them on every stalled PR, and our own would address
            # ourselves. Checked last and bounded, so a slow lookup for an
            # optional feature cannot hold up the event feeds for long.
            if await _is_other_bot(ch, handoff_config.user_id):
                handoff_ch = ch
                handoff_family_chs = await _resolve_family_channels(handoff_config, alerts_ch)
                log.info(
                    "Dispatch handoff enabled: stalled draft PRs under %s go to #%s (%d) "
                    "(provenance gate: %s)",
                    ",".join(sorted(handoff_config.owners)), ch.name, ch.id,
                    handoff_config.vigil_agent_uuid or "unpinned",
                )
            else:
                log.warning(
                    "BRIDGE_DISPATCH_HANDOFF_MENTION does not name another bot in that channel — "
                    "dispatch handoff disabled"
                )
                handoff_config = None

    if activity_ch and signals_ch and alerts_ch:
        # Persisted so a restart cannot re-post findings the WS path already
        # delivered (the REST cursor survives restarts; a memory map does not).
        delivery_cache = FindingDeliveryCache(store=cache)
        # Lumen-family destination for an embodied agent's state chatter.
        embodied_ch = channels.get(EMBODIED_STATE_CHANNEL) if EMBODIED_STATE_CHANNEL else None
        if not isinstance(embodied_ch, discord.TextChannel):
            embodied_ch = None
        event_poller = EventPoller(
            gov_client, cache, activity_ch, signals_ch, alerts_ch,
            EVENT_POLL_INTERVAL,
            audit_channel=audit_channel,
            residents_channel=residents_ch,
            resident_channels=resident_channels,
            delivery_cache=delivery_cache,
            handoff_channel=handoff_ch,
            handoff_config=handoff_config,
            handoff_family_channels=handoff_family_chs,
            tag_resolver=AgentTagResolver(
                gov_client,
                ttl=AGENT_TAGS_TTL_SECONDS,
                nonresident_ttl=AGENT_TAGS_NONRESIDENT_TTL_SECONDS,
                failure_ttl=AGENT_TAGS_FAILURE_TTL_SECONDS,
                resident_tags=RESIDENT_AGENT_TAGS,
            ),
            embodied_channel=embodied_ch,
        )
        await event_poller.start()
        log.info(
            "Event poller started (resident channels: %s; embodied state: %s)",
            ", ".join(f"#{k}" for k in resident_channels) or "none",
            f"#{EMBODIED_STATE_CHANNEL}" if embodied_ch else "signals",
        )

        # Build the per-class channel map for the WS subscriber. Keys are
        # class ids (e.g. "INT"), values are Discord TextChannel objects.
        # Empty dict when class routing is disabled — events then post only
        # to #activity/#signals, with no class mirror.
        class_channels: dict[str, discord.TextChannel] = {}
        if taxonomy:
            for cls in taxonomy.get("classes") or []:
                if cls.get("status") != "active":
                    continue
                cid = cls.get("id")
                if not cid:
                    continue
                ch = channels.get(f"gov-{cid.lower()}")
                if ch is not None:
                    class_channels[cid] = ch

        # Also subscribe to the broadcaster WebSocket for typed governance
        # events (lifecycle_*, knowledge_*, etc.) that the REST /api/events
        # path does not surface. Runs in parallel; either can fail without
        # taking the other down.
        # Operator-managed Phase B transition channel — looked up by ID
        # (not name) because the operator names it. None when env unset.
        phase_b_ch: discord.TextChannel | None = None
        if LEASE_PLANE_PHASE_B_CHANNEL_ID:
            ch = bot.get_channel(LEASE_PLANE_PHASE_B_CHANNEL_ID)
            if isinstance(ch, discord.TextChannel):
                phase_b_ch = ch
            else:
                log.warning(
                    "DISCORD_LEASE_PLANE_PHASE_B_CHANNEL_ID=%d resolved to %r; "
                    "expected TextChannel — Phase B routing disabled",
                    LEASE_PLANE_PHASE_B_CHANNEL_ID,
                    ch,
                )

        ws_subscriber = WSEventSubscriber(
            GOVERNANCE_URL,
            activity_ch,
            signals_ch,
            alerts_ch,
            class_channels=class_channels,
            taxonomy_reverse=(taxonomy or {}).get("reverse") or {},
            lease_plane_phase_b_channel=phase_b_ch,
            gov_client=gov_client,
            resident_channels=resident_channels,
            residents_channel=residents_ch,
            delivery_cache=delivery_cache,
            label_cache=AgentLabelCache(gov_client),
            handoff_channel=handoff_ch,
            handoff_config=handoff_config,
            handoff_family_channels=handoff_family_chs,
        )
        await ws_subscriber.start()
        log.info(
            "WS event subscriber started (class routing: %s; phase-B channel: %s)",
            f"{len(class_channels)} classes" if class_channels else "disabled",
            f"#{phase_b_ch.name} ({phase_b_ch.id})" if phase_b_ch else "disabled",
        )

    # When a bot's run on a handoff fails, another is asked for a diagnosis
    # (bridge/dispatch_fallback.py).
    # Discord answers a history request without this permission with an empty
    # list, not an error, so such a channel would never show a failure.
    readable_chs = {
        family: ch for family, ch in handoff_family_chs.items()
        if ch.permissions_for(ch.guild.me).read_message_history
    }
    for family in sorted(handoff_family_chs.keys() - readable_chs.keys()):
        log.warning("Failed-run watcher: no Read Message History in the %s channel", family)
    backup_ch = handoff_family_chs.get(handoff_config.backup_family) if handoff_config else None
    if handoff_config and handoff_config.backup_family and backup_ch is None:
        log.warning("Failed-run watcher: backup route unusable — default bot has no fallback")
    if backup_ch and handoff_ch and not (
        handoff_ch.permissions_for(handoff_ch.guild.me).read_message_history
    ):
        log.warning("Failed-run watcher: no Read Message History in the default channel")
        backup_ch = None
    if (
        event_poller and handoff_config and handoff_ch and bot.user
        and (readable_chs or backup_ch)
    ):
        failed_run_watcher = FailedRunWatcher(
            cache, handoff_config, handoff_ch, readable_chs,
            self_id=bot.user.id, fetch_thread=bot.fetch_channel,
            backup_channel=backup_ch,
        )
        await failed_run_watcher.start()
        log.info(
            "Failed-run watcher started for: %s",
            ", ".join(sorted(failed_run_watcher.watched)) or "no route",
        )

    # Start the HUD updater if the channel exists
    hud_ch = channels.get("governance-hud")
    if hud_ch:
        hud_updater = HUDUpdater(
            gov_client, cache, hud_ch, HUD_UPDATE_INTERVAL,
            anima_client=anima_client,
        )
        await hud_updater.start()
        log.info("HUD updater started")

    # Start the Lumen poller if both channels exist
    art_ch = channels.get("lumen-art")
    sensor_ch = channels.get("lumen-sensors")
    if art_ch and sensor_ch:
        lumen_poller = LumenPoller(
            anima_client, art_ch, sensor_ch, SENSOR_POLL_INTERVAL,
            offline_mention=LUMEN_OFFLINE_MENTION,
            cache=cache,
        )
        await lumen_poller.start()
        log.info("Lumen poller started")

    # Surface Anima's read-only self-iteration attention projection. Discord
    # acknowledgement is delivery metadata only and never a review signature.
    iterations_ch = channels.get("lumen-iterations")
    if SELF_ITERATION_ENABLED and iterations_ch and cache is not None:
        iteration_poller = LumenIterationPoller(
            anima_client,
            gov_client,
            cache,
            iterations_ch,
            signals_ch,
            alerts_ch,
            SELF_ITERATION_POLL_INTERVAL,
        )
        await iteration_poller.start()
        log.info("Lumen self-iteration attention poller started")

    # Start the Lumen Q&A digest if enabled and its channel exists
    digest_ch = channels.get("lumen-digest")
    if DIGEST_ENABLED and digest_ch and cache is not None:
        digest_poller = LumenDigestPoller(
            anima_client, digest_ch, cache,
            interval=DIGEST_INTERVAL,
            window=DIGEST_WINDOW,
            check_interval=DIGEST_CHECK_INTERVAL,
            relational_nudge_threshold=DIGEST_RELATIONAL_THRESHOLD,
        )
        await digest_poller.start()
        log.info("Lumen digest poller started")

    # Sync the slash command tree
    try:
        await bot.tree.sync()
        log.info("Slash command tree synced")
    except Exception as exc:
        log.error("Failed to sync command tree: %s", exc)

    # Post startup message to audit log
    if audit_channel:
        active = [n for n, c in [("events", event_poller), ("ws", ws_subscriber), ("HUD", hud_updater), ("Lumen", lumen_poller), ("iterations", iteration_poller), ("digest", digest_poller)] if c]
        embed = discord.Embed(
            title="Bridge Online",
            description=f"Systems active: {', '.join(active) or 'none'}",
            colour=discord.Colour.green(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text=str(bot.user))
        try:
            await audit_channel.send(embed=embed)
        except discord.HTTPException as exc:
            log.warning("Failed to post startup message: %s", exc)

    _initialized = True
    log.info("All systems ready — events, HUD, Lumen, commands active")


async def shutdown_bridge() -> None:
    """Graceful shutdown: stop all background tasks and close the cache."""
    global cache, event_poller, ws_subscriber, hud_updater, lumen_poller, iteration_poller, digest_poller, failed_run_watcher, audit_channel, _initialized
    log.info("Shutting down bridge...")

    # Post shutdown message while connection is still alive
    if audit_channel is not None:
        embed = discord.Embed(
            title="Bridge Offline",
            description="Shutting down gracefully.",
            colour=discord.Colour.orange(),
            timestamp=datetime.now(timezone.utc),
        )
        try:
            await audit_channel.send(embed=embed)
        except Exception:
            pass  # Best-effort — connection may already be closing

    # Stop all background pollers
    for name, component in [
        ("event_poller", event_poller),
        ("ws_subscriber", ws_subscriber),
        ("hud_updater", hud_updater),
        ("lumen_poller", lumen_poller),
        ("iteration_poller", iteration_poller),
        ("digest_poller", digest_poller),
        ("failed_run_watcher", failed_run_watcher),
    ]:
        if component is not None:
            try:
                await component.stop()
                log.info("Stopped %s", name)
            except Exception as exc:
                log.warning("Error stopping %s: %s", name, exc)

    # Close the SQLite cache
    if cache is not None:
        try:
            await cache.__aexit__(None, None, None)
            log.info("Cache closed")
        except Exception as exc:
            log.warning("Error closing cache: %s", exc)

    # Close persistent HTTP clients
    await gov_client.close()
    await anima_client.close()

    cache = None
    event_poller = None
    ws_subscriber = None
    hud_updater = None
    lumen_poller = None
    iteration_poller = None
    digest_poller = None
    failed_run_watcher = None
    audit_channel = None
    _initialized = False

    log.info("Shutdown complete")


def main():
    if not DISCORD_TOKEN:
        raise ValueError("DISCORD_BOT_TOKEN environment variable is required")
    setup_commands(bot, gov_client, anima_client)
    setup_acks(bot, gov_client)
    # log_handler=None: discord.py otherwise attaches its own stderr handler
    # to the "discord" logger, which also propagates to our root handler, so
    # every discord.py record was written twice.
    bot.run(DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
