"""Install, list, locate and check the skills for Claude Code, Codex or Antigravity.

	auto-optimize install [SKILL ...] [--project [DIR] | -d DIR] [--symlink]
	                      [-f]
	auto-optimize uninstall [SKILL ...] [--project [DIR] | -d DIR] [-f]
	auto-optimize list
	auto-optimize path [SKILL] [--bundled]
	auto-optimize doctor

Choose a client with --client. The default is Claude Code. With no skill name,
use auto-optimize-code on Linux for Claude Code and auto-optimize elsewhere.
Only the install command copies a skill into a client's discovery directory.

Standard library only, Python 3.9 or later.
"""

import os
from pathlib import Path
import re
import sys
import json
import time
import shutil
import argparse
import datetime
import subprocess

from . import __version__

PREFIX = 'auto-optimize-'
CLASSIC = 'auto-optimize-code'
PORTABLE = 'auto-optimize'
CLIENTS = ('claude', 'codex', 'antigravity')
MARKER = '.install.json'
PLUGIN_ID = 'auto-optimize@auto-optimize'
PYTHON_FLOOR = (3, 9)

# Never copied: caches a test run or a notebook leaves in the source, and the
# marker, which each install writes fresh.
IGNORE = shutil.ignore_patterns('__pycache__', '*.pyc', '.pytest_cache',
	'.ipynb_checkpoints', MARKER)

# Imported by the dashboard, checked in the python3 the skill runs.
OPTIONAL = (
	('plotly', 'plotly', 'the dashboard charts and its static --export'),
	('IPython', 'ipython', 'showing the dashboard in a notebook'),
	('jupyterlab', 'jupyterlab', 'serving the dashboard notebook'),
	('psutil', 'psutil', 'the dashboard host and process panels'),
)


class InstallError(Exception):
	pass


###
# The shipped skills
###

def bundled_root():
	"""The folder of shipped skills: `skills/` inside the installed package,
	or `skills/` at the top of a source checkout."""

	here = os.path.dirname(os.path.abspath(__file__))

	for candidate in (os.path.join(here, 'skills'), os.path.normpath(
			os.path.join(here, os.pardir, os.pardir, 'skills'))):
		if os.path.isdir(candidate):
			return candidate

	raise InstallError('no skills folder in {} or in a source checkout above '
		'it; the package is incomplete'.format(here))


def bundled_skills():
	"""{name: folder} for every shipped skill, in name order."""

	root = bundled_root()

	return {name: os.path.join(root, name) for name in sorted(os.listdir(root))
		if os.path.isfile(os.path.join(root, name, 'SKILL.md'))}


def frontmatter_name(folder):
	"""The `name:` in a folder's SKILL.md frontmatter, or None."""

	try:
		with open(os.path.join(folder, 'SKILL.md'), encoding='utf-8') as handle:
			text = handle.read()
	except OSError:
		return None

	block = re.match(r'---\n(.*?)\n---\n', text, re.S)
	found = block and re.search(r'^name:\s*(\S+)\s*$', block.group(1), re.M)

	return found.group(1) if found else None


def skill_version(folder):
	"""The skill's VERSION file, or None."""

	try:
		with open(os.path.join(folder, 'VERSION')) as handle:
			return handle.read().strip() or None
	except OSError:
		return None


def choose(names, available):
	"""Full skill names for `names` (all of `available` when empty)."""

	if not names:
		return list(available)

	chosen = []

	for name in names:
		full = name if name in available or name.startswith(PREFIX) else PREFIX + name

		if full not in available:
			raise InstallError('no skill named {!r}; this package ships {}'
				.format(name, ', '.join(available) or 'none'))

		if full not in chosen:
			chosen.append(full)

	return chosen


###
# Where skills go
###

def config_dir():
	"""~/.claude, or $CLAUDE_CONFIG_DIR when set."""

	return os.environ.get('CLAUDE_CONFIG_DIR') or os.path.join(
		os.path.expanduser('~'), '.claude')


def default_skill(client):
	return CLASSIC if client == 'claude' and sys.platform.startswith('linux') else PORTABLE


