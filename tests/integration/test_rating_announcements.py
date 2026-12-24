import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tle.cogs.handles import Handles
from tle.util.codeforces_api import Contest, RatingChange

pytestmark = pytest.mark.integration


async def test_rating_announcement_sorts_all_deltas_across_embeds():
    contest = Contest(2294, 'Round', 0, 7200, 'CF', 'FINISHED', None)
    deltas = [-120, -35, 0, 45, *range(1, 13), -22, -5]
    changes = {
        f'User{i}': RatingChange(
            contest.id, contest.name, f'User{i}', i, 0, 1750, 1750 + delta
        )
        for i, delta in enumerate(deltas)
    }
    members = {
        i: SimpleNamespace(mention=f'<@{i}>', roles=[]) for i in range(len(deltas))
    }
    guild = SimpleNamespace(id=1, roles=[], get_member=members.get)
    user_db = SimpleNamespace(
        get_handles_for_guild=AsyncMock(return_value=list(enumerate(changes)))
    )
    cog = Handles(
        SimpleNamespace(
            user_db=user_db, cf_cache=SimpleNamespace(rating_changes_cache=None)
        )
    )

    embeds = await cog._make_rankup_embeds(guild, contest, changes)

    delta_embeds = [embed for embed in embeds if embed.author.name == 'Rating changes']
    assert len(delta_embeds) == 2
    lines = [line for embed in delta_embeds for line in embed.description.splitlines()]
    displayed = [int(re.search(r'\*\*([+-]?\d+)\*\*', line).group(1)) for line in lines]
    assert displayed == sorted(deltas, reverse=True)
