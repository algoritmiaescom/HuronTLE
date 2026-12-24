import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tle.cogs.contests import ContestCogError, Contests
from tle.util import codeforces_api as cf, paginator
from tle.util.ranklist import Ranklist

pytestmark = pytest.mark.integration


async def test_public_standings_uses_anonymous_get_without_filters():
    payload = {'contest': {'id': 2289}, 'problems': [], 'rows': []}
    with patch.object(cf, '_query_api', AsyncMock(return_value=payload)) as query:
        contest, _, _ = await cf.contest.public_standings(contest_id=2289)
    assert contest.id == 2289
    query.assert_awaited_once_with(
        'contest.standings', {'contestId': 2289}, method='GET'
    )


async def test_ranklist_omits_handles_without_standings_or_ratings():
    contest = cf.Contest(2289, 'Round 1137', 0, 7200, 'CF', 'FINISHED', None)
    ranklist = Ranklist(contest, [], [], time.time(), is_rated=True)
    ranklist.rating_changes_by_handle = {
        'rateduser': cf.RatingChange(
            2289, contest.name, 'RatedUser', 3000, 0, 1500, 1520
        )
    }
    cache = SimpleNamespace(get_contest=lambda _: contest)
    bot = SimpleNamespace(cf_cache=SimpleNamespace(contest_cache=cache))
    cog = Contests(bot)
    channel = SimpleNamespace(send=AsyncMock())

    with (
        patch.object(cf, '_query_api', AsyncMock()) as query,
        patch.object(paginator, 'paginate', AsyncMock()) as paginate,
    ):
        await cog._show_ranklist(
            channel, contest.id, ['RATEDUSER', 'virtualuser'], ranklist
        )
        with pytest.raises(ContestCogError, match='None of the handles are present'):
            await cog._show_ranklist(channel, contest.id, ['virtualuser'], ranklist)

    query.assert_not_awaited()
    channel.send.assert_not_awaited()
    assert paginate.await_count == 1
    pages = paginate.await_args.args[1]
    assert len(pages) == 1
    rating_page = pages[0][1]
    assert '3000. **RatedUser** · Δ +20' in rating_page.description
    assert 'Problem scores unavailable' in rating_page.description


async def test_unofficial_rows_share_table_without_deltas():
    contest = cf.Contest(2294, 'Regular round', 0, 7200, 'CF', 'FINISHED', None)
    problem = cf.make_from_dict(cf.Problem, {'index': 'A', 'points': 500})
    official_party = cf.Party(
        contest.id, [cf.Member('Official')], 'CONTESTANT', None, None, False, None, None
    )
    official_row = cf.RanklistRow(
        official_party, 14, 450, 0, [cf.ProblemResult(450, None, 0, 'FINAL', 1500)]
    )
    ranklist = Ranklist(contest, [problem], [official_row], time.time(), is_rated=True)
    ranklist.set_deltas({'Official': 20, 'Virtual': 99, 'Outside': -99})
    cache = SimpleNamespace(get_contest=lambda _: contest)
    cog = Contests(SimpleNamespace(cf_cache=SimpleNamespace(contest_cache=cache)))
    channel = SimpleNamespace(send=AsyncMock())

    def submission(mode, elapsed, verdict='OK'):
        return {
            'id': elapsed,
            'author': {'participantType': mode, 'startTimeSeconds': 1000},
            'creationTimeSeconds': 1000 + elapsed,
            'relativeTimeSeconds': elapsed,
            'problem': {'index': 'A', 'points': 500},
            'verdict': verdict,
        }

    with (
        patch(
            'tle.util.vc_rating.get_submissions',
            AsyncMock(
                side_effect=[
                    [submission('PRACTICE', 120)],
                    [submission('VIRTUAL', 120), submission('VIRTUAL', 7300)],
                    [
                        submission('OUT_OF_COMPETITION', 120, 'WRONG_ANSWER'),
                        submission('OUT_OF_COMPETITION', 600),
                    ],
                ]
            ),
        ),
        patch.object(paginator, 'paginate', AsyncMock()) as paginate,
    ):
        handles = ['Official', 'Virtual', 'Outside']
        rows, failed = await cog._public_unofficial_standings(
            contest, [problem], handles
        )
        assert failed == 0
        await cog._show_ranklist(
            channel, contest.id, handles, ranklist, unofficial=rows
        )

    ((table, embed),) = paginate.await_args.args[1]
    assert embed is None
    assert '\N{INCREMENT}' in table
    lines = table.splitlines()
    virtual = next(line for line in lines if 'Virtual [V]' in line)
    official = next(line for line in lines if 'Official:' in line)
    outside = next(line for line in lines if 'Outside [OOC]' in line)
    assert lines.index(virtual) < lines.index(official) < lines.index(outside)
    assert virtual.split() == ['—', 'Virtual', '[V]:', '496', '496']
    assert official.split() == ['14', 'Official:', '450', '450', '+20']
    assert outside.split() == ['—', 'Outside', '[OOC]:', '430', '430']


