"""Integration tests for tle.cogs.codeforces — Codeforces cog commands."""

import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from tle.cogs.codeforces import (
    _RECENCY_HALF_LIFE_SECONDS,
    Codeforces,
    CodeforcesCogError,
)
from tle.util.cache import ContestNotFound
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
async def cog_env(user_db):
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
    cf_cache.contest_cache.get_contest.return_value = contest
    cf_cache.contest_cache.contest_by_id = {1: contest}
    bot.cf_cache = cf_cache

    cog = Codeforces(bot)

    # Mock context
    ctx = MagicMock()
    ctx.send = AsyncMock()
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


@pytest.mark.parametrize('selected_index', [0, 2])
async def test_gitgud_default_range_samples_eligible_problems_and_stores_actual_delta(
    cog_env, selected_index
):
    cog, ctx, bot, _ = cog_env
    eligible = [
        _make_problem(name='Lower bound', rating=2500),
        _make_problem(name='At rating', rating=3000),
        _make_problem(name='Upper bound', rating=3500),
    ]
    attempted = _make_problem(name='Attempted', rating=3000)
    skipped = _make_problem(name='Skipped', rating=3000)
    await bot.user_db.new_challenge(ctx.author.id, 1000, skipped, 0)
    active = await bot.user_db.check_challenge(ctx.author.id)
    await bot.user_db.skip_challenge(ctx.author.id, active[0], Gitgud.NOGUD)
    bot.cf_cache.problem_cache.problems = eligible + [
        attempted,
        skipped,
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
