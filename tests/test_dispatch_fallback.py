"""A failed family run is handed to the default bot once, for a diagnosis only."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest
import pytest_asyncio

from bridge.cache import BridgeCache
from bridge.dispatch_fallback import FailedRunWatcher
from bridge.dispatch_handoff import (
    HandoffConfig,
    HandoffRoute,
    handoff_pr,
    handoff_text,
    parse_config,
)

ME, CLAUDE, GEMINI, PERSON = 1000001, 2000002, 3000003, 4000004
CFG = HandoffConfig(
    channel_id=42, mention=f"<@{CLAUDE}>", user_id=CLAUDE, owners=frozenset({"acmeco"}),
    vigil_agent_uuid="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    family_routes={"anthropic": HandoffRoute(42, CLAUDE), "google": HandoffRoute(43, GEMINI)},
)
EVENT = {
    "type": "vigil_finding", "finding_type": "stalled_draft_pr", "agent_id": "vigil",
    "repo": "acmeco/widgets", "number": 12, "provenance_verified": True,
    "verified_actor_agent_uuid": CFG.vigil_agent_uuid,
    "author_agent_uuid": "11111111-2222-3333-4444-555555555555", "author_model": "gemini-4",
}
REQUEST = handoff_text(EVENT, CFG, CFG.family_routes["google"])
FAILED = "some output\n\n❌ run failed (exit 3) after 8m 37s"


async def _aiter(items):
    for item in items:
        yield item


def _post(content, author, *, bot=True, reactions=(), mid=77):
    return NS(
        id=mid, content=content, author=NS(id=author, bot=bot),
        reactions=[
            NS(emoji=e, users=lambda who=who: _aiter([NS(id=who)])) for e, who in reactions
        ],
    )


def _channel(posts):
    """``posts`` newest first; ordering and limits must be asked for explicitly."""
    calls = []

    def history(**kwargs):
        calls.append(kwargs)
        return _aiter(posts if kwargs["oldest_first"] is False else posts[::-1])

    return NS(history=history, calls=calls, send=AsyncMock(return_value=NS(id=900)))


def _not_found():
    return discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Channel")


def _watcher(cache, requests, thread=(), **kwargs):
    default = _channel([])
    fetch = AsyncMock(return_value=_channel(list(thread)))
    watcher = FailedRunWatcher(
        cache, CFG, default, {"anthropic": default, "google": _channel(requests)},
        self_id=ME, fetch_thread=fetch, **kwargs,
    )
    return watcher, default, fetch


@pytest_asyncio.fixture
async def cache(tmp_path):
    async with BridgeCache(str(tmp_path / "b.db")) as opened:
        yield opened


def test_handoff_pr_reads_back_what_handoff_text_wrote():
    assert handoff_pr(REQUEST, GEMINI, CFG.owners) == ("acmeco/widgets", 12)
    assert handoff_pr(REQUEST, CLAUDE, CFG.owners) is None
    assert handoff_pr(REQUEST, GEMINI, frozenset({"other"})) is None
    assert handoff_pr("hello", GEMINI, CFG.owners) is None


@pytest.mark.asyncio
async def test_failed_run_asks_the_default_bot_once_across_restarts(cache):
    request = _post(REQUEST, ME, reactions=[("👀", GEMINI), ("❌", GEMINI)])
    watcher, default, fetch = _watcher(cache, [request], [_post(FAILED, GEMINI)])
    await watcher.sweep()
    await watcher.sweep()
    default.send.assert_awaited_once()
    fetch.assert_awaited_once_with(77)
    sent = default.send.await_args.kwargs
    assert sent["content"].startswith(f"<@{CLAUDE}> ")
    assert "acmeco/widgets#12" in sent["content"]
    assert "Diagnose only: do not push" in sent["content"]
    assert "do not change, commit, move or delete" in sent["content"]
    assert [u.id for u in sent["allowed_mentions"].users] == [CLAUDE]
    assert sent["allowed_mentions"].everyone is False
    assert sent["nonce"] == "hf77"
    assert fetch.return_value.calls[0] == {"limit": None, "oldest_first": False}
    asked = watcher.watched["google"][0].calls[0]
    assert asked["limit"] is None and asked["oldest_first"] is False
    age = datetime.now(UTC) - asked["after"]
    assert timedelta(hours=23, minutes=59) < age < timedelta(hours=24, minutes=1)

    restarted, default, _ = _watcher(cache, [request], [_post(FAILED, GEMINI)])
    await restarted.sweep()
    default.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_reaped_and_refused_runs_count_as_failed(cache):
    posts = [_post("⏱ reaped after 30m silent (total 41m)", GEMINI)]
    watcher, default, _ = _watcher(cache, [_post(REQUEST, ME, reactions=[("❌", GEMINI)])], posts)
    await watcher.sweep()
    default.send.assert_awaited_once()

    refused = _post(REQUEST, ME, reactions=[("🚦", GEMINI), ("👀", PERSON)], mid=78)
    watcher, default, fetch = _watcher(cache, [refused])
    fetch.side_effect = _not_found()
    await watcher.sweep()
    default.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_quoted_notice_above_the_real_one_does_not_hide_it(cache):
    thread = [_post(f"✅ finished\n{FAILED}", GEMINI)]
    watcher, default, _ = _watcher(cache, [_post(REQUEST, ME, reactions=[("❌", GEMINI)])], thread)
    await watcher.sweep()
    default.send.assert_awaited_once()


@pytest.mark.parametrize("reactions, thread", [
    ([("👀", GEMINI)], [_post(FAILED, GEMINI)]),                                 # still running
    ([("✅", GEMINI)], [_post(FAILED, GEMINI)]),
    ([("❌", PERSON)], [_post(FAILED, GEMINI)]),                                 # not the bot's mark
    ([("❌", GEMINI)], [_post("🛑 stopped (`!d stop`)", GEMINI)]),
    ([("❌", GEMINI)], [_post("🛑 stopped", GEMINI), _post(FAILED, GEMINI)]),     # newest wins
    ([("❌", GEMINI)], [_post("output only", GEMINI)]),                          # notice not there yet
    ([("❌", GEMINI)], [_post(FAILED, ME)]),                                     # not the bot's notice
    ([("❌", GEMINI)], [_post("continue", PERSON, bot=False), _post(FAILED, GEMINI)]),
    ([("❌", GEMINI)], [_post(FAILED, GEMINI), _post("hi", PERSON, bot=False)]),
    ([("❌", GEMINI)], [_post(FAILED, GEMINI)] + [_post("x", GEMINI)] * 300
     + [_post("hi", PERSON, bot=False)]),
    ([("🚦", GEMINI)], []),                                                      # has a thread: running
    ([("✅", GEMINI), ("🚦", GEMINI)], [_post("done", GEMINI)]),
    ([("🚦", GEMINI)], [_post("mine", PERSON, bot=False)]),                      # refused, then taken
])
@pytest.mark.asyncio
async def test_no_fallback(cache, reactions, thread):
    watcher, default, _ = _watcher(cache, [_post(REQUEST, ME, reactions=reactions)], thread)
    await watcher.sweep()
    default.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_the_bridges_own_requests_count(cache):
    forged = _post(REQUEST, PERSON, reactions=[("❌", GEMINI)])
    watcher, default, _ = _watcher(cache, [forged], [_post(FAILED, GEMINI)])
    await watcher.sweep()
    default.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_late_notice_is_picked_up_on_a_later_sweep(cache):
    thread = [_post("output only", GEMINI)]
    request = _post(REQUEST, ME, reactions=[("❌", GEMINI)])
    watcher, default, fetch = _watcher(cache, [request], thread)
    await watcher.sweep()
    default.send.assert_not_awaited()
    fetch.return_value = _channel([_post(FAILED, GEMINI)])
    await watcher.sweep()
    default.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_one_bad_request_or_channel_does_not_stop_the_others(cache):
    bad = _post(REQUEST, ME, reactions=[("❌", GEMINI)], mid=1)
    good = _post(REQUEST, ME, reactions=[("🚦", GEMINI)], mid=2)
    watcher, default, fetch = _watcher(cache, [bad, good])
    fetch.side_effect = [RuntimeError("gone"), _not_found()]

    def broken(**_):
        raise RuntimeError("no access")

    watcher.watched = {"openai": (NS(history=broken), 5), **watcher.watched}
    await watcher.sweep()
    default.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_default_bots_own_route_is_not_watched(cache):
    watcher, _, _ = _watcher(cache, [])
    assert set(watcher.watched) == {"google"}


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    asyncio.CancelledError(), TimeoutError(), ConnectionResetError(), _not_found(),
    discord.DiscordServerError(NS(status=504, reason="Gateway Timeout"), ""),
])
async def test_a_send_that_raised_is_never_repeated(cache, error):
    request = _post(REQUEST, ME, reactions=[("❌", GEMINI)])
    watcher, default, _ = _watcher(cache, [request], [_post(FAILED, GEMINI)])
    default.send.side_effect = error
    try:
        await watcher.sweep()
    except asyncio.CancelledError:
        pass
    restarted, default, _ = _watcher(cache, [request], [_post(FAILED, GEMINI)])
    await restarted.sweep()
    default.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_nothing_is_sent_when_the_claim_cannot_be_saved(cache, monkeypatch):
    request = _post(REQUEST, ME, reactions=[("❌", GEMINI)])
    watcher, default, _ = _watcher(cache, [request], [_post(FAILED, GEMINI)])
    monkeypatch.setattr(cache, "set_kv", AsyncMock(side_effect=OSError("disk full")))
    await watcher.sweep()
    default.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_sweeps_and_stop_ends_the_loop(cache):
    request = _post(REQUEST, ME, reactions=[("❌", GEMINI)])
    watcher, default, _ = _watcher(cache, [request], [_post(FAILED, GEMINI)], interval=0.01)
    await watcher.start()
    for _ in range(100):
        if default.send.await_count:
            break
        await asyncio.sleep(0.01)
    await watcher.stop()
    default.send.assert_awaited_once()
    assert watcher._task.done()


@pytest.mark.asyncio
@pytest.mark.parametrize("mark", ["👀", "✅", "❌"])
async def test_refused_mark_on_an_accepted_run_whose_thread_is_gone(cache, mark):
    request = _post(REQUEST, ME, reactions=[(mark, GEMINI), ("🚦", GEMINI)])
    watcher, default, fetch = _watcher(cache, [request])
    fetch.side_effect = _not_found()
    await watcher.sweep()
    default.send.assert_not_awaited()


BACKED = replace(CFG, backup_family="google")
UNSIGNED = {k: v for k, v in EVENT.items() if not k.startswith("author_")}


def _backed_watcher(cache, requests, *, families=None, cfg=BACKED):
    default, backup = _channel(requests), _channel([])
    watcher = FailedRunWatcher(
        cache, cfg, default,
        {"anthropic": default, "google": backup} if families is None else families,
        self_id=ME, fetch_thread=AsyncMock(return_value=_channel([_post(FAILED, CLAUDE)])),
        backup_channel=backup,
    )
    return watcher, default, backup


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [None, CFG.family_routes["anthropic"]])
async def test_default_bots_failed_run_asks_the_backup_once(cache, route):
    text = handoff_text(EVENT if route else UNSIGNED, BACKED, route)
    request = _post(text, ME, reactions=[("❌", CLAUDE)])
    watcher, default, backup = _backed_watcher(cache, [request])
    await watcher.sweep()
    await watcher.sweep()
    default.send.assert_not_awaited()
    backup.send.assert_awaited_once()
    sent = backup.send.await_args.kwargs
    assert sent["content"].startswith(f"<@{GEMINI}> ")
    assert "Diagnose only: do not push" in sent["content"]
    assert [u.id for u in sent["allowed_mentions"].users] == [GEMINI]


@pytest.mark.asyncio
async def test_default_channel_is_watched_without_a_route_of_its_own(cache):
    cfg = replace(BACKED, family_routes={"google": CFG.family_routes["google"]})
    watcher, default, _ = _backed_watcher(cache, [], families={}, cfg=cfg)
    assert watcher.watched == {"default": (default, CLAUDE)}


@pytest.mark.asyncio
async def test_a_failed_diagnosis_is_not_handed_on(cache):
    first, _, backup = _backed_watcher(
        cache, [_post(handoff_text(UNSIGNED, BACKED), ME, reactions=[("❌", CLAUDE)])]
    )
    await first.sweep()
    diagnosis = backup.send.await_args.kwargs["content"]
    again = _post(diagnosis, ME, reactions=[("❌", GEMINI)], mid=78)
    watcher, default, _ = _watcher(cache, [again], [_post(FAILED, GEMINI)])
    await watcher.sweep()
    default.send.assert_not_awaited()


def test_backup_family_must_be_routed_to_another_bot():
    routes = f"anthropic=4200000:{CLAUDE},google=4300000:{GEMINI}"

    def parse(backup):
        return parse_config("4200000", f"<@{CLAUDE}>", "acmeco", None, routes, backup)

    assert parse("google").backup_family == "google"
    assert parse("").backup_family is None and parse(None).backup_family is None
    assert parse("openai") is None  # no route
    assert parse("anthropic") is None  # the default bot itself
    assert parse("Google") is None