def installed_default(client, found):
	preferred = default_skill(client)
	names = {item['name'] for item in found if not item.get('legacy')}
	return PORTABLE if PORTABLE in names and preferred not in names else preferred


def user_skills_dir(client='claude'):
	if client == 'claude':
		return os.path.join(config_dir(), 'skills')
	base = '.agents' if client == 'codex' else os.path.join('.gemini', 'config')
	return os.path.join(os.path.expanduser('~'), base, 'skills')


def project_skills_dir(project, client):
	return os.path.join(project, '.claude' if client == 'claude' else '.agents', 'skills')


def target_dir(args):
	"""The skills folder an install or uninstall acts on."""

	if args.directory:
		return os.path.abspath(os.path.expanduser(args.directory))

	if args.project is not None:
		return project_skills_dir(os.path.abspath(os.path.expanduser(args.project)), args.client)

	return user_skills_dir(args.client)


def ownership(dest, name):
	"""What is at `dest`: ('missing'|'copy'|'link'|'stale'|'foreign', why).

	`copy` carries this installer's marker; `link` is a symlink to a folder
	whose SKILL.md is named `name`; `stale` is a symlink to nothing. Anything
	else is `foreign`, and replacing it needs --force.
	"""

	if not os.path.lexists(dest):
		return 'missing', None

	if os.path.islink(dest):
		if not os.path.exists(dest):
			return 'stale', None
		if frontmatter_name(os.path.realpath(dest)) == name:
			return 'link', None
		return 'foreign', 'is a symlink to {}, which holds no {} skill'.format(
			os.readlink(dest), name)

	if os.path.isdir(dest) and os.path.isfile(os.path.join(dest, MARKER)):
		return 'copy', None

	return 'foreign', 'was not installed by auto-optimize (it has no ' \
		'{})'.format(MARKER)


def remove(path):
	if os.path.islink(path) or os.path.isfile(path):
		os.unlink(path)
	else:
		shutil.rmtree(path)


###
# install, uninstall
###

def install_one(name, source, skills_dir, symlink=False, force=False):
	"""Put the skill `name` from `source` at `skills_dir/name`, replacing an
	earlier install. Returns the destination.

	The new copy is built beside the destination and renamed into place, so a
	failure part-way leaves the previous install as it was.
	"""

	dest = os.path.join(skills_dir, name)
	kind, why = ownership(dest, name)

	if kind == 'foreign' and not force:
		raise InstallError('{} {}; re-run with --force to replace it'.format(
			dest, why))

	os.makedirs(skills_dir, exist_ok=True)
	staged = os.path.join(skills_dir, '.{}.new-{}'.format(name, os.getpid()))
	old = os.path.join(skills_dir, '.{}.old-{}'.format(name, os.getpid()))

	try:
		if symlink:
			os.symlink(os.path.realpath(source), staged, target_is_directory=True)
		else:
			shutil.copytree(source, staged, ignore=IGNORE)
			with open(os.path.join(staged, MARKER), 'w') as handle:
				json.dump({'name': name, 'version': skill_version(source),
					'installer': 'auto-optimize {}'.format(__version__),
					'source': os.path.realpath(source), 'mode': 'copy',
					'installed': datetime.datetime.now().isoformat(
						timespec='seconds')}, handle, indent='\t')
				handle.write('\n')
	except BaseException:
		if os.path.lexists(staged):
			remove(staged)
		raise

	moved = False

	try:
		if os.path.lexists(dest):
			os.rename(dest, old)
			moved = True
		os.rename(staged, dest)
	except BaseException:
		if moved and not os.path.lexists(dest):
			os.rename(old, dest)
		if os.path.lexists(staged):
			remove(staged)
		raise

	if moved:
		remove(old)

	return dest


def uninstall_one(name, skills_dir, force=False):
	"""Remove `skills_dir/name` if this installer put it there. Returns the
	removed path, or None when nothing was there."""

	dest = os.path.join(skills_dir, name)
	kind, why = ownership(dest, name)

	if kind == 'missing':
		return None

	if kind == 'foreign' and not force:
		raise InstallError('{} {}; re-run with --force to remove it'.format(
			dest, why))

	remove(dest)

	return dest


