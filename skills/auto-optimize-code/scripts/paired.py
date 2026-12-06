#!/usr/bin/env python3
"""Paired separate-process timing of two versions, with a stopping rule.

	python3 paired.py --a DIR_A --b DIR_B --cmd 'python3 probe.py --src {src}'

Each pair runs the command once for each side, in a fresh process, alternating
which side goes first (the side run first in a pair can be the slower one,
so a fixed order hands the second a fake win). Each side keeps its
own compiler cache, `<DIR>/.paired-cache`, warmed by one unrecorded run before
the first pair, so no pair times a compile.

The command prints the seconds it measured as the last number on its last
line of stdout, and exits non-zero if its output is wrong; any failure stops
the comparison. `{src}` is the side's directory and `{side}` its name, `a` or
`b`.

At each planned look, the two-sided exact sign-test p-value is multiplied by
the number of planned looks (Bonferroni). The adjusted p controls the chance
of any false rejection over this comparison under independent fair signs.
The default 8 through 24 pairs give 17 looks. A unanimous result stops at 13.

Warm-ups price the minimum and maximum pairs. --cap-hours bounds total wall
time including both warm-ups. Exit 3 means the budget was exhausted or too
small for the minimum. Exit 4 means an individual run exceeded its timeout.
"""

import os
import sys
import json
import math
import time
import argparse
import statistics

from probe_run import run_probe


def sign_test(wins, losses):
	"""Exact two-sided sign test; ties are dropped before calling."""

	n = wins + losses

	if n == 0:
		return 1.0

	k = min(wins, losses)
	tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n

	return min(1.0, 2 * tail)


def run_once(args, side, directory, timeout=None):
	return run_probe(args.cmd, directory, side, os.path.join(directory,
		'.paired-cache'), args.env, args.regex, timeout)


def price(warm, min_pairs, max_pairs):
	"""`(seconds a pair, hours at min_pairs, hours at max_pairs)` from the
	wall seconds of each side's unrecorded run."""

	pair = warm['a'] + warm['b']

	return pair, min_pairs * pair / 3600, max_pairs * pair / 3600


