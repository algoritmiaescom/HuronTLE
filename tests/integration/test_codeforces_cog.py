"""Integration tests for tle.cogs.codeforces — Codeforces cog commands."""

import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from tle.cogs.codeforces import (
    _RECENCY_HALF_LIFE_SECONDS,
    Codeforces,
    CodeforcesCogError,
    FillPoolModal,
)
from tle.util import codeforces_common as cf_common
from tle.util.cache import ContestNotFound, ProblemsetNotCached
from tle.util.codeforces_api import Contest, Member, Party, Problem, Submission, User
from tle.util.db.user_db_conn import Gitgud

pytestmark = pytest.mark.integration


def _make_user(handle='tourist', rating=3000):
    return User(
        handle=handle,
        firstName=None,
        lastName=None,
        country=None,
        city=None,
        organization=None,
        contribution=0,
        rating=rating,
        maxRating=rating,
        lastOnlineTimeSeconds=0,
        registrationTimeSeconds=0,
        friendOfCount=0,
        titlePhoto='https://example.com/photo.jpg',
    )


def _make_contest(id=1, name='Round #1', start=1_000_000):
    return Contest(
        id=id,
        name=name,
        startTimeSeconds=start,
        durationSeconds=7200,
        type='CF',
        phase='FINISHED',
        preparedBy=None,
    )


def _make_problem(contestId=1, index='A', name='Problem A', rating=1500, tags=None):
    return Problem(
        contestId=contestId,
        problemsetName=None,
        index=index,
        name=name,
        type='PROGRAMMING',
        points=None,
        rating=rating,
        tags=tags or [],
    )


def _make_submission(problem, verdict='OK'):
    party = Party(
        contestId=problem.contestId,
        members=[Member(handle='tourist')],
        participantType='CONTESTANT',
        teamId=None,
        teamName=None,
        ghost=False,
        room=None,
        startTimeSeconds=None,
    )
    return Submission(
        id=1,
        contestId=problem.contestId,
        problem=problem,
        author=party,
        programmingLanguage='C++',
        verdict=verdict,
        creationTimeSeconds=1_000_000,
        relativeTimeSeconds=0,
    )


@pytest.fixture
async def cog_env(user_db, monkeypatch):
    """Set up a Codeforces cog with mocked bot and services."""
    bot = MagicMock()
    bot.user_db = user_db

    # Register a handle for our test user
    await user_db.set_handle(12345, 1, 'tourist')
    cf_user = _make_user(handle='tourist', rating=3000)
    await user_db.cache_cf_user(cf_user)

    # Set up cf_cache mock
    contest = _make_contest(id=1)
    problems = [
        _make_problem(contestId=1, index='A', name='Easy', rating=3000),
        _make_problem(contestId=1, index='B', name='Medium', rating=3100),
        _make_problem(contestId=1, index='C', name='Hard', rating=3200),
    ]

    cf_cache = MagicMock()
    cf_cache.problem_cache.problems = problems
    cf_cache.problem_cache.problem_by_name = {p.name: p for p in problems}
    cf_cache.contest_cache.get_contest.return_value = contest
    cf_cache.contest_cache.contest_by_id = {1: contest}
    cf_cache.problemset_cache.get_problemset = AsyncMock(
        side_effect=ProblemsetNotCached
    )
    bot.cf_cache = cf_cache
    monkeypatch.setattr(cf_common, 'cf_cache', cf_cache)

    cog = Codeforces(bot)

    # Mock context
    ctx = MagicMock()
    ctx.send = AsyncMock()
    ctx.defer = AsyncMock()
    ctx.author = MagicMock()
    ctx.author.id = 12345
    ctx.author.__str__ = MagicMock(return_value='TestUser#1234')
    ctx.message = MagicMock()
    ctx.message.author = ctx.author
    ctx.guild = MagicMock()
    ctx.guild.id = 1
    ctx.interaction = None

    return cog, ctx, bot, problems


# --- _validate_gitgud_status ---


class TestValidateGitgudStatus:
    async def test_invalid_delta_not_multiple_of_100(self, cog_env):
        cog, ctx, _, _ = cog_env
        with pytest.raises(CodeforcesCogError, match='multiple of 100'):
            await cog._validate_gitgud_status(ctx, delta=50)

    async def test_delta_too_large(self, cog_env):
        cog, ctx, _, _ = cog_env
        with pytest.raises(CodeforcesCogError, match='Delta must range'):
            await cog._validate_gitgud_status(ctx, delta=600)

    async def test_delta_too_negative(self, cog_env):
        cog, ctx, _, _ = cog_env
        with pytest.raises(CodeforcesCogError, match='Delta must range'):
            await cog._validate_gitgud_status(ctx, delta=-600)

    async def test_active_challenge_raises(self, cog_env):
        cog, ctx, bot, problems = cog_env
        # Create an active challenge
        p = problems[0]
        await bot.user_db.new_challenge(
            12345, datetime.datetime.now().timestamp(), p, 0
        )
        with pytest.raises(CodeforcesCogError, match='active challenge'):
            await cog._validate_gitgud_status(ctx, delta=0)

    async def test_delta_none_skips_delta_checks(self, cog_env):
        cog, ctx, _, _ = cog_env
        # delta=None should skip delta validation (used by upsolve)
        await cog._validate_gitgud_status(ctx, delta=None)


# --- _gitgud ---


class TestGitgud:
    async def test_creates_challenge_and_sends_embed(self, cog_env):
        cog, ctx, bot, problems = cog_env
        problem = problems[0]
        await cog._gitgud(ctx, 'tourist', problem, 0)

        # Should have sent a message with embed
        ctx.send.assert_awaited_once()
        call_args = ctx.send.call_args
        assert 'tourist' in call_args.args[0]
        assert not call_args.kwargs['embed'].fields

        # Should have stored challenge in DB
        active = await bot.user_db.check_challenge(12345)
        assert active is not None


@pytest.mark.parametrize('problem_count', [7, 21])
async def test_upsolve_pages_and_selection(cog_env, problem_count):
    cog, ctx, bot, _ = cog_env
    problems = [
        _make_problem(index=str(i), name=f'Problem {i}', rating=3000)
        for i in range(1, problem_count + 1)
    ]
    bot.cf_cache.problem_cache.problems = [
        _make_problem(name='April Fools', rating=3000, tags=['*special problem']),
        *problems,
    ]
    attempted = _make_submission(problems[0], verdict='WRONG_ANSWER')
    attempted = attempted._replace(
        author=attempted.author._replace(participantType='VIRTUAL')
    )

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch(
            'tle.util.codeforces_api.user.status', AsyncMock(return_value=[attempted])
        ),
    ):
        await Codeforces.upsolve.callback(cog, ctx)
        sent = ctx.send.await_args.kwargs
        first_page = sent['embed']
        assert first_page.description.startswith('1: [Problem 1]')
        assert len(first_page.description.splitlines()) == min(problem_count, 10)

        if problem_count > 10:
            assert first_page.footer.text == 'Page 1 / 3'
            view = sent['view']
            interaction = MagicMock()
            interaction.response.edit_message = AsyncMock()
            await view.next_button.callback(interaction)
            second_page = interaction.response.edit_message.await_args.kwargs['embed']
            assert second_page.description.startswith('11: [Problem 11]')
            assert second_page.footer.text == 'Page 2 / 3'
            await view.last_button.callback(interaction)
            last_page = interaction.response.edit_message.await_args.kwargs['embed']
            assert last_page.description.startswith('21: [Problem 21]')
            assert view.next_button.disabled
            view.stop()
        else:
            assert 'view' not in sent

        await Codeforces.upsolve.callback(cog, ctx, str(problem_count))

    active = await bot.user_db.check_challenge(ctx.author.id)
    assert active[2] == f'Problem {problem_count}'


@pytest.mark.parametrize('choice', [None, '1', 'random', 'lowest', 'highest'])
async def test_upsolve_shows_pages_with_an_active_challenge(cog_env, choice):
    cog, ctx, bot, _ = cog_env
    active_problem = _make_problem(name='Active problem', rating=3000)
    await bot.user_db.new_challenge(ctx.author.id, 1000, active_problem, 0)
    original = await bot.user_db.check_challenge(ctx.author.id)
    problems = [
        _make_problem(index=str(i), name=f'Candidate {i}', rating=3000)
        for i in range(1, 12)
    ]
    bot.cf_cache.problem_cache.problems = problems
    attempted = _make_submission(problems[0], verdict='WRONG_ANSWER')

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch(
            'tle.util.codeforces_api.user.status', AsyncMock(return_value=[attempted])
        ),
    ):
        await Codeforces.upsolve.callback(cog, ctx, choice)

    notice, pages = ctx.send.await_args_list
    assert 'Active problem' in notice.args[0]
    assert pages.kwargs['embed'].footer.text == 'Page 1 / 2'
    view = pages.kwargs['view']
    interaction = MagicMock()
    interaction.response.edit_message = AsyncMock()
    await view.next_button.callback(interaction)
    page = interaction.response.edit_message.await_args.kwargs['embed']
    assert page.description.startswith('11: [Candidate 11]')
    view.stop()
    assert await bot.user_db.check_challenge(ctx.author.id) == original


async def test_upsolve_random_uses_all_eligible_problems(cog_env):
    cog, ctx, bot, _ = cog_env
    eligible = [
        _make_problem(name='Lower bound', rating=2500),
        *(
            _make_problem(name=f'Candidate {number}', rating=3000)
            for number in range(1, 20)
        ),
        _make_problem(name='Upper bound', rating=3500),
    ]
    solved = _make_problem(name='Solved', rating=3000)
    too_easy = _make_problem(name='Too easy', rating=2400)
    too_hard = _make_problem(name='Too hard', rating=3600)
    other_contest = _make_problem(contestId=2, name='Other contest', rating=3000)
    special = _make_problem(name='Special', rating=3000, tags=['*special problem'])
    bot.cf_cache.problem_cache.problems = eligible + [
        solved,
        too_easy,
        too_hard,
        other_contest,
        special,
    ]
    participation = _make_submission(solved)
    participation = participation._replace(
        author=participation.author._replace(participantType='OUT_OF_COMPETITION')
    )

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch(
            'tle.util.codeforces_api.user.status',
            AsyncMock(return_value=[participation]),
        ),
        patch(
            'tle.cogs.codeforces.random.choices', return_value=[eligible[-1]]
        ) as choose,
    ):
        await Codeforces.upsolve.callback(cog, ctx, 'RANDOM')

    choose.assert_called_once_with(eligible, weights=[1.0] * len(eligible), k=1)
    active = await bot.user_db.check_challenge(ctx.author.id)
    assert active[2] == eligible[-1].name
    assert active[-1] == 500
    assert not ctx.send.await_args.kwargs['embed'].fields


