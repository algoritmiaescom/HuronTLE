from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tle.cogs.duel import DuelCogError, Dueling
from tle.util import codeforces_api as cf, codeforces_common as cf_common
from tle.util.db.user_db_conn import DuelType

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ('lowest_rating', 'args', 'available_ratings', 'expected_rating'),
    [
        (None, (), (800, 1000), 800),
        (1110, (), (800, 1000), 800),
        (1610, (), (800, 1200), 1200),
        (1100, ('1500', '+math', '~dp'), (800, 1500), 1500),
        (1100, ('1500',), (800, 1400), 1400),
        (1100, (), (700,), None),
        (1100, ('100',), (800,), None),
    ],
)
async def test_duel_challenge_difficulty(
    lowest_rating, args, available_ratings, expected_rating
):
    problems = [
        cf.Problem(
            1, None, 'A', f'Math {rating}', 'PROGRAMMING', None, rating, ['math']
        )
        for rating in available_ratings
    ]
    user_db = SimpleNamespace(
        get_handle=AsyncMock(side_effect=['first', 'second']),
        is_duelist=AsyncMock(return_value=True),
        check_duel_challenge=AsyncMock(return_value=False),
        fetch_cf_user=AsyncMock(
            side_effect=[
                SimpleNamespace(rating=lowest_rating),
                SimpleNamespace(rating=2000),
            ]
        ),
        get_duel_problem_names=AsyncMock(return_value=[]),
        create_duel=AsyncMock(return_value=1),
    )
    cache = SimpleNamespace(
        problem_cache=SimpleNamespace(problems=problems),
        contest_cache=SimpleNamespace(
            get_contest=lambda _: SimpleNamespace(startTimeSeconds=0)
        ),
    )
    bot = SimpleNamespace(cf_cache=cache, user_db=user_db)
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=1, mention='first'),
        guild=SimpleNamespace(id=1),
        send=AsyncMock(),
    )
    opponent = SimpleNamespace(id=2, mention='second')
    cog = Dueling(bot)
    with (
        patch.object(cf_common, 'resolve_handles', AsyncMock()),
        patch.object(cf_common, 'is_contest_writer', return_value=False),
        patch.object(cf_common, 'is_nonstandard_problem', return_value=False),
        patch.object(cf.user, 'status', AsyncMock(return_value=[])),
    ):
        if expected_rating is None:
            with pytest.raises(DuelCogError, match='No eligible problems found'):
                await Dueling.challenge.callback(cog, ctx, opponent, *args)
            user_db.create_duel.assert_not_awaited()
            return
        await Dueling.challenge.callback(cog, ctx, opponent, *args)
    user_db.create_duel.assert_awaited_once()
    *_, problem, duel_type = user_db.create_duel.await_args.args
    assert problem.rating == expected_rating
    assert duel_type == DuelType.OFFICIAL
    assert f'rated duel (difficulty {expected_rating})' in ctx.send.await_args.args[0]
