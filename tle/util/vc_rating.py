"""Score a rated virtual and exchange Elo only among its participants."""

import math
from collections import defaultdict
from itertools import combinations

from tle.util import codeforces_api as cf

_K = 32
_UNJUDGED = {None, 'TESTING', 'SUBMITTED'}
_NO_PENALTY = {'COMPILATION_ERROR', 'FAILED', 'SKIPPED', 'REJECTED', 'CRASHED'}


class VirtualRatingError(Exception):
    pass


async def get_contest(contest_id):
    payload = await cf._query_api(
        'contest.list',
        {'gym': str(contest_id >= cf.GYM_ID_THRESHOLD).lower()},
        method='GET',
    )
    for contest in payload:
        if contest['id'] == contest_id:
            if contest['phase'] != 'FINISHED' or not contest.get('durationSeconds'):
                raise VirtualRatingError(
                    'This contest must be finished and have a published duration.'
                )
            return cf.make_from_dict(cf.Contest, contest)
    raise VirtualRatingError(
        'This contest is not listed as a public Codeforces round or Gym.'
    )


async def get_submissions(contest_id, handle):
    return await cf._query_api(
        'contest.status', {'contestId': contest_id, 'handle': handle}, method='GET'
    )


def virtual_submissions(submissions, start, end, duration):
    sessions = defaultdict(list)
    for sub in submissions:
        author = sub['author']
        if author['participantType'] != 'VIRTUAL':
            continue
        submitted = sub['creationTimeSeconds']
        elapsed = sub['relativeTimeSeconds']
        joined = author.get('startTimeSeconds')
        if joined is None:
            joined = submitted - elapsed
        # The API records submission and session timestamps in whole seconds.
        if (
            int(start) <= joined <= end
            and int(start) <= submitted <= end
            and 0 <= elapsed <= duration
        ):
            sessions[joined].append(sub)
    if not sessions:
        return []
    return sorted(
        sessions[min(sessions)], key=lambda sub: (sub['creationTimeSeconds'], sub['id'])
    )


def scores_for(submissions_by_handle, contest_type):
    """Return comparable score tuples and the scoring method for this VC."""
    judged = [
        submission
        for entries in submissions_by_handle.values()
        for submission in entries
    ]
    if any(sub.get('verdict') in _UNJUDGED for sub in judged):
        raise VirtualRatingError('Some virtual submissions are still being judged.')

    mode = contest_type
    if mode == 'CF' and any(
        sub['verdict'] == 'OK' and sub['problem'].get('points') is None
        for sub in judged
    ):
        mode = 'ICPC'
    if mode == 'IOI' and (
        not any(sub.get('points') is not None for sub in judged)
        or any(sub['verdict'] == 'OK' and sub.get('points') is None for sub in judged)
    ):
        mode = 'ICPC'

    scores = {}
    for handle, submissions in submissions_by_handle.items():
        results = problem_results_for(submissions, mode)
        scores[handle] = (
            sum(result.points for result in results.values()),
            -sum(result.penalty or 0 for result in results.values()),
        )
    return scores, mode


def problem_results_for(submissions, mode, base_points=None):
    """Reconstruct per-problem results from ordered contest submissions."""
    attempts = defaultdict(int)
    results = {}
    for sub in submissions:
        index = sub['problem']['index']
        verdict = sub['verdict']
        if verdict in _UNJUDGED:
            continue
        if mode == 'IOI':
            points = sub.get('points')
            previous = results.get(index)
            if points is not None and (previous is None or points > previous.points):
                results[index] = cf.ProblemResult(
                    points, None, 0, 'FINAL', sub['relativeTimeSeconds']
                )
            continue
        if index in results:
            continue
        if verdict == 'OK':
            minutes = sub['relativeTimeSeconds'] // 60
            penalty = None
            if mode == 'CF':
                base = sub['problem'].get('points')
                if base is None and base_points is not None:
                    base = base_points.get(index)
                base = int(base or 0)
                points = max(
                    base * 3 // 10, base - base * minutes // 250 - 50 * attempts[index]
                )
            else:
                points = 1
                penalty = minutes + 20 * attempts[index]
            results[index] = cf.ProblemResult(
                points, penalty, attempts[index], 'FINAL', sub['relativeTimeSeconds']
            )
        elif verdict not in _NO_PENALTY:
            attempts[index] += 1
    for index, count in attempts.items():
        results.setdefault(index, cf.ProblemResult(0, None, count, 'FINAL', None))
    return results


def elo_deltas(ratings, scores):
    """Average pairwise Elo and round to integers without creating rating points."""
    handles = sorted(scores)
    raw = dict.fromkeys(handles, 0.0)
    for first, second in combinations(handles, 2):
        actual = (
            1
            if scores[first] > scores[second]
            else 0
            if scores[first] < scores[second]
            else 0.5
        )
        difference = (ratings[second] - ratings[first]) / 400
        expected = 1 / (1 + 10 ** max(-300, min(300, difference)))
        delta = _K * (actual - expected) / (len(handles) - 1)
        raw[first] += delta
        raw[second] -= delta
    rounded = {handle: math.floor(raw[handle]) for handle in handles}
    remainders = sorted(
        handles, key=lambda handle: raw[handle] - rounded[handle], reverse=True
    )
    for handle in remainders[: -sum(rounded.values())]:
        rounded[handle] += 1
    return rounded


async def get_results(vc, members):
    contest = await get_contest(vc['contest_id'])
    participating = {}
    absent = []
    for member in members:
        submissions = await get_submissions(contest.id, member.handle)
        scoped = virtual_submissions(
            submissions, vc['start_time'], vc['finish_time'], contest.durationSeconds
        )
        if scoped:
            participating[member.handle] = scoped
        else:
            absent.append(member.handle)

    old_ratings = {member.handle: member.starting_rating for member in members}
    scores, mode = scores_for(participating, contest.type)
    deltas = elo_deltas(old_ratings, scores)
    return {
        'vc_id': vc['id'],
        'contest_id': contest.id,
        'method': 'local_elo',
        'scoring': mode,
        'absent': absent,
        'applied': False,
        'participants': [
            {
                'handle': handle,
                'old_rating': old_ratings[handle],
                'delta': deltas[handle],
                'points': scores[handle][0],
                'penalty': -scores[handle][1],
            }
            for handle in sorted(scores, key=scores.get, reverse=True)
        ],
    }