@pytest.mark.parametrize('selected_index', [0, 3])
async def test_gitgud_default_range_samples_eligible_problems_and_stores_actual_delta(
    cog_env, selected_index
):
    cog, ctx, bot, _ = cog_env
    skipped = _make_problem(name='Skipped', rating=3000)
    eligible = [
        _make_problem(name='Lower bound', rating=2500),
        _make_problem(name='At rating', rating=3000),
        _make_problem(name='Upper bound', rating=3500),
        skipped,
    ]
    attempted = _make_problem(name='Attempted', rating=3000)
    await bot.user_db.new_challenge(ctx.author.id, 1000, skipped, 0)
    active = await bot.user_db.check_challenge(ctx.author.id)
    await bot.user_db.skip_challenge(ctx.author.id, active[0], Gitgud.NOGUD)
    bot.cf_cache.problem_cache.problems = eligible + [
        attempted,
        _make_problem(name='Too easy', rating=2400),
        _make_problem(name='Too hard', rating=3600),
        _make_problem(name='Unrated', rating=None),
        _make_problem(name='Special', rating=3000, tags=['*special problem']),
        _make_problem(contestId=2, name='Writer problem', rating=3000),
    ]

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch(
            'tle.util.codeforces_api.user.status',
            AsyncMock(return_value=[_make_submission(attempted, 'WRONG_ANSWER')]),
        ),
        patch(
            'tle.util.codeforces_common.is_nonstandard_problem',
            side_effect=lambda problem: problem.is_special(),
        ),
        patch(
            'tle.util.codeforces_common.is_contest_writer',
            side_effect=lambda cid, _: cid == 2,
        ),
        patch(
            'tle.cogs.codeforces.random.choices',
            return_value=[eligible[selected_index]],
        ) as choose,
    ):
        await Codeforces.gitgud.callback(cog, ctx)

    choose.assert_called_once_with(eligible, weights=[1.0] * len(eligible), k=1)
    problem = eligible[selected_index]
    active = await bot.user_db.check_challenge(ctx.author.id)
    assert active[2] == problem.name
    assert active[-1] == problem.rating - 3000
    assert not ctx.send.await_args.kwargs['embed'].fields


@pytest.mark.parametrize(
    ('delta', 'points'), [(-500, 1), (-400, 1), (400, 55), (500, 89)]
)
@pytest.mark.parametrize('source', ['gitgud', 'upsolve'])
async def test_gitgud_scoring_limits(cog_env, delta, points, source):
    cog, ctx, bot, _ = cog_env
    problem = _make_problem(name='Chosen problem', rating=3000 + delta)
    earlier = _make_submission(_make_problem(name='Earlier problem'))
    accepted = _make_submission(problem)
    bot.cf_cache.problem_cache.problems = [problem]

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch(
            'tle.util.codeforces_api.user.status',
            AsyncMock(side_effect=[[earlier], [earlier, accepted]]),
        ),
        patch('tle.util.codeforces_common.is_nonstandard_problem', return_value=False),
        patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
    ):
        if source == 'gitgud':
            await Codeforces.gitgud.callback(cog, ctx, delta)
        else:
            await Codeforces.upsolve.callback(cog, ctx, '1')
        active = await bot.user_db.check_challenge(ctx.author.id)
        assert active[-1] == delta
        await Codeforces.gotgud.callback(cog, ctx)

    (history,) = await bot.user_db.gitlog(ctx.author.id)
    assert history.points_awarded == points
    (leaderboard,) = await bot.user_db.get_gudgitters()
    assert leaderboard.score == points


@pytest.mark.parametrize(
    ('is_slash', 'min_limit', 'max_limit', 'expected_names'),
    [
        (False, 0, None, ['Delta 0']),
        (False, 200, None, ['Delta +200']),
        (False, -200, 200, ['Delta -200', 'Delta 0', 'Delta +200']),
        (False, 100, 300, ['Delta +200']),
        (False, -300, -100, ['Delta -200']),
        (False, 200, 200, ['Delta +200']),
        (True, 200, None, ['Delta +200', 'Delta +500']),
        (True, None, -200, ['Delta -500', 'Delta -200']),
        (True, -200, 200, ['Delta -200', 'Delta 0', 'Delta +200']),
    ],
)
async def test_gitgud_range_filtering_prefix_and_slash(
    cog_env, is_slash, min_limit, max_limit, expected_names
):
    cog, ctx, bot, _ = cog_env
    if is_slash:
        ctx.interaction = MagicMock()
    contests = {
        cid: _make_contest(id=cid, name=f'Round #{cid}', start=cid * 1000)
        for cid in range(1, 6)
    }
    bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
    bot.cf_cache.problem_cache.problems = [
        _make_problem(contestId=1, name='Delta -500', rating=2500),
        _make_problem(contestId=2, name='Delta -200', rating=2800),
        _make_problem(contestId=3, name='Delta 0', rating=3000),
        _make_problem(contestId=4, name='Delta +200', rating=3200),
        _make_problem(contestId=5, name='Delta +500', rating=3500),
    ]

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
        patch('tle.util.codeforces_common.is_nonstandard_problem', return_value=False),
        patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        patch(
            'tle.cogs.codeforces.random.choices',
            side_effect=lambda seq, weights, k: [seq[-1]],
        ) as choose,
    ):
        await Codeforces.gitgud.callback(cog, ctx, min_limit, max_limit)

    candidates = choose.call_args.args[0]
    weights = choose.call_args.kwargs['weights']
    assert [p.name for p in candidates] == expected_names
    assert choose.call_args.kwargs['k'] == 1
    assert len(weights) == len(expected_names)
    assert all(
        earlier < later for earlier, later in zip(weights, weights[1:], strict=False)
    )
    assert weights[-1] == pytest.approx(1.0)
    active = await bot.user_db.check_challenge(ctx.author.id)
    assert active[2] == expected_names[-1]
    chosen = next(
        p for p in bot.cf_cache.problem_cache.problems if p.name == expected_names[-1]
    )
    assert active[-1] == chosen.rating - 3000
    assert not ctx.send.await_args.kwargs['embed'].fields


async def test_upsolve_range_list_preserves_global_numbering_and_selection(cog_env):
    cog, ctx, bot, _ = cog_env
    contests = {
        cid: _make_contest(id=cid, name=f'Round #{cid}', start=cid * 1000)
        for cid in range(1, 6)
    }
    bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
    problems = [
        _make_problem(contestId=5, index='A', name='P1 -400', rating=2600),
        _make_problem(contestId=4, index='A', name='P2 +100', rating=3100),
        _make_problem(contestId=3, index='A', name='P3 +400', rating=3400),
        _make_problem(contestId=2, index='A', name='P4 +300', rating=3300),
        _make_problem(contestId=1, index='A', name='P5 -100', rating=2900),
    ]
    bot.cf_cache.problem_cache.problems = problems
    subs = [
        _make_submission(_make_problem(contestId=cid, name=f'Solved {cid}'))
        for cid in range(1, 6)
    ]

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=subs)),
    ):
        # Prefix 2-arg filter: ;upsolve 100 300 -> shows global #2 and #4
        await Codeforces.upsolve.callback(cog, ctx, '100', 300)
        embed = ctx.send.await_args.kwargs['embed']
        lines = embed.description.splitlines()
        assert lines[0].startswith('2: [P2 +100]')
        assert lines[1].startswith('4: [P4 +300]')
        assert len(lines) == 2

        # Selecting #4 directly without repeating the range picks P4 +300
        await Codeforces.upsolve.callback(cog, ctx, '4')

    active = await bot.user_db.check_challenge(ctx.author.id)
    assert active[2] == 'P4 +300'
    assert active[-1] == 300
    assert not ctx.send.await_args.kwargs['embed'].fields


async def test_upsolve_number_with_range_in_and_out_of_range(cog_env):
    cog, ctx, bot, _ = cog_env
    contests = {
        cid: _make_contest(id=cid, name=f'Round #{cid}', start=cid * 1000)
        for cid in range(1, 4)
    }
    bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
    problems = [
        _make_problem(contestId=3, index='A', name='P1 -300', rating=2700),
        _make_problem(contestId=2, index='A', name='P2 +100', rating=3100),
        _make_problem(contestId=1, index='A', name='P3 +200', rating=3200),
    ]
    bot.cf_cache.problem_cache.problems = problems
    subs = [
        _make_submission(_make_problem(contestId=cid, name=f'Solved {cid}'))
        for cid in range(1, 4)
    ]

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=subs)),
    ):
        # #1 is outside [+100, +300] -> sends error message + filtered list separately
        await Codeforces.upsolve.callback(cog, ctx, '1', 100, 300)
        assert await bot.user_db.check_challenge(ctx.author.id) is None
        err_msg, list_msg = ctx.send.await_args_list
        assert 'Problem 1 is not in the selected delta range' in err_msg.args[0]
        lines = list_msg.kwargs['embed'].description.splitlines()
        assert lines[0].startswith('2: [P2 +100]')
        assert lines[1].startswith('3: [P3 +200]')

        # #3 IS inside [+100, +300] -> assigns P3 +200
        await Codeforces.upsolve.callback(cog, ctx, '3', 100, 300)

    active = await bot.user_db.check_challenge(ctx.author.id)
    assert active[2] == 'P3 +200'
    assert active[-1] == 200
    assert not ctx.send.await_args.kwargs['embed'].fields