def install(args):
	skills = bundled_skills()
	skills_dir = target_dir(args)

	for name in choose(args.skills or [default_skill(args.client)], skills):
		dest = install_one(name, skills[name], skills_dir, args.symlink,
			args.force)
		print('installed {} {} at {}{}'.format(name, skill_version(
			skills[name]) or '', dest, ' -> ' + os.path.realpath(dest)
			if args.symlink else ''))

	if duplicates(installations(client=args.client)):
		print('note: a skill is installed more than once; `auto-optimize list --client {}` '
			'shows where'.format(args.client), file=sys.stderr)

	return 0


def uninstall(args):
	skills_dir = target_dir(args)
	skills = bundled_skills()
	names = args.skills
	if not names:
		preferred = default_skill(args.client)
		alternate = PORTABLE if preferred == CLASSIC else CLASSIC
		if (not os.path.lexists(os.path.join(skills_dir, preferred))
				and ownership(os.path.join(skills_dir, alternate), alternate)[0] in ('copy', 'link')):
			preferred = alternate
		names = [preferred]
	for name in choose(names, skills):
		removed = uninstall_one(name, skills_dir, args.force)
		print('removed {}'.format(removed) if removed else
			'{} is not installed in {}'.format(name, skills_dir))

	return 0


###
# Finding installed skills
###

def project_dirs(start=None, client='claude'):
	"""Client skill directories from the current directory up to the repository root."""

	start = os.path.realpath(start or os.getcwd())
	top = subprocess.run(['git', '-C', start, 'rev-parse', '--show-toplevel'],
		capture_output=True, encoding='utf-8', errors='replace') if shutil.which('git') else None
	top = os.path.realpath(top.stdout.strip()) if top and top.returncode == 0 \
		else start

	out, here = [], start

	while True:
		out.append(project_skills_dir(here, client))
		parent = os.path.dirname(here)
		if os.path.normcase(here) == os.path.normcase(top) or parent == here:
			break
		here = parent

	return out


def plugin_installs():
	"""[(scope, install path)] for the auto-optimize plugin, from Claude
	Code's record of installed plugins."""

	root = os.environ.get('CLAUDE_CODE_PLUGIN_CACHE_DIR') or os.path.join(
		config_dir(), 'plugins')

	try:
		with open(os.path.join(root, 'installed_plugins.json')) as handle:
			record = json.load(handle)
	except (OSError, ValueError):
		return []

	entries = (record.get('plugins') or {}).get(PLUGIN_ID) if isinstance(
		record, dict) else None

	if isinstance(entries, dict):
		entries = [entries]

	return [(entry.get('scope') or 'plugin', entry['installPath'])
		for entry in entries or [] if isinstance(entry, dict)
		and entry.get('installPath')]


def native_plugin_roots(client, start):
	"""Find installed plugin layouts without treating marketplace source checkouts as installations."""
	if client == 'claude':
		return [(scope, Path(root), PLUGIN_ID, None) for scope, root in plugin_installs()]
	if client == 'codex':
		base = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'plugins' / 'cache'
		manifests = [('user', p) for p in sorted(base.glob('*/bioopt/*/.codex-plugin/plugin.json'))]
	else:
		dirs = [('user', Path(user_skills_dir(client)).parent / 'plugins')]
		dirs += [('project', Path(folder).parent / 'plugins') for folder in project_dirs(start, client)]
		manifests = [(scope, path) for scope, folder in dirs for pattern in
			('*/.antigravity-plugin/plugin.json', '*/plugin.json') for path in sorted(folder.glob(pattern))]
	roots = {}
	for scope, manifest in manifests:
		try:
			info = json.loads(manifest.read_text(encoding='utf-8'))
		except (OSError, ValueError):
			continue
		if not isinstance(info, dict) or info.get('name') != 'bioopt':
			continue
		root = manifest.parent if manifest.parent.name[0] != '.' else manifest.parent.parent
		declared = None
		if client == 'codex' and 'skills' in info:
			paths = info['skills'] if isinstance(info['skills'], list) else [info['skills']]
			declared = {(root / p).resolve() for p in paths if isinstance(p, str)}
		roots[root.resolve()] = (scope, root, 'bioopt', declared)
	return list(roots.values())