def main(argv=None):
	parser = argparse.ArgumentParser(description=__doc__,
		formatter_class=argparse.RawDescriptionHelpFormatter)
	parser.add_argument('--a', required=True, help='directory of version A')
	parser.add_argument('--b', required=True, help='directory of version B')
	parser.add_argument('--cmd', required=True, help='the timing command; '
		'{src} and {side} are substituted')
	parser.add_argument('--env', action='append', default=[],
		help='KEY=VALUE for every run, e.g. NUMBA_NUM_THREADS=1; repeatable')
	parser.add_argument('--min-pairs', type=int, default=8)
	parser.add_argument('--max-pairs', type=int, default=24)
	parser.add_argument('--alpha', type=float, default=0.005)
	parser.add_argument('--direction', choices=('min', 'max'), default='min',
		help='min: smaller is better (seconds); max: larger is better')
	parser.add_argument('--log', help='append one line per run to this file')
	parser.add_argument('--regex', help='a pattern whose first group is the '
		'seconds on the command\'s last line (default: its last number)')
	parser.add_argument('--cap-hours', type=float, help='total wall-time cap including '
		'both warm-ups and all recorded runs, exit 3 on exhaustion')
	parser.add_argument('--run-timeout', type=float, help='per-process limit in seconds, '
		'including warm-ups when specified. Recorded runs default to ten times '
		'the warm-up plus 60 seconds')
	parser.add_argument('--json', action='store_true')
	args = parser.parse_args(argv)

	if args.min_pairs < 1 or args.max_pairs < args.min_pairs:
		parser.error('--max-pairs ({}) must be at least 1 and at least '
			'--min-pairs ({})'.format(args.max_pairs, args.min_pairs))

	if not 0 < args.alpha < 1:
		parser.error('--alpha must be between zero and one')
	for value in (args.cap_hours, args.run_timeout):
		if value is not None and (not math.isfinite(value) or value <= 0):
			parser.error('time limits must be positive and finite')

	looks = args.max_pairs - args.min_pairs + 1
	deadline = time.monotonic() + args.cap_hours * 3600 if args.cap_hours else None
	sides = {'a': os.path.abspath(args.a), 'b': os.path.abspath(args.b)}

	for side, directory in sides.items():
		if not os.path.isdir(directory):
			sys.exit('--{} {} is not a directory'.format(side, directory))

	log = open(args.log, 'a') if args.log else None

	warm = {}

	def timed_run(side, limit=None):
		remaining = deadline - time.monotonic() if deadline is not None else None
		budget_first = remaining is not None and (limit is None or remaining <= limit)
		if budget_first and remaining <= 0:
			print('over the cap of {:g} h'.format(args.cap_hours), file=sys.stderr)
			raise SystemExit(3)
		try:
			return run_once(args, side, sides[side], remaining if budget_first else limit)
		except SystemExit as exc:
			if exc.code == 4 and budget_first:
				print('over the cap of {:g} h'.format(args.cap_hours), file=sys.stderr)
				raise SystemExit(3) from exc
			raise

	for side in ('a', 'b'):
		start = time.monotonic()
		timed_run(side, args.run_timeout)
		warm[side] = time.monotonic() - start

	pair, least, most = price(warm, args.min_pairs, args.max_pairs)
	line = ('priced: a pair is about {:.0f} s (a {:.0f} s, b {:.0f} s); {} to '
		'{} pairs take {:.2f} to {:.2f} h'.format(pair, warm['a'], warm['b'],
		args.min_pairs, args.max_pairs, least, most))

	if log:
		log.write(line + '\n')
		log.flush()

	if deadline is not None and least * 3600 > deadline - time.monotonic():
		print('over the cap of {:g} h: {}'.format(args.cap_hours, line),
			file=sys.stderr)
		return 3

	limit = {side: args.run_timeout or 10 * warm[side] + 60 for side in warm}

	diffs, p, stopped = [], 1.0, 'max-pairs'

	for index in range(args.max_pairs):
		order = ('a', 'b') if index % 2 == 0 else ('b', 'a')
		seconds = {}

		for side in order:
			seconds[side] = timed_run(side, limit[side])

			if log:
				log.write('pair {} {} {:.9g}\n'.format(index + 1, side,
					seconds[side]))
				log.flush()

		diffs.append(seconds['b'] - seconds['a'])
		better = [d < 0 if args.direction == 'min' else d > 0 for d in diffs]
		wins = sum(better)
		ties = sum(d == 0 for d in diffs)
		raw_p = sign_test(wins, len(diffs) - wins - ties)
		p = min(1.0, looks * raw_p)

		if len(diffs) >= args.min_pairs and p < args.alpha:
			stopped = 'sign test'
			break

	if log:
		log.close()

	wins = sum(d < 0 if args.direction == 'min' else d > 0 for d in diffs)
	median = statistics.median(diffs)

	if p < args.alpha and median != 0:
		verdict = 'B better' if (median < 0) == (args.direction == 'min') \
			else 'B worse'
	else:
		verdict = 'no difference resolved'

	result = {'pairs': len(diffs), 'median_b_minus_a': median,
		'mean_b_minus_a': statistics.mean(diffs), 'b_better_in': wins,
		'p': p, 'raw_p': raw_p, 'planned_looks': looks,
		'method': 'Bonferroni over planned looks', 'alpha': args.alpha, 'stopped_by': stopped,
		'verdict': verdict, 'diffs': diffs}

	if args.json:
		print(json.dumps(result, indent='\t'))
	else:
		print('paired, B - A: median {:+.3g}, B better in {}/{}, sign test '
			'p = {:.3g} -> {} (stopped by {})'.format(median, wins,
				len(diffs), p, verdict, stopped))

	return 0


if __name__ == '__main__':
	sys.exit(main())