@pytest.mark.parametrize(
    ('is_slash', 'choice', 'min_limit', 'max_limit', 'expected_names'),
    [
        (False, 'random', 200, None, ['Delta +200']),
        (False, 'random', 100, 300, ['Delta +200']),
        (False, 'random', -300, -100, ['Delta -200']),
        (False, 'random', 200, 200, ['Delta +200']),
        (True, 'random', 200, None, ['Delta +200', 'Delta +500']),
        (True, 'random', None, -200, ['Delta -500', 'Delta -200']),
        (True, 'random', -200, 200, ['Delta -200', 'Delta 0', 'Delta +200']),
    ],
)
async def test_upsolve_random_range_prefix_and_slash(
    cog_env, is_slash, choice, min_limit, max_limit, expected_names
):
    cog, ctx, bot, _ = cog_env
    if is_slash:
        ctx.interaction = MagicMock()
    problems = [
        _make_problem(name='Delta -500', rating=2500),
        _make_problem(name='Delta -200', rating=2800),
        _make_problem(name='Delta 0', rating=3000),
        _make_problem(name='Delta +200', rating=3200),
        _make_problem(name='Delta +500', rating=3500),
    ]
    bot.cf_cache.problem_cache.problems = problems
    participation = _make_submission(_make_problem(name='Solved'))

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch(
            'tle.util.codeforces_api.user.status',
            AsyncMock(return_value=[participation]),
        ),
        patch(
            'tle.cogs.codeforces.random.choices',
            side_effect=lambda seq, weights, k: [seq[-1]],
        ) as choose,
    ):
        await Codeforces.upsolve.callback(cog, ctx, choice, min_limit, max_limit)

    candidates = choose.call_args.args[0]
    assert [p.name for p in candidates] == expected_names
    assert choose.call_args.kwargs['weights'] == [1.0] * len(expected_names)
    assert choose.call_args.kwargs['k'] == 1
    active = await bot.user_db.check_challenge(ctx.author.id)
    assert active[2] == expected_names[-1]
    chosen = next(p for p in problems if p.name == expected_names[-1])
    assert active[-1] == chosen.rating - 3000
    assert not ctx.send.await_args.kwargs['embed'].fields


async def test_upsolve_slash_list_and_active_challenge_with_range(cog_env):
    cog, ctx, bot, _ = cog_env
    ctx.interaction = MagicMock()
    active_problem = _make_problem(name='Active problem', rating=3000)
    await bot.user_db.new_challenge(ctx.author.id, 1000, active_problem, 0)
    original = await bot.user_db.check_challenge(ctx.author.id)
    problems = [
        _make_problem(index='A', name='P1 -400', rating=2600),
        _make_problem(index='B', name='P2 +200', rating=3200),
        _make_problem(index='C', name='P3 +500', rating=3500),
    ]
    bot.cf_cache.problem_cache.problems = problems
    participation = _make_submission(_make_problem(name='Solved'))

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch(
            'tle.util.codeforces_api.user.status',
            AsyncMock(return_value=[participation]),
        ),
    ):
        await Codeforces.upsolve.callback(cog, ctx, 'random', 200, None)

    notice, pages = ctx.send.await_args_list
    assert 'Active problem' in notice.args[0]
    lines = pages.kwargs['embed'].description.splitlines()
    assert lines[0].startswith('2: [P2 +200]')
    assert lines[1].startswith('3: [P3 +500]')
    assert len(lines) == 2
    assert await bot.user_db.check_challenge(ctx.author.id) == original


@pytest.mark.parametrize(
    ('is_slash', 'min_limit', 'max_limit', 'match'),
    [
        (False, 50, None, 'multiple of 100'),
        (False, 100, 150, 'multiple of 100'),
        (False, -600, None, 'Delta must range from -500 to 500'),
        (False, 600, None, 'Delta must range from -500 to 500'),
        (False, -500, 600, 'Delta must range from -500 to 500'),
        (False, 300, 100, 'Minimum delta cannot be greater'),
        (True, 300, 100, 'Minimum delta cannot be greater'),
        (True, None, 600, 'Delta must range from -500 to 500'),
        (True, -600, None, 'Delta must range from -500 to 500'),
    ],
)
async def test_gitgud_and_upsolve_invalid_ranges(
    cog_env, is_slash, min_limit, max_limit, match
):
    cog, ctx, _, _ = cog_env
    if is_slash:
        ctx.interaction = MagicMock()
    with pytest.raises(CodeforcesCogError, match=match):
        await Codeforces.gitgud.callback(cog, ctx, min_limit, max_limit)
    for choice in ('random', 'lowest', 'highest'):
        with pytest.raises(CodeforcesCogError, match=match):
            await Codeforces.upsolve.callback(cog, ctx, choice, min_limit, max_limit)


@pytest.mark.parametrize(
    ('choice', 'expected_names', 'expected_delta'),
    [
        ('LOWEST', ['Low 1', 'Low 2'], -400),
        ('HIGHEST', ['High 1', 'High 2'], 400),
    ],
)
async def test_upsolve_lowest_and_highest_pick_randomly_among_extremes(
    cog_env, choice, expected_names, expected_delta
):
    cog, ctx, bot, _ = cog_env
    problems = [
        _make_problem(name='Low 1', rating=2600),
        _make_problem(name='Low 2', rating=2600),
        _make_problem(name='Middle', rating=3000),
        _make_problem(name='High 1', rating=3400),
        _make_problem(name='High 2', rating=3400),
        _make_problem(name='Solved low', rating=2500),
        _make_problem(name='Solved high', rating=3500),
        _make_problem(name='Too easy', rating=2400),
        _make_problem(name='Too hard', rating=3600),
        _make_problem(name='Special low', rating=2500, tags=['*special problem']),
        _make_problem(contestId=2, name='Other contest high', rating=3500),
    ]
    bot.cf_cache.problem_cache.problems = problems
    subs = [
        _make_submission(_make_problem(name='Solved low', rating=2500)),
        _make_submission(_make_problem(name='Solved high', rating=3500)),
    ]

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=subs)),
        patch(
            'tle.cogs.codeforces.random.choices',
            side_effect=lambda seq, weights, k: [seq[-1]],
        ) as choose,
    ):
        await Codeforces.upsolve.callback(cog, ctx, choice)

    candidates = choose.call_args.args[0]
    assert [p.name for p in candidates] == expected_names
    assert choose.call_args.kwargs['weights'] == [1.0] * len(expected_names)
    assert choose.call_args.kwargs['k'] == 1
    active = await bot.user_db.check_challenge(ctx.author.id)
    assert active[2] == expected_names[-1]
    assert active[-1] == expected_delta
    assert not ctx.send.await_args.kwargs['embed'].fields


@pytest.mark.parametrize(
    (
        'is_slash',
        'choice',
        'min_limit',
        'max_limit',
        'expected_names',
        'expected_delta',
    ),
    [
        (False, 'lowest', -200, 300, ['D -200 A', 'D -200 B'], -200),
        (False, 'highest', -300, 200, ['D +200 A', 'D +200 B'], 200),
        (False, 'lowest', 0, None, ['D 0'], 0),
        (True, 'lowest', 0, None, ['D 0'], 0),
        (True, 'highest', None, 200, ['D +200 A', 'D +200 B'], 200),
    ],
)
async def test_upsolve_lowest_and_highest_with_delta_ranges(
    cog_env, is_slash, choice, min_limit, max_limit, expected_names, expected_delta
):
    cog, ctx, bot, _ = cog_env
    if is_slash:
        ctx.interaction = MagicMock()
    problems = [
        _make_problem(name='D -400', rating=2600),
        _make_problem(name='D -200 A', rating=2800),
        _make_problem(name='D -200 B', rating=2800),
        _make_problem(name='D 0', rating=3000),
        _make_problem(name='D +200 A', rating=3200),
        _make_problem(name='D +200 B', rating=3200),
        _make_problem(name='D +400', rating=3400),
    ]
    bot.cf_cache.problem_cache.problems = problems
    participation = _make_submission(_make_problem(name='Solved'))

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch(
            'tle.util.codeforces_api.user.status',
            AsyncMock(return_value=[participation]),
        ),
        patch(
            'tle.cogs.codeforces.random.choices',
            side_effect=lambda seq, weights, k: [seq[0]],
        ) as choose,
    ):
        await Codeforces.upsolve.callback(cog, ctx, choice, min_limit, max_limit)

    candidates = choose.call_args.args[0]
    assert [p.name for p in candidates] == expected_names
    assert choose.call_args.kwargs['weights'] == [1.0] * len(expected_names)
    assert choose.call_args.kwargs['k'] == 1
    active = await bot.user_db.check_challenge(ctx.author.id)
    assert active[2] == expected_names[0]
    assert active[-1] == expected_delta
    assert not ctx.send.await_args.kwargs['embed'].fields


async def test_upsolve_invalid_choice_raises(cog_env):
    cog, ctx, _, _ = cog_env
    with pytest.raises(
        CodeforcesCogError,
        match='Choose a problem number or use random, lowest, or highest.',
    ):
        await Codeforces.upsolve.callback(cog, ctx, 'invalid')


async def test_no_problems_in_selected_subrange(cog_env):
    cog, ctx, bot, _ = cog_env
    problem = _make_problem(name='Only 0', rating=3000)
    bot.cf_cache.problem_cache.problems = [problem]
    participation = _make_submission(_make_problem(name='Solved'))

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch(
            'tle.util.codeforces_api.user.status',
            AsyncMock(return_value=[participation]),
        ),
        patch('tle.util.codeforces_common.is_nonstandard_problem', return_value=False),
        patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
    ):
        with pytest.raises(CodeforcesCogError, match='No problem to assign'):
            await Codeforces.gitgud.callback(cog, ctx, 200, 400)
        for choice in ('random', 'lowest', 'highest'):
            with pytest.raises(CodeforcesCogError, match='Problems not found'):
                await Codeforces.upsolve.callback(cog, ctx, choice, 200, 400)