def installations(start=None, client='claude'):
	"""Discover installed skills and managed plugin files visible to this client."""

	found, seen = [], set()
	shipped = set(bundled_skills())
	user = user_skills_dir(client)
	places = [('user', user)] + [('project', d) for d in project_dirs(start, client)
		if os.path.abspath(d) != os.path.abspath(user)]

	for scope, folder in places:
		if not os.path.isdir(folder):
			continue

		for name in sorted(os.listdir(folder)):
			path = os.path.join(folder, name)

			if path in seen or not os.path.isfile(os.path.join(path,
					'SKILL.md')):
				continue

			if (name == PORTABLE and frontmatter_name(path) == PORTABLE
					and not os.path.isfile(os.path.join(path, 'scripts', 'autoopt_control.py'))):
				if client != 'claude':
					continue
				seen.add(path)
				found.append({'name': name, 'version': None, 'scope': scope,
					'mode': 'earlier copy (before 1.0.0)', 'path': path,
					'legacy': True})
				continue

			# Another author's skill may share the prefix: only the shipped
			# names, or a folder this installer wrote, are ours.
			if name not in shipped and not (name.startswith(PREFIX) and
					os.path.exists(os.path.join(path, MARKER))):
				continue

			kind, _ = ownership(path, frontmatter_name(path) or name)

			if kind == 'stale' or not os.path.isfile(os.path.join(path,
					'SKILL.md')):
				continue

			seen.add(path)
			found.append({'name': frontmatter_name(path) or name,
				'version': skill_version(path), 'scope': scope,
				'mode': {'copy': 'copy', 'link': 'symlink'}.get(kind,
					'not installed by auto-optimize'), 'path': path})

	for scope, root, plugin_id, declared in native_plugin_roots(client, start):
		folder = os.path.join(root, 'skills')

		for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
			path = os.path.join(folder, name)

			if declared is not None and Path(path).resolve() not in declared and Path(folder).resolve() not in declared:
				continue
			if name in shipped and os.path.isfile(os.path.join(path, 'SKILL.md')):
				found.append({'name': frontmatter_name(path) or name,
					'version': skill_version(path), 'scope': scope,
					'mode': 'plugin ' + plugin_id, 'path': path})

	return found


def legacy_notes(found):
	"""A note for each earlier copy of the skill found."""

	return ['\nnote: {} holds the auto-optimize skill from before 1.0.0, '
		'named {}. Claude Code loads it beside auto-optimize-code, and the two '
		'answer the same requests; remove that folder.'.format(item['path'],
			PORTABLE) for item in found if item.get('legacy')]


def duplicates(found):
	"""Names installed more than once."""

	names = [item['name'] for item in found]

	return sorted({name for name in names if names.count(name) > 1})


def list_command(args):
	found = installations(client=args.client)

	if not found:
		print('no auto-optimize skill is installed for {}'.format(os.getcwd()))
		return 0

	rows = [(item['name'], item['version'] or '-', item['scope'],
		item['mode'], item['path']) for item in found]
	header = ('skill', 'version', 'scope', 'how', 'path')
	widths = [max(len(row[i]) for row in rows + [header]) for i in range(4)]

	for row in [header] + rows:
		print('  '.join(row[i].ljust(widths[i]) for i in range(4)) + '  '
			+ row[4])

	for note in legacy_notes(found):
		print(note)

	for name in duplicates(found):
		print('\nnote: {} is installed more than once for {}.'.format(name, args.client))

	return 0


def path_command(args):
	skills = bundled_skills()
	found = [] if args.bundled else installations(client=args.client)
	name = choose([args.skill or installed_default(args.client, found)], skills)[0]

	if args.bundled:
		print(skills[name])
		return 0

	for item in found:
		if item['name'] == name and not item.get('legacy'):
			print(item['path'])
			return 0

	print('{} is not installed; `auto-optimize install --client {} {}`'.format(
		name, args.client, name), file=sys.stderr)

	return 1


###
# doctor
###

def run(words):
	"""(exit code, stdout) of a command, or (None, '') when it cannot start."""

	try:
		done = subprocess.run(words, capture_output=True, text=True,
			timeout=60)
	except (OSError, subprocess.TimeoutExpired):
		return None, ''

	return done.returncode, done.stdout.strip()


