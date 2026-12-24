from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tle.cogs.contests import Contests
from tle.util import codeforces_common, vc_rating

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('handle', ['dot_ach', 'dot__test_handle', 'plainhandle'])
async def test_ratedvc_start_card_links_handles_as_written(
    user_db, make_contest, handle
):
    guild_id = 10
    channel_id = 55
    member = MagicMock(id=41)
    contest = make_contest()
    await user_db.set_rated_vc_channel(guild_id, channel_id)
    await user_db.set_handle(member.id, guild_id, handle)

    cog = Contests(SimpleNamespace(user_db=user_db))
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        channel=SimpleNamespace(id=channel_id),
        send=AsyncMock(),
    )
    with (
        patch.object(codeforces_common, 'user_db', user_db),
        patch.object(vc_rating, 'get_contest', AsyncMock(return_value=contest)),
        patch.object(vc_rating, 'get_submissions', AsyncMock(return_value=[])),
    ):
        await Contests.ratedvc.callback(cog, ctx, contest.id, member)

    start_card = ctx.send.await_args_list[0].kwargs['embed']
    assert (
        start_card.description == f'[{handle}](https://codeforces.com/profile/{handle})'
    )