async def test_recency_weights_follow_two_year_half_life(cog_env):
    cog, _, bot, _ = cog_env
    half_life = int(_RECENCY_HALF_LIFE_SECONDS)
    base = 1_700_000_000
    contests = {
        1: _make_contest(id=1, name='Oldest', start=base - 2 * half_life),
        2: _make_contest(id=2, name='Middle', start=base - half_life),
        3: _make_contest(id=3, name='Newest', start=base),
    }
    bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
    problems = [
        _make_problem(contestId=1, name='4y old', rating=3000),
        _make_problem(contestId=2, name='2y old', rating=3000),
        _make_problem(contestId=3, name='Latest', rating=3000),
    ]

    with patch(
        'tle.cogs.codeforces.random.choices',
        side_effect=lambda seq, weights, k: [seq[-1]],
    ) as choose:
        picked = cog._pick_recency_weighted_problem(problems)

    assert picked == problems[-1]
    assert choose.call_args.args[0] == problems
    assert choose.call_args.kwargs['k'] == 1
    assert choose.call_args.kwargs['weights'] == pytest.approx([0.25, 0.5, 1.0])


async def test_gitgud_recency_weights_with_and_without_range_filter(cog_env):
    cog, ctx, bot, _ = cog_env
    half_life = int(_RECENCY_HALF_LIFE_SECONDS)
    base = 1_700_000_000
    contests = {
        1: _make_contest(id=1, name='4y old', start=base - 2 * half_life),
        2: _make_contest(id=2, name='2y old', start=base - half_life),
        3: _make_contest(id=3, name='Latest', start=base),
    }
    bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
    bot.cf_cache.problem_cache.problems = [
        _make_problem(contestId=1, name='Old -200', rating=2800),
        _make_problem(contestId=2, name='Mid 0', rating=3000),
        _make_problem(contestId=3, name='New +200', rating=3200),
    ]

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
        patch('tle.util.codeforces_common.is_nonstandard_problem', return_value=False),
        patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        patch(
            'tle.cogs.codeforces.random.choices',
            side_effect=lambda seq, weights, k: [seq[-1]],
        ) as choose,
    ):
        await Codeforces.gitgud.callback(cog, ctx)
        assert [p.name for p in choose.call_args.args[0]] == [
            'Old -200',
            'Mid 0',
            'New +200',
        ]
        assert choose.call_args.kwargs['weights'] == pytest.approx([0.25, 0.5, 1.0])

        # Clear active challenge and test filtered subrange [-200, 0]
        active = await bot.user_db.check_challenge(ctx.author.id)
        await bot.user_db.skip_challenge(ctx.author.id, active[0], Gitgud.NOGUD)
        await Codeforces.gitgud.callback(cog, ctx, -200, 0)
        assert [p.name for p in choose.call_args.args[0]] == ['Old -200', 'Mid 0']
        assert choose.call_args.kwargs['weights'] == pytest.approx([0.5, 1.0])


@pytest.mark.parametrize(
    (
        'choice',
        'min_limit',
        'max_limit',
        'expected_names',
        'expected_weights',
    ),
    [
        (
            'random',
            None,
            None,
            ['New +200', 'New -200', 'Mid +200', 'Mid -200', 'Old +200', 'Old -200'],
            [1.0, 1.0, 0.5, 0.5, 0.25, 0.25],
        ),
        (
            'random',
            -200,
            -200,
            ['New -200', 'Mid -200', 'Old -200'],
            [1.0, 0.5, 0.25],
        ),
        (
            'lowest',
            None,
            None,
            ['New -200', 'Mid -200', 'Old -200'],
            [1.0, 0.5, 0.25],
        ),
        (
            'highest',
            None,
            None,
            ['New +200', 'Mid +200', 'Old +200'],
            [1.0, 0.5, 0.25],
        ),
        (
            'lowest',
            100,
            300,
            ['New +200', 'Mid +200', 'Old +200'],
            [1.0, 0.5, 0.25],
        ),
        (
            'highest',
            -300,
            -100,
            ['New -200', 'Mid -200', 'Old -200'],
            [1.0, 0.5, 0.25],
        ),
    ],
)
async def test_upsolve_recency_weights_for_random_lowest_and_highest(
    cog_env, choice, min_limit, max_limit, expected_names, expected_weights
):
    cog, ctx, bot, _ = cog_env
    half_life = int(_RECENCY_HALF_LIFE_SECONDS)
    base = 1_700_000_000
    contests = {
        1: _make_contest(id=1, name='4y old', start=base - 2 * half_life),
        2: _make_contest(id=2, name='2y old', start=base - half_life),
        3: _make_contest(id=3, name='Latest', start=base),
    }
    bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
    bot.cf_cache.problem_cache.problems = [
        _make_problem(contestId=3, index='B', name='New +200', rating=3200),
        _make_problem(contestId=3, index='A', name='New -200', rating=2800),
        _make_problem(contestId=2, index='B', name='Mid +200', rating=3200),
        _make_problem(contestId=2, index='A', name='Mid -200', rating=2800),
        _make_problem(contestId=1, index='B', name='Old +200', rating=3200),
        _make_problem(contestId=1, index='A', name='Old -200', rating=2800),
    ]
    subs = [
        _make_submission(_make_problem(contestId=cid, name=f'Solved {cid}'))
        for cid in (1, 2, 3)
    ]

    with (
        patch(
            'tle.util.codeforces_common.resolve_handles',
            AsyncMock(return_value=('tourist',)),
        ),
        patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=subs)),
        patch(
            'tle.cogs.codeforces.random.choices',
            side_effect=lambda seq, weights, k: [seq[0]],
        ) as choose,
    ):
        await Codeforces.upsolve.callback(cog, ctx, choice, min_limit, max_limit)

    candidates = choose.call_args.args[0]
    assert [p.name for p in candidates] == expected_names
    assert choose.call_args.kwargs['weights'] == pytest.approx(expected_weights)
    assert choose.call_args.kwargs['k'] == 1


def test_help_texts_reflect_delta_range_and_options():
    assert 'min_limit' in Codeforces.gitgud.usage
    assert 'max_limit' in Codeforces.gitgud.usage
    assert 'random' not in Codeforces.gitgud.usage.lower()
    assert 'random' not in Codeforces.gitgud.help.lower()
    assert '400 rating points' not in Codeforces.gitgud.help
    assert '-500' in Codeforces.gitgud.help
    assert '+500' in Codeforces.gitgud.help
    assert '89' in Codeforces.gitgud.help
    assert '2-year half-life' in Codeforces.gitgud.help

    assert 'min_limit' in Codeforces.upsolve.usage
    assert 'max_limit' in Codeforces.upsolve.usage
    assert 'random' in Codeforces.upsolve.usage
    assert 'lowest' in Codeforces.upsolve.usage
    assert 'highest' in Codeforces.upsolve.usage
    assert 'lowest' in Codeforces.upsolve.help
    assert 'highest' in Codeforces.upsolve.help
    assert '-500' in Codeforces.upsolve.help
    assert '+500' in Codeforces.upsolve.help
    assert '89' in Codeforces.upsolve.help
    assert '2-year half-life' in Codeforces.upsolve.help

    assert Codeforces.pool.app_command is not None
    assert Codeforces.pool.brief
    assert 'random' in Codeforces.pool.usage
    assert 'number' in Codeforces.pool.usage
    assert 'uniformly' in Codeforces.pool.help.lower()
    assert ';gotgud' in Codeforces.pool.help
    assert ';nogud' in Codeforces.pool.help
    assert ';fillpool' in Codeforces.pool.help
    assert '89' in Codeforces.pool.help

    assert Codeforces.fillpool.brief
    assert 'count' in Codeforces.fillpool.usage
    assert 'upsolve_pct' in Codeforces.fillpool.usage
    assert 'replace' in Codeforces.fillpool.usage
    assert 'min_limit' in Codeforces.fillpool.usage
    assert 'max_limit' in Codeforces.fillpool.usage
    assert '1-100' in Codeforces.fillpool.help
    assert '0-100' in Codeforces.fillpool.help
    assert 'default 10' in Codeforces.fillpool.help
    assert 'default 0' in Codeforces.fillpool.help
    assert '/fillpool' in Codeforces.fillpool.help
    assert 'modal' in Codeforces.fillpool.help.lower()
    assert '2-year half-life' in Codeforces.fillpool.help
    assert '89' in Codeforces.fillpool.help

    assert Codeforces.fillpool_slash.name == 'fillpool'
    assert Codeforces.fillpool_slash.description

    assert Codeforces.nogud.help is not None
    assert ';pool' in Codeforces.nogud.help
    assert (
        'not' in Codeforces.nogud.help.lower()
        or 'no longer' in Codeforces.nogud.help.lower()
    )

    assert Codeforces.addpool.app_command is not None
    assert Codeforces.addpool.brief == 'Add specific problems to your pool'
    assert Codeforces.addpool.usage == '<problem_id...>'
    assert '(' not in Codeforces.addpool.help
    assert ')' not in Codeforces.addpool.help
    assert 'Problems must be' not in Codeforces.addpool.help
    assert '1900C' in Codeforces.addpool.help
    assert '1900C1' in Codeforces.addpool.help
    assert '89' in Codeforces.addpool.help
    problems_param = Codeforces.addpool.clean_params['problems']
    assert problems_param.description is not None
    assert '(' not in problems_param.description
    assert ')' not in problems_param.description
    assert '10' in problems_param.description


# --- pool, fillpool & addpool ---