def skill_python3(command='python3'):
	"""Find a client-visible interpreter outside transient installer environments."""

	own = os.path.normcase(os.path.realpath(os.path.join(sys.prefix,
		'Scripts' if os.name == 'nt' else 'bin')))
	active = os.environ.get('VIRTUAL_ENV')

	if sys.prefix == sys.base_prefix or (active and os.path.realpath(active)
			== os.path.realpath(sys.prefix)):
		return shutil.which(command)

	path = os.pathsep.join(entry for entry in os.environ.get('PATH',
		'').split(os.pathsep) if entry and os.path.normcase(os.path.realpath(entry)) != own)

	return shutil.which(command, path=path)


def runtime_python(minimum, portable):
	"""Return the first usable interpreter and its version, including the Windows launcher."""
	commands = [('python3',)]
	if portable:
		commands = [('python',), ('py', '-3'), ('python3',)] if os.name == 'nt' else [
			('python3',), ('python',)]
	detected = ([], ())
	for name, *options in commands:
		executable = skill_python3(name)
		if executable:
			argv = [executable, *options]
			code, out = run(argv + ['-c', 'import sys; print("%d.%d.%d" % sys.version_info[:3])'])
			if code == 0 and re.fullmatch(r'\d+\.\d+\.\d+', out):
				version = tuple(map(int, out.split('.')))
				if version >= minimum:
					return argv, version
				detected = argv, version
	return detected


def doctor(args):
	"""Check the prerequisites for the selected client's actual runner."""

	problems, lines = 0, []

	def report(ok, text, required=True):
		nonlocal problems
		problems += 0 if ok or not required else 1
		lines.append('{:<9}{}'.format('ok' if ok else 'MISSING' if required
			else 'optional', text))

	found = installations(client=args.client)
	name = choose([args.skill or installed_default(args.client, found)], bundled_skills())[0]
	classic = name == CLASSIC
	supported = sys.platform in ('linux', 'darwin', 'win32') if not classic else (
		default_skill(args.client) == CLASSIC)
	report(supported, '{} for {} on {}'.format(name, args.client, sys.platform))
	minimum = PYTHON_FLOOR
	python, version = runtime_python(minimum, not classic)
	report(version >= minimum, '{} {} or later on PATH: {}'.format(
		'python3' if classic else 'Python', '.'.join(map(str, minimum)),
		'{} at {}'.format('.'.join(map(str, version)), ' '.join(python)) if version else 'not found'))

	required = [] if name in ('bio-gates', 'model-optimize', 'pipeline-optimize') else [('git', 'every iteration is a git worktree')]
	if classic:
		required.append(('tar', "the checks export an iteration's tree"))
	for tool, why in required:
		where = shutil.which(tool)
		report(bool(where), '{} ({}): {}'.format(tool, why, where or
			'not found'))

	missing = []

	if version and name == 'pipeline-optimize':
		code, _ = run(python + ['-c', 'import pysam'])
		report(code == 0, 'pysam (indexed VCF projection and gather)', required=False)
		for tool in ('nextflow', 'snakemake', 'docker'):
			report(bool(shutil.which(tool)), tool, required=False)
	if version and name == 'model-optimize':
		for module, purpose in [('numpy', 'prediction comparisons'), ('torch', 'MLP training and inference')]:
			code, _ = run(python + ['-c', 'import ' + module])
			report(code == 0, '{} ({})'.format(module, purpose), required=False)
	if version and name == 'bio-gates':
		for module, purpose in [('anndata', 'AnnData comparisons'), ('pysam', 'VCF normalization when bcftools is absent'),
							('sklearn', 'stochastic partition comparisons'), ('scipy', 'embedding neighborhoods'),
							('zarr', 'SpatialData stores'), ('pyarrow', 'Parquet and Arrow payloads')]:
			code, _ = run(python + ['-c', 'import ' + module])
			report(code == 0, '{} ({})'.format(module, purpose), required=False)
		report(bool(shutil.which('bcftools')), 'bcftools (VCF normalization)', required=False)
	if version and name == PORTABLE:
		for module, purpose in [('psutil', 'process-tree memory measurements'), ('pynvml', 'per-process NVIDIA VRAM')]:
			code, _ = run(python + ['-c', 'import ' + module])
			report(code == 0, '{} ({})'.format(module, purpose), required=False)
	if version and classic:
		for module, package, why in OPTIONAL:
			code, _ = run(python + ['-c', 'import importlib.util, sys; '
				'sys.exit(importlib.util.find_spec({!r}) is None)'.format(
				module)])
			report(code == 0, '{} ({}){}'.format(module, why, '' if code == 0
				else ': not installed'), required=False)
			if code != 0:
				missing.append(package)

	client_cli = 'agy' if args.client == 'antigravity' else args.client
	client_path = shutil.which(client_cli)
	report(bool(client_path), '{} CLI: {}'.format(client_cli, client_path or 'not on PATH'), required=False)

	current = [item for item in found if not item.get('legacy')]
	report(any(item['name'] == name for item in current), 'installed skills: {}'.format(', '.join(
		'{} ({}, {})'.format(item['name'], item['scope'], item['mode'])
		for item in current) or 'none; `auto-optimize install --client {} {}`'.format(args.client, name)))

	print('\n'.join(lines))

	if missing:
		print('\nfor the dashboard: {} -m pip install {}'.format(' '.join(python),
			' '.join(missing)))

	for note in legacy_notes(found):
		print(note)

	for name in duplicates(current):
		print('\nnote: {} is installed more than once; `auto-optimize list` '
			'shows where'.format(name))

	return 1 if problems else 0