async def test_public_ranklist_edits_once_after_both_unofficial_modes_arrive():
    import asyncio

    contest = cf.Contest(2294, 'Regular round', 0, 7200, 'CF', 'FINISHED', None)
    ranklist = Ranklist(contest, [], [], time.time(), is_rated=False)
    cog = Contests(SimpleNamespace())
    message = SimpleNamespace(edit=AsyncMock())
    ctx = SimpleNamespace(send=AsyncMock(return_value=message))
    official = [('Official table', None)]
    combined = [('Official + [V] + [OOC]', None)]
    started = asyncio.Event()
    finished = asyncio.Event()

    async def collect(*args):
        started.set()
        await finished.wait()
        return ['virtual', 'out of competition'], 0

    with (
        patch.object(cog, '_public_unofficial_standings', side_effect=collect),
        patch.object(cog, '_ranklist_pages', side_effect=[official, combined]),
    ):
        task = asyncio.create_task(cog._show_public_ranklist(ctx, ['Tester'], ranklist))
        await started.wait()
        ctx.send.assert_awaited_once_with('Official table', embed=None)
        message.edit.assert_not_awaited()
        finished.set()
        await task

    message.edit.assert_awaited_once_with(content=combined[0][0], embed=None)


async def test_ranklist_reuses_empty_submission_results():
    from tle.cogs.contests import _ranklist_submissions

    with patch(
        'tle.util.vc_rating.get_submissions', AsyncMock(return_value=[])
    ) as fetch:
        for _ in range(2):
            assert await _ranklist_submissions(9999, 'unratedtester') == []
    fetch.assert_awaited_once_with(9999, 'unratedtester')


async def test_ranklist_caches_missing_handles_without_blocking_unofficial_rows():
    contest = cf.Contest(2294, 'Regular round', 0, 7200, 'CF', 'FINISHED', None)
    problem = cf.make_from_dict(cf.Problem, {'index': 'A', 'points': 500})
    cog = Contests(SimpleNamespace())
    handles = ['OldHandle', 'ValidHandle']

    async def submissions(contest_id, handle):
        if handle == 'oldhandle':
            raise cf.TrueApiError(
                'HTTP Error 400, handle: User with handle OldHandle not found'
            )
        return [
            {
                'id': index,
                'author': {'participantType': mode, 'startTimeSeconds': 1000},
                'creationTimeSeconds': 1100,
                'relativeTimeSeconds': 100,
                'problem': {'index': 'A'},
                'verdict': 'OK',
            }
            for index, mode in enumerate(['VIRTUAL', 'OUT_OF_COMPETITION'])
        ]

    with patch(
        'tle.util.vc_rating.get_submissions', AsyncMock(side_effect=submissions)
    ) as fetch:
        for _ in range(2):
            rows, unavailable = await cog._public_unofficial_standings(
                contest, [problem], handles
            )
            assert unavailable == 0
            assert [(handle, row.party.participantType) for handle, row in rows] == [
                ('ValidHandle', 'VIRTUAL'),
                ('ValidHandle', 'OUT_OF_COMPETITION'),
            ]

    assert fetch.await_count == 2


async def test_ranklist_does_not_cache_other_api_errors():
    from tle.cogs.contests import _ranklist_submissions

    error = cf.TrueApiError('HTTP Error 400, contestId: Contest not found')
    with patch(
        'tle.util.vc_rating.get_submissions', AsyncMock(side_effect=[error, []])
    ) as fetch:
        with pytest.raises(cf.TrueApiError, match='Codeforces API error'):
            await _ranklist_submissions(9998, 'tester')
        assert await _ranklist_submissions(9998, 'tester') == []
    assert fetch.await_count == 2