class TestPoolAndFillpool:
    async def test_commands_register_on_bot_without_conflict(self):
        intents = discord.Intents.none()
        bot = commands.Bot(command_prefix=';', intents=intents)
        cog = Codeforces(bot)
        await bot.add_cog(cog)

        assert bot.get_command('pool') is not None
        assert bot.get_command('fillpool') is not None
        assert bot.get_command('addpool') is not None
        tree_names = {cmd.name for cmd in bot.tree.get_commands()}
        assert 'pool' in tree_names
        assert 'fillpool' in tree_names
        assert 'addpool' in tree_names

    def test_clamp_delta_uses_scoring_bounds(self):
        assert Codeforces._clamp_delta(600) == 500
        assert Codeforces._clamp_delta(900) == 500
        assert Codeforces._clamp_delta(-700) == -500
        assert Codeforces._clamp_delta(200) == 200
        assert Codeforces._clamp_delta(0) == 0

    async def test_fillpool_defaults_and_summary_embed(self, cog_env):
        cog, ctx, bot, _ = cog_env
        problems = [
            _make_problem(
                contestId=1, index=str(i), name=f'Gen {i}', rating=2800 + (i % 5) * 100
            )
            for i in range(1, 16)
        ]
        bot.cf_cache.problem_cache.problems = problems
        bot.cf_cache.problem_cache.problem_by_name = {p.name: p for p in problems}

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
            patch(
                'tle.util.codeforces_common.is_nonstandard_problem', return_value=False
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            await Codeforces.fillpool.callback(cog, ctx)

        rows = await bot.user_db.get_pool(ctx.author.id)
        assert len(rows) == 10
        embed = ctx.send.await_args.kwargs['embed']
        assert embed.description is None
        fields = {field.name: field.value for field in embed.fields}
        assert fields['Problems added'] == '10'
        assert fields['Breakdown'] == '0 upsolve, 10 general'
        assert fields['Delta range'] == '-500 to +500'
        assert fields['Current pool size'] == '10 / 100'
        assert '2800' in fields['Pool rating range']

    async def test_fillpool_upsolve_percentage_rounding_and_fallback(self, cog_env):
        cog, ctx, bot, _ = cog_env
        upsolve_probs = [
            _make_problem(contestId=1, index='A', name='Up 1', rating=3000),
            _make_problem(contestId=1, index='B', name='Up 2', rating=3100),
        ]
        general_probs = [
            _make_problem(contestId=2, index=str(i), name=f'Gen {i}', rating=3000)
            for i in range(1, 10)
        ]
        all_probs = upsolve_probs + general_probs
        bot.cf_cache.problem_cache.problems = all_probs
        bot.cf_cache.problem_cache.problem_by_name = {p.name: p for p in all_probs}
        participation = _make_submission(
            _make_problem(contestId=1, index='Z', name='Solved In C1', rating=3000)
        )

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch(
                'tle.util.codeforces_api.user.status',
                AsyncMock(return_value=[participation]),
            ),
            patch(
                'tle.util.codeforces_common.is_nonstandard_problem', return_value=False
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            # 30% of 5 = 1.5 -> round(1.5) = 2 upsolve + 3 general
            await Codeforces.fillpool.callback(cog, ctx, 5, 30, True)
            fields = {
                f.name: f.value for f in ctx.send.await_args.kwargs['embed'].fields
            }
            assert fields['Problems added'] == '5'
            assert fields['Breakdown'] == '2 upsolve, 3 general'

            # 80% of 5 = 4 upsolve requested, only 2 exist -> takes all 2 + 3 general
            await Codeforces.fillpool.callback(cog, ctx, 5, 80, True)
            fields = {
                f.name: f.value for f in ctx.send.await_args.kwargs['embed'].fields
            }
            assert fields['Problems added'] == '5'
            assert fields['Breakdown'] == '2 upsolve, 3 general'
            rows = await bot.user_db.get_pool(ctx.author.id)
            assert len(rows) == 5
            assert {'Up 1', 'Up 2'}.issubset({r.problem_name for r in rows})

    async def test_fillpool_deduplicates_div1_div2_and_existing(self, cog_env):
        cog, ctx, bot, _ = cog_env
        existing = _make_problem(contestId=1, index='A', name='Already In', rating=3000)
        shared_div1 = _make_problem(
            contestId=2, index='A', name='Shared Problem', rating=3000
        )
        shared_div2 = _make_problem(
            contestId=3, index='C', name='Shared Problem', rating=3000
        )
        other = _make_problem(contestId=4, index='B', name='Unique New', rating=3100)
        all_probs = [existing, shared_div1, shared_div2, other]
        bot.cf_cache.problem_cache.problems = all_probs
        bot.cf_cache.problem_cache.problem_by_name = {p.name: p for p in all_probs}
        await bot.user_db.add_to_pool(ctx.author.id, [existing])

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
            patch(
                'tle.util.codeforces_common.is_nonstandard_problem', return_value=False
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            # Request 5, only 2 unique new problems exist (Shared Problem + Unique New)
            await Codeforces.fillpool.callback(cog, ctx, 5, 0, False)

        rows = await bot.user_db.get_pool(ctx.author.id)
        names = [r.problem_name for r in rows]
        assert len(names) == 3
        assert set(names) == {'Already In', 'Shared Problem', 'Unique New'}
        fields = {f.name: f.value for f in ctx.send.await_args.kwargs['embed'].fields}
        assert fields['Problems added'] == '2 (of 5 requested)'
        assert fields['Current pool size'] == '3 / 100'

    async def test_fillpool_zero_found_with_replace_true_preserves_existing(
        self, cog_env
    ):
        cog, ctx, bot, _ = cog_env
        existing = _make_problem(contestId=1, index='A', name='Keep Me', rating=3000)
        bot.cf_cache.problem_cache.problems = [existing]
        bot.cf_cache.problem_cache.problem_by_name = {existing.name: existing}
        await bot.user_db.add_to_pool(ctx.author.id, [existing])

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
            patch(
                'tle.util.codeforces_common.is_nonstandard_problem', return_value=False
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            with pytest.raises(CodeforcesCogError, match='No eligible problems found'):
                await Codeforces.fillpool.callback(cog, ctx, 5, 0, True, 500, 500)

        rows = await bot.user_db.get_pool(ctx.author.id)
        assert [r.problem_name for r in rows] == ['Keep Me']

    async def test_fillpool_zero_found_with_replace_true_preserves_solved_rows(
        self, cog_env
    ):
        cog, ctx, bot, _ = cog_env
        solved_in_pool = _make_problem(
            contestId=1, index='A', name='Solved In Pool', rating=3000
        )
        bot.cf_cache.problem_cache.problems = [solved_in_pool]
        bot.cf_cache.problem_cache.problem_by_name = {
            solved_in_pool.name: solved_in_pool
        }
        await bot.user_db.add_to_pool(ctx.author.id, [solved_in_pool])

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch(
                'tle.util.codeforces_api.user.status',
                AsyncMock(return_value=[_make_submission(solved_in_pool, 'OK')]),
            ),
            patch(
                'tle.util.codeforces_common.is_nonstandard_problem', return_value=False
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            with pytest.raises(CodeforcesCogError, match='No eligible problems found'):
                await Codeforces.fillpool.callback(cog, ctx, 5, 0, True, 500, 500)

        rows = await bot.user_db.get_pool(ctx.author.id)
        assert [r.problem_name for r in rows] == ['Solved In Pool']

    async def test_fillpool_enforces_max_total_pool_size_100(self, cog_env):
        cog, ctx, bot, _ = cog_env
        existing = [
            _make_problem(contestId=1, index=str(i), name=f'P{i}', rating=3000)
            for i in range(1, 96)
        ]
        bot.cf_cache.problem_cache.problems = existing
        bot.cf_cache.problem_cache.problem_by_name = {p.name: p for p in existing}
        await bot.user_db.add_to_pool(ctx.author.id, existing)

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
        ):
            with pytest.raises(CodeforcesCogError, match='at most 5 more'):
                await Codeforces.fillpool.callback(cog, ctx, 10, 0, False)

    async def test_fillpool_cap_counts_uncached_db_rows(self, cog_env):
        cog, ctx, bot, _ = cog_env
        uncached_existing = [
            _make_problem(contestId=1, index=str(i), name=f'Missing {i}', rating=3000)
            for i in range(1, 101)
        ]
        extra = _make_problem(contestId=2, index='A', name='Extra Problem', rating=3000)
        # Stored in DB, but absent from problem_cache.problem_by_name
        await bot.user_db.add_to_pool(ctx.author.id, uncached_existing)
        bot.cf_cache.problem_cache.problems = [extra]
        bot.cf_cache.problem_cache.problem_by_name = {extra.name: extra}

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
            patch(
                'tle.util.codeforces_common.is_nonstandard_problem', return_value=False
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            with pytest.raises(CodeforcesCogError, match='at most 0 more'):
                await Codeforces.fillpool.callback(cog, ctx, 1, 0, False)

        assert len(await bot.user_db.get_pool(ctx.author.id)) == 100

    @pytest.mark.parametrize(
        ('count', 'upsolve_pct', 'match'),
        [
            (0, 0, 'Count must be between 1 and 100'),
            (101, 0, 'Count must be between 1 and 100'),
            (5, -1, 'Upsolve percentage must be between 0 and 100'),
            (5, 101, 'Upsolve percentage must be between 0 and 100'),
        ],
    )
    async def test_fillpool_invalid_params(self, cog_env, count, upsolve_pct, match):
        cog, ctx, _, _ = cog_env
        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            pytest.raises(CodeforcesCogError, match=match),
        ):
            await Codeforces.fillpool.callback(cog, ctx, count, upsolve_pct)

    async def test_sample_recency_weighted_without_replacement_favors_newer(
        self, cog_env
    ):
        cog, _, bot, _ = cog_env
        half_life = int(_RECENCY_HALF_LIFE_SECONDS)
        base = 1_700_000_000
        contests = {
            1: _make_contest(id=1, name='Very Old', start=base - 6 * half_life),
            2: _make_contest(id=2, name='Middle', start=base - half_life),
            3: _make_contest(id=3, name='Newest', start=base),
        }
        bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
        problems = [
            _make_problem(contestId=1, name='Very Old', rating=3000),
            _make_problem(contestId=2, name='Middle', rating=3000),
            _make_problem(contestId=3, name='Newest', rating=3000),
        ]
        # With fixed uniform draws of 0.5, log(0.5)/weight ranks strictly by weight desc
        with patch('tle.cogs.codeforces.random.random', return_value=0.5):
            sampled = cog._sample_recency_weighted_problems(problems, 2)
        assert [p.name for p in sampled] == ['Newest', 'Middle']

    async def test_fillpool_slash_opens_modal_and_modal_submit_works(self, cog_env):
        cog, _, bot, _ = cog_env
        problems = [
            _make_problem(contestId=1, index=str(i), name=f'M{i}', rating=3000)
            for i in range(1, 6)
        ]
        bot.cf_cache.problem_cache.problems = problems
        bot.cf_cache.problem_cache.problem_by_name = {p.name: p for p in problems}

        open_interaction = MagicMock(spec=discord.Interaction)
        open_interaction.response = MagicMock()
        open_interaction.response.send_modal = AsyncMock()
        await Codeforces.fillpool_slash.callback(cog, open_interaction)
        open_interaction.response.send_modal.assert_awaited_once()
        modal = open_interaction.response.send_modal.call_args.args[0]
        assert isinstance(modal, FillPoolModal)

        # Verify modal labels, descriptions, and Select Yes/No payload
        payload = modal.to_dict()
        assert len(payload['components']) == 5
        assert (
            payload['components'][1]['label'] == 'Problems from available upsolving (%)'
        )
        assert 'available upsolving' in payload['components'][1]['description'].lower()
        assert payload['components'][2]['component']['type'] == 3
        assert [
            opt['value'] for opt in payload['components'][2]['component']['options']
        ] == ['no', 'yes']
        assert payload['components'][3]['label'].startswith('Minimum delta')
        assert payload['components'][4]['label'].startswith('Maximum delta')

        modal.count_input.component._value = '3'
        modal.upsolve_pct_input.component._value = '0'
        modal.min_limit_input.component._value = '-200'
        modal.max_limit_input.component._value = '+200'

        submit_interaction = MagicMock(spec=discord.Interaction)
        submit_interaction.user = MagicMock(spec=discord.Member)
        submit_interaction.user.id = 12345
        submit_interaction.guild_id = 1
        submit_interaction.response = MagicMock()
        submit_interaction.response.defer = AsyncMock()
        submit_interaction.followup = MagicMock()
        submit_interaction.followup.send = AsyncMock()

        modal.replace_input.component._handle_submit(
            submit_interaction, {'values': ['yes']}, {}
        )

        with (
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
            patch(
                'tle.util.codeforces_common.is_nonstandard_problem', return_value=False
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            await modal.on_submit(submit_interaction)

        submit_interaction.response.defer.assert_awaited_once()
        submit_interaction.followup.send.assert_awaited_once()
        embed = submit_interaction.followup.send.await_args.kwargs['embed']
        assert 'replaced' in embed.title.lower()
        fields = {f.name: f.value for f in embed.fields}
        assert fields['Problems added'] == '3'
        assert fields['Delta range'] == '-200 to +200'
        assert fields['Current pool size'] == '3 / 100'
        assert len(await bot.user_db.get_pool(12345)) == 3

    async def test_pool_table_random_specific_active_gotgud_and_nogud(self, cog_env):
        cog, ctx, bot, _ = cog_env
        contests = {
            1: _make_contest(id=1, name='Older Round', start=1_000_000),
            2: _make_contest(id=2, name='Newer Round', start=2_000_000),
        }
        bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
        old_prob = _make_problem(contestId=1, index='A', name='Old Pool', rating=2900)
        new_prob = _make_problem(contestId=2, index='B', name='New Pool', rating=3600)
        direct_solved = _make_problem(
            contestId=2, index='C', name='Solved Directly', rating=3000
        )
        all_probs = [old_prob, new_prob, direct_solved]
        bot.cf_cache.problem_cache.problems = all_probs
        bot.cf_cache.problem_cache.problem_by_name = {p.name: p for p in all_probs}
        await bot.user_db.add_to_pool(ctx.author.id, all_probs)

        direct_ac = _make_submission(direct_solved, verdict='OK')

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch(
                'tle.util.codeforces_api.user.status',
                AsyncMock(return_value=[direct_ac]),
            ),
        ):
            # 1) Table purges direct_solved, sorts newest first, shows rating, no source
            await Codeforces.pool.callback(cog, ctx)
            embed = ctx.send.await_args.kwargs['embed']
            lines = embed.description.splitlines()
            assert lines[0].startswith('1: [New Pool]')
            assert '[3600]' in lines[0]
            assert lines[1].startswith('2: [Old Pool]')
            assert '[2900]' in lines[1]
            assert len(lines) == 2
            assert 'upsolve' not in embed.description.lower()
            assert 'general' not in embed.description.lower()
            assert {
                r.problem_name for r in await bot.user_db.get_pool(ctx.author.id)
            } == {'New Pool', 'Old Pool'}

            # 2) Pick #1 (New Pool, rating 3600 vs user 3000 -> +600 clamped to +500!)
            await Codeforces.pool.callback(cog, ctx, '1')
            active = await bot.user_db.check_challenge(ctx.author.id)
            assert active[2] == 'New Pool'
            assert active[-1] == 500
            assert not ctx.send.await_args.kwargs['embed'].fields

            # 3) Calling ;pool while active shows notice + table without overwriting
            ctx.send.reset_mock()
            await Codeforces.pool.callback(cog, ctx, 'random')
            notice, table = ctx.send.await_args_list
            assert 'New Pool' in notice.args[0]
            assert '1: [New Pool]' in table.kwargs['embed'].description
            assert (await bot.user_db.check_challenge(ctx.author.id))[2] == 'New Pool'

            # 4) Skip via ;nogud (after 3h): records Gitgud.NOGUD and stays in pool
            fixed_now = datetime.datetime.now() + datetime.timedelta(hours=4)
            with patch('tle.cogs.codeforces.datetime') as mock_dt:
                mock_dt.datetime.now.return_value = fixed_now
                await Codeforces.nogud.callback(cog, ctx)
            assert await bot.user_db.check_challenge(ctx.author.id) is None
            assert 'New Pool' in await bot.user_db.get_noguds(ctx.author.id)
            assert 'New Pool' in {
                r.problem_name for r in await bot.user_db.get_pool(ctx.author.id)
            }

            # 5) Pick uniformly with random -> can pick New Pool again
            with patch(
                'tle.cogs.codeforces.random.choice', return_value=new_prob
            ) as choose:
                await Codeforces.pool.callback(cog, ctx, 'RANDOM')
            choose.assert_called_once_with([new_prob, old_prob])
            assert (await bot.user_db.check_challenge(ctx.author.id))[2] == 'New Pool'

        # 6) Complete via ;gotgud -> awards +500 points (89) and removes from pool
        new_ac = _make_submission(new_prob, verdict='OK')
        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch(
                'tle.util.codeforces_api.user.status',
                AsyncMock(return_value=[direct_ac, new_ac]),
            ),
        ):
            await Codeforces.gotgud.callback(cog, ctx)

        (leaderboard,) = await bot.user_db.get_gudgitters()
        assert leaderboard.score == 89
        assert [r.problem_name for r in await bot.user_db.get_pool(ctx.author.id)] == [
            'Old Pool'
        ]

    async def test_pool_skip_does_not_return_after_replace(self, cog_env):
        cog, ctx, bot, _ = cog_env
        old_prob = _make_problem(contestId=1, index='A', name='Old Active', rating=3000)
        new_prob = _make_problem(contestId=2, index='A', name='Fresh Pool', rating=3000)
        bot.cf_cache.problem_cache.problems = [old_prob, new_prob]
        bot.cf_cache.problem_cache.problem_by_name = {
            old_prob.name: old_prob,
            new_prob.name: new_prob,
        }
        await bot.user_db.add_to_pool(ctx.author.id, [old_prob])

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
            patch(
                'tle.util.codeforces_common.is_nonstandard_problem', return_value=False
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            await Codeforces.pool.callback(cog, ctx, '1')
            assert (await bot.user_db.check_challenge(ctx.author.id))[2] == 'Old Active'

            # Replace pool with Fresh Pool while Old Active is active
            bot.cf_cache.problem_cache.problems = [new_prob]
            await Codeforces.fillpool.callback(cog, ctx, 1, 0, True)

            # Skip Old Active -> must NOT come back to the replaced pool
            fixed_now = datetime.datetime.now() + datetime.timedelta(hours=4)
            with patch('tle.cogs.codeforces.datetime') as mock_dt:
                mock_dt.datetime.now.return_value = fixed_now
                await Codeforces.nogud.callback(cog, ctx)

        assert [r.problem_name for r in await bot.user_db.get_pool(ctx.author.id)] == [
            'Fresh Pool'
        ]

    async def test_pool_empty_and_invalid_choice(self, cog_env):
        cog, ctx, _, _ = cog_env
        with pytest.raises(
            CodeforcesCogError, match='Choose a problem number or use random.'
        ):
            await Codeforces.pool.callback(cog, ctx, 'invalid')

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
            pytest.raises(CodeforcesCogError, match='Your problem pool is empty'),
        ):
            await Codeforces.pool.callback(cog, ctx)


class TestAddPoolAndNonstandardFilter:
    async def test_upsolve_and_fillpool_exclude_nonstandard_contests(self, cog_env):
        cog, ctx, bot, _ = cog_env
        contests = {
            1: _make_contest(id=1, name='Codeforces Round #900', start=2_000_000),
            2: _make_contest(
                id=2, name='April Fools Day Contest 2024', start=2_100_000
            ),
        }
        bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
        std_prob = _make_problem(contestId=1, index='A', name='Standard P', rating=3000)
        fools_prob = _make_problem(contestId=2, index='A', name='Fools P', rating=3000)
        bot.cf_cache.problem_cache.problems = [std_prob, fools_prob]
        bot.cf_cache.problem_cache.problem_by_name = {
            std_prob.name: std_prob,
            fools_prob.name: fools_prob,
        }
        subs = [
            _make_submission(_make_problem(contestId=1, index='Z', name='Solved 1')),
            _make_submission(_make_problem(contestId=2, index='Z', name='Solved 2')),
        ]

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=subs)),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            await Codeforces.upsolve.callback(cog, ctx)
            desc = ctx.send.await_args.kwargs['embed'].description
            assert 'Standard P' in desc
            assert 'Fools P' not in desc

            await Codeforces.fillpool.callback(cog, ctx, 5, 100, True)
            rows = await bot.user_db.get_pool(ctx.author.id)
            assert [r.problem_name for r in rows] == ['Standard P']

    async def test_addpool_empty_and_too_many_problems_raise(self, cog_env):
        cog, ctx, _, _ = cog_env
        with pytest.raises(CodeforcesCogError, match='Provide at least one problem ID'):
            await Codeforces.addpool.callback(cog, ctx, problems=None)
        with pytest.raises(CodeforcesCogError, match='Provide at least one problem ID'):
            await Codeforces.addpool.callback(cog, ctx, problems='   ')
        eleven = ' '.join(f'1900{chr(65 + i)}' for i in range(11))
        with pytest.raises(CodeforcesCogError, match='at most 10 problems'):
            await Codeforces.addpool.callback(cog, ctx, problems=eleven)

    async def test_addpool_case1_all_added_including_attempted_non_ok(self, cog_env):
        cog, ctx, bot, _ = cog_env
        p1 = _make_problem(contestId=1900, index='C', name='Tree Compass', rating=3000)
        p2 = _make_problem(contestId=1900, index='C1', name='Easy Version', rating=3200)
        bot.cf_cache.problem_cache.problems = [p1, p2]
        bot.cf_cache.problem_cache.problem_by_name = {p1.name: p1, p2.name: p2}
        attempted_wa = _make_submission(p1, verdict='WRONG_ANSWER')

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch(
                'tle.util.codeforces_api.user.status',
                AsyncMock(return_value=[attempted_wa]),
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            await Codeforces.addpool.callback(cog, ctx, problems='1900C 1900c1')

        # Only 1 message sent (no alert message)
        ctx.send.assert_awaited_once()
        embed = ctx.send.await_args.kwargs['embed']
        assert 'updated' in embed.title.lower()
        fields = {f.name: f.value for f in embed.fields}
        assert fields['Added'] == '2'
        assert fields['Not added'] == '0'
        assert fields['Current pool size'] == '2 / 100'
        assert '1900C: [Tree Compass]' in fields['Added problems']
        assert '[3000]' in fields['Added problems']
        assert '1900C1: [Easy Version]' in fields['Added problems']
        assert 'Not added problems' not in fields
        assert {r.problem_name for r in await bot.user_db.get_pool(ctx.author.id)} == {
            'Tree Compass',
            'Easy Version',
        }

    async def test_addpool_case2_mixed_success_and_first_failure_alert(self, cog_env):
        cog, ctx, bot, _ = cog_env
        contests = {
            1900: _make_contest(id=1900, name='Round #900', start=2_000_000),
            1905: _make_contest(id=1905, name='Kotlin Heroes 10', start=2_100_000),
        }
        bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
        valid = _make_problem(contestId=1900, index='C', name='Valid P', rating=3000)
        too_hard = _make_problem(
            contestId=1900, index='F', name='Too Hard', rating=3600
        )
        nonstd = _make_problem(contestId=1905, index='A', name='Kotlin P', rating=3000)
        solved = _make_problem(
            contestId=1900, index='A', name='Already OK', rating=3000
        )
        all_probs = [valid, too_hard, nonstd, solved]
        bot.cf_cache.problem_cache.problems = all_probs
        bot.cf_cache.problem_cache.problem_by_name = {p.name: p for p in all_probs}

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch(
                'tle.util.codeforces_api.user.status',
                AsyncMock(return_value=[_make_submission(solved, 'OK')]),
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            await Codeforces.addpool.callback(
                cog,
                ctx,
                problems='1900C 1900F 1905A 1900A 1900-C https://codeforces.com/contest/1900/problem/C',
            )

        assert ctx.send.await_count == 2
        summary_embed = ctx.send.await_args_list[0].kwargs['embed']
        alert_embed = ctx.send.await_args_list[1].kwargs['embed']
        fields = {f.name: f.value for f in summary_embed.fields}
        assert fields['Added'] == '1'
        assert fields['Not added'] == '5'
        assert fields['Current pool size'] == '1 / 100'
        assert '1900C: [Valid P]' in fields['Added problems']
        assert '`1900F`' in fields['Not added problems']
        assert '`1905A`' in fields['Not added problems']
        assert '`1900A`' in fields['Not added problems']
        assert '`1900-C`' in fields['Not added problems']
        # Second message explains only the first failure (1900F)
        assert '1900F' in alert_embed.description
        assert 'outside your allowed delta range' in alert_embed.description

    async def test_addpool_case3_zero_added_preserves_db_and_sends_two_messages(
        self, cog_env
    ):
        cog, ctx, bot, _ = cog_env
        solved_in_pool = _make_problem(
            contestId=1900, index='A', name='Solved In Pool', rating=3000
        )
        bot.cf_cache.problem_cache.problems = [solved_in_pool]
        bot.cf_cache.problem_cache.problem_by_name = {
            solved_in_pool.name: solved_in_pool
        }
        await bot.user_db.add_to_pool(ctx.author.id, [solved_in_pool])

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch(
                'tle.util.codeforces_api.user.status',
                AsyncMock(return_value=[_make_submission(solved_in_pool, 'OK')]),
            ),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            await Codeforces.addpool.callback(cog, ctx, problems='1900A 1900-BAD')

        assert ctx.send.await_count == 2
        summary_embed = ctx.send.await_args_list[0].kwargs['embed']
        alert_embed = ctx.send.await_args_list[1].kwargs['embed']
        assert 'unchanged' in summary_embed.title.lower()
        fields = {f.name: f.value for f in summary_embed.fields}
        assert fields['Added'] == '0'
        assert fields['Not added'] == '2'
        assert fields['Current pool size'] == '1 / 100'
        assert 'Added problems' not in fields
        assert '`1900A`' in fields['Not added problems']
        assert '`1900-BAD`' in fields['Not added problems']
        assert '1900A' in alert_embed.description
        assert 'already solved' in alert_embed.description
        # DB was untouched because 0 problems were added
        assert [r.problem_name for r in await bot.user_db.get_pool(ctx.author.id)] == [
            'Solved In Pool'
        ]

    async def test_addpool_resolves_multidivision_via_cache_and_api_and_deduplicates(
        self, cog_env
    ):
        cog, ctx, bot, _ = cog_env
        contests = {
            1900: _make_contest(id=1900, name='Round #900 (Div. 1)', start=2_000_000),
            1901: _make_contest(id=1901, name='Round #900 (Div. 2)', start=2_000_000),
            1902: _make_contest(id=1902, name='Round #900 (Div. 3)', start=2_000_000),
            1500: _make_contest(id=1500, name='Old Round', start=1_000_000),
        }
        bot.cf_cache.contest_cache.get_contest.side_effect = lambda cid: contests[cid]
        # ProblemCache only stores canonical Div. 1 (1900A) and Old Round (1500A)
        canonical_div1 = _make_problem(
            contestId=1900, index='A', name='Shared Div Problem', rating=3000
        )
        old_same_name = _make_problem(
            contestId=1500, index='A', name='Reused Title', rating=3000
        )
        bot.cf_cache.problem_cache.problems = [canonical_div1, old_same_name]
        bot.cf_cache.problem_cache.problem_by_name = {
            canonical_div1.name: canonical_div1,
            old_same_name.name: old_same_name,
        }

        # Div. 2 (1901) is in problemset_cache; Div. 3 (1902) uses public_standings
        div2_copy = _make_problem(
            contestId=1901, index='C', name='Shared Div Problem', rating=3000
        )
        div3_unrelated_title = _make_problem(
            contestId=1902, index='E', name='Reused Title', rating=3000
        )

        async def fake_get_problemset(cid):
            if cid == 1901:
                return [div2_copy]
            raise ProblemsetNotCached(cid)

        bot.cf_cache.problemset_cache.get_problemset = AsyncMock(
            side_effect=fake_get_problemset
        )

        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
            patch(
                'tle.util.codeforces_api.contest.public_standings',
                AsyncMock(return_value=(contests[1902], [div3_unrelated_title], [])),
            ) as mock_standings,
        ):
            # Pass Div. 2 ID first (resolves to canonical 1900A), then Div. 1 ID
            # (duplicate!), then 1902E (reused title from another year -> rejected!)
            await Codeforces.addpool.callback(cog, ctx, problems='1901C 1900A 1902E')

        mock_standings.assert_awaited_once_with(contest_id=1902, include_rows=False)
        rows = await bot.user_db.get_pool(ctx.author.id)
        assert [(r.problem_name, r.contest_id, r.p_index) for r in rows] == [
            ('Shared Div Problem', 1900, 'A')
        ]
        summary_embed = ctx.send.await_args_list[0].kwargs['embed']
        alert_embed = ctx.send.await_args_list[1].kwargs['embed']
        fields = {f.name: f.value for f in summary_embed.fields}
        assert fields['Added'] == '1'
        assert fields['Not added'] == '2'
        assert '1900A: [Shared Div Problem]' in fields['Added problems']
        assert '`1900A`' in fields['Not added problems']
        assert '`1902E`' in fields['Not added problems']
        assert '1900A' in alert_embed.description
        assert 'duplicate' in alert_embed.description

    async def test_addpool_adds_up_to_100_cap_and_rejects_overflow(self, cog_env):
        cog, ctx, bot, _ = cog_env
        existing = [
            _make_problem(contestId=1, index=str(i), name=f'Existing {i}', rating=3000)
            for i in range(1, 99)
        ]
        await bot.user_db.add_to_pool(ctx.author.id, existing)

        new_probs = [
            _make_problem(contestId=1900, index='A', name='New A', rating=3000),
            _make_problem(contestId=1900, index='B', name='New B', rating=3000),
            _make_problem(contestId=1900, index='C', name='New C', rating=3000),
        ]
        bot.cf_cache.problem_cache.problems = new_probs
        bot.cf_cache.problem_cache.problem_by_name = {p.name: p for p in new_probs}

        ctx.interaction = MagicMock()
        with (
            patch(
                'tle.util.codeforces_common.resolve_handles',
                AsyncMock(return_value=('tourist',)),
            ),
            patch('tle.util.codeforces_api.user.status', AsyncMock(return_value=[])),
            patch('tle.util.codeforces_common.is_contest_writer', return_value=False),
        ):
            await Codeforces.addpool.callback(cog, ctx, problems='1900A 1900B 1900C')

        ctx.defer.assert_awaited_once()
        assert len(await bot.user_db.get_pool(ctx.author.id)) == 100
        summary_embed = ctx.send.await_args_list[0].kwargs['embed']
        alert_embed = ctx.send.await_args_list[1].kwargs['embed']
        fields = {f.name: f.value for f in summary_embed.fields}
        assert fields['Added'] == '2'
        assert fields['Not added'] == '1'
        assert fields['Current pool size'] == '100 / 100'
        assert '`1900C`' in fields['Not added problems']
        assert '1900C' in alert_embed.description
        assert 'pool is full' in alert_embed.description


# --- active_challenge ---


class TestActiveChallenge:
    async def test_no_active_challenge_for_self(self, cog_env):
        cog, ctx, _, _ = cog_env
        with pytest.raises(
            CodeforcesCogError, match='^You do not have an active challenge$'
        ):
            await Codeforces.active_challenge.callback(cog, ctx)

    async def test_no_active_challenge_for_other_member(self, cog_env):
        cog, ctx, _, _ = cog_env
        other = MagicMock(spec=discord.Member)
        other.id = 99999
        other.mention = '<@99999>'
        with pytest.raises(
            CodeforcesCogError, match='<@99999> does not have an active challenge'
        ):
            await Codeforces.active_challenge.callback(cog, ctx, other)

    async def test_shows_challenge_with_nogud_wait_and_hidden_rating(self, cog_env):
        cog, ctx, bot, _ = cog_env
        ctx.author.display_name = 'Tourist'
        problem = _make_problem(
            contestId=1, index='C', name='Secret Problem', rating=3200
        )
        now = 1_700_000_000
        issue_time = now - 3600  # 1 hour ago -> 2 hours left for ;nogud
        await bot.user_db.new_challenge(ctx.author.id, issue_time, problem, 200)
        original = await bot.user_db.check_challenge(ctx.author.id)

        fixed_now = datetime.datetime.fromtimestamp(now)
        with patch('tle.cogs.codeforces.datetime') as mock_dt:
            mock_dt.datetime.now.return_value = fixed_now
            await Codeforces.active_challenge.callback(cog, ctx)

        ctx.send.assert_awaited_once()
        message = ctx.send.await_args.args[0]
        embed = ctx.send.await_args.kwargs['embed']
        assert 'Tourist' in message
        assert embed.title == 'C. Secret Problem'
        assert embed.url == problem.url
        assert embed.description == 'Round #1'

        fields = {field.name: field.value for field in embed.fields}
        assert fields['Assigned'] == '1 hour ago'
        assert fields['Skip (;nogud)'] == 'Available in 2 hours'

        rendered = ' '.join(
            [message, embed.title or '', embed.description or '', *fields.values()]
        )
        assert '3200' not in rendered
        assert '200' not in rendered
        assert 'Rating' not in fields
        assert await bot.user_db.check_challenge(ctx.author.id) == original

    async def test_shows_nogud_available_now(self, cog_env):
        cog, ctx, bot, _ = cog_env
        ctx.author.display_name = 'Tourist'
        problem = _make_problem(
            contestId=1, index='B', name='Older Problem', rating=3100
        )
        now = 1_700_000_000
        issue_time = now - 4 * 3600  # 4 hours ago -> ;nogud available now
        await bot.user_db.new_challenge(ctx.author.id, issue_time, problem, 100)

        fixed_now = datetime.datetime.fromtimestamp(now)
        with patch('tle.cogs.codeforces.datetime') as mock_dt:
            mock_dt.datetime.now.return_value = fixed_now
            await Codeforces.active_challenge.callback(cog, ctx)

        embed = ctx.send.await_args.kwargs['embed']
        fields = {field.name: field.value for field in embed.fields}
        assert fields['Assigned'] == '4 hours ago'
        assert fields['Skip (;nogud)'] == 'Available now'

    async def test_checks_other_member_and_escapes_mentions(self, cog_env):
        cog, ctx, bot, _ = cog_env
        other = MagicMock(spec=discord.Member)
        other.id = 99999
        other.display_name = '@everyone'
        other.mention = '<@99999>'
        problem = _make_problem(
            contestId=1, index='A', name='Friend Problem', rating=2800
        )
        now = 1_700_000_000
        await bot.user_db.new_challenge(other.id, now - 1800, problem, -200)
        original = await bot.user_db.check_challenge(other.id)

        fixed_now = datetime.datetime.fromtimestamp(now)
        with patch('tle.cogs.codeforces.datetime') as mock_dt:
            mock_dt.datetime.now.return_value = fixed_now
            await Codeforces.active_challenge.callback(cog, ctx, other)

        message = ctx.send.await_args.args[0]
        embed = ctx.send.await_args.kwargs['embed']
        assert '@everyone' not in message
        assert embed.title == 'A. Friend Problem'
        assert embed.url == problem.url
        fields = {field.name: field.value for field in embed.fields}
        assert fields['Assigned'] == '30 minutes ago'
        assert fields['Skip (;nogud)'] == 'Available in 2 hours 30 minutes'
        assert await bot.user_db.check_challenge(other.id) == original

    async def test_handles_missing_contest_in_cache(self, cog_env):
        cog, ctx, bot, _ = cog_env
        ctx.author.display_name = 'Tourist'
        bot.cf_cache.contest_cache.get_contest.side_effect = ContestNotFound(999)
        problem = _make_problem(
            contestId=999, index='D', name='Uncached Contest', rating=3000
        )
        now = 1_700_000_000
        await bot.user_db.new_challenge(ctx.author.id, now - 60, problem, 0)

        fixed_now = datetime.datetime.fromtimestamp(now)
        with patch('tle.cogs.codeforces.datetime') as mock_dt:
            mock_dt.datetime.now.return_value = fixed_now
            await Codeforces.active_challenge.callback(cog, ctx)

        embed = ctx.send.await_args.kwargs['embed']
        assert embed.title == 'D. Uncached Contest'
        assert embed.url == problem.url
        assert embed.description is None

    def test_help_and_slash_command_metadata(self):
        assert Codeforces.active_challenge.app_command is not None
        assert 'member' in Codeforces.active_challenge.usage
        assert ';nogud' in Codeforces.active_challenge.help
        assert 'rating hidden' in Codeforces.active_challenge.help.lower()


async def test_gitlog_preserves_historical_points(cog_env):
    cog, ctx, bot, _ = cog_env
    ctx.author = MagicMock(spec=discord.Member)
    ctx.author.id = 12345
    ctx.author.display_name = 'Tourist'
    older = _make_problem(name='Old challenge', rating=3300)
    newer = _make_problem(name='New challenge', rating=3300)
    bot.cf_cache.problem_cache.problem_by_name = {p.name: p for p in (older, newer)}
    for issue, problem, score in ((1000, older, 23), (3000, newer, 34)):
        await bot.user_db.new_challenge(ctx.author.id, issue, problem, 300)
        active = await bot.user_db.check_challenge(ctx.author.id)
        await bot.user_db.complete_challenge(ctx.author.id, active[0], issue + 1, score)
    await bot.user_db.conn.execute(
        'UPDATE challenge SET points_awarded = NULL WHERE problem_name = ?',
        (older.name,),
    )
    await bot.user_db.conn.commit()
    await Codeforces.gitlog.callback(cog, ctx)
    new_line, old_line = ctx.send.await_args.kwargs['embed'].description.splitlines()
    assert new_line.endswith('[+34]')
    assert old_line.endswith('[+23]')


async def test_force_nogud_without_active_challenge(cog_env):
    cog, ctx, _, _ = cog_env
    member = MagicMock(spec=discord.Member)
    member.id = 67890
    member.mention = '<@67890>'
    with pytest.raises(CodeforcesCogError, match='no active challenge'):
        await Codeforces._nogud.callback(cog, ctx, member)


async def test_force_nogud_skips_active_challenge(cog_env):
    cog, ctx, bot, problems = cog_env
    member = MagicMock(spec=discord.Member)
    member.id = 67890
    await bot.user_db.new_challenge(member.id, 1000, problems[0], 0)
    await Codeforces._nogud.callback(cog, ctx, member)
    ctx.send.assert_awaited_once_with('Challenge skip forced.')
    assert await bot.user_db.check_challenge(member.id) is None


# --- gimme ---


class TestGimme:
    @patch('tle.cogs.codeforces.cf')
    @patch('tle.cogs.codeforces.cf_common')
    async def test_returns_embed(self, mock_cf_common, mock_cf, cog_env):
        cog, ctx, bot, problems = cog_env

        # Mock resolve_handles
        mock_cf_common.resolve_handles = AsyncMock(return_value=['tourist'])
        mock_cf_common.parse_tags.return_value = []
        mock_cf_common.parse_rating.return_value = 3000
        mock_cf_common.is_contest_writer.return_value = False
        mock_cf_common.user_guard = MagicMock(side_effect=lambda **kwargs: lambda f: f)
        mock_cf_common.active_groups = {}

        # Mock cf.user.status — return no solved submissions
        mock_cf.user.status = AsyncMock(return_value=[])

        # Need to rebind fetch_cf_user since we need the handle
        bot.user_db.fetch_cf_user = AsyncMock(
            return_value=_make_user(handle='tourist', rating=3000)
        )

        problems.append(
            _make_problem(name='April Fools', rating=3000, tags=['*special problem'])
        )
        with patch('tle.cogs.codeforces.random.randrange', side_effect=lambda n: n - 1):
            await cog.gimme.callback(cog, ctx)
        ctx.send.assert_awaited_once()
        call_args = ctx.send.call_args
        assert 'tourist' in call_args.args[0]
        assert call_args.kwargs['embed'].title == 'A. Easy'

    @patch('tle.cogs.codeforces.cf')
    @patch('tle.cogs.codeforces.cf_common')
    async def test_no_problems_raises(self, mock_cf_common, mock_cf, cog_env):
        cog, ctx, bot, _ = cog_env

        mock_cf_common.resolve_handles = AsyncMock(return_value=['tourist'])
        mock_cf_common.parse_tags.return_value = []
        mock_cf_common.parse_rating.return_value = 9999  # impossible rating
        mock_cf_common.is_contest_writer.return_value = False
        mock_cf_common.user_guard = MagicMock(side_effect=lambda **kwargs: lambda f: f)
        mock_cf_common.active_groups = {}

        mock_cf.user.status = AsyncMock(return_value=[])

        bot.user_db.fetch_cf_user = AsyncMock(
            return_value=_make_user(handle='tourist', rating=9999)
        )

        with pytest.raises(CodeforcesCogError, match='not found'):
            await cog.gimme.callback(cog, ctx)