###
# The command line
###

def parser():
	top = argparse.ArgumentParser(prog='auto-optimize', description=__doc__,
		formatter_class=argparse.RawDescriptionHelpFormatter)
	top.add_argument('--version', action='version',
		version='auto-optimize ' + __version__)
	def client_option(sub):
		sub.add_argument('--client', choices=CLIENTS, default=argparse.SUPPRESS,
			help='client whose skills to manage (default: claude)')

	client_option(top)
	top.set_defaults(client='claude')
	commands = top.add_subparsers(dest='command', metavar='COMMAND')
	commands.required = True

	def where(sub, verb):
		group = sub.add_mutually_exclusive_group()
		group.add_argument('--project', nargs='?', const='.', metavar='DIR',
			help='{} the project skills folder (DIR defaults to the current directory)'.format(verb))
		group.add_argument('-d', '--directory', metavar='DIR',
			help='{} DIR/<skill>'.format(verb))
		sub.add_argument('-f', '--force', action='store_true',
			help='replace or remove a folder this installer did not create')

	one = commands.add_parser('install', help='copy the skills into a '
		'skills folder (the user folder by default)')
	one.add_argument('skills', nargs='*', metavar='SKILL')
	where(one, 'install into')
	one.add_argument('--symlink', action='store_true', help='link to this '
		'package\'s copy instead of copying it; edits there show up at once, '
		'and the link breaks if the package moves')
	one.set_defaults(func=install)

	two = commands.add_parser('uninstall', help='remove skills this '
		'installer put in a skills folder')
	two.add_argument('skills', nargs='*', metavar='SKILL')
	where(two, 'remove from')
	two.set_defaults(func=uninstall)

	three = commands.add_parser('list', help='show installed skills for the selected client')
	three.set_defaults(func=list_command)

	four = commands.add_parser('path', help='the folder of an installed '
		'skill, e.g. AO="$(auto-optimize path)/scripts"')
	four.add_argument('skill', nargs='?', metavar='SKILL')
	four.add_argument('--bundled', action='store_true', help='the copy '
		'inside this package instead')
	four.set_defaults(func=path_command)

	five = commands.add_parser('doctor', help="check the selected runner's requirements and installation")
	five.add_argument('skill', nargs='?', metavar='SKILL')
	five.set_defaults(func=doctor)

	for command in (one, two, three, four, five):
		client_option(command)
	return top


def main(argv=None):
	args = parser().parse_args(argv)

	try:
		return args.func(args)
	except (InstallError, OSError) as error:
		print('error: {}'.format(error), file=sys.stderr)
		return 1


if __name__ == '__main__':
	sys.exit(main())
