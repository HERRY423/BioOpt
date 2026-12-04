"""Exercise client discovery and the installed portable runner on the host OS."""

import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from auto_optimize import __version__, cli
from conftest import ROOT


@pytest.fixture
def project(tmp_path, monkeypatch):
    profile = tmp_path / 'user profile'
    # expanduser uses USERPROFILE on Windows and HOME on Unix.
    monkeypatch.setenv('USERPROFILE', str(profile))
    monkeypatch.setenv('HOME', str(profile))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(profile / '.claude'))
    monkeypatch.setenv('CLAUDE_CODE_PLUGIN_CACHE_DIR', str(profile / 'plugins'))
    root = tmp_path / 'project with spaces'
    root.mkdir()
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize('platform', ['linux', 'win32', 'darwin'])
@pytest.mark.parametrize('client', cli.CLIENTS)
def test_default_runner(platform, client, monkeypatch):
    monkeypatch.setattr(sys, 'platform', platform)
    expected = 'auto-optimize-code' if (client, platform) == ('claude', 'linux') else 'auto-optimize'
    assert cli.default_skill(client) == expected


def test_windows_python_launcher_fallback(monkeypatch):
    monkeypatch.setattr(cli, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(cli, 'skill_python3', {'python': 'python.exe', 'py': 'py.exe'}.get)
    versions = {('python.exe',): '3.9.13', ('py.exe', '-3'): '3.12.0'}
    monkeypatch.setattr(cli, 'run', lambda argv: (0, versions[tuple(argv[:-2])]))
    assert cli.runtime_python((3, 11), portable=True) == (['py.exe', '-3'], (3, 12, 0))


@pytest.mark.parametrize(('client', 'user_path', 'project_path'), [
    ('codex', '.agents/skills', '.agents/skills'),
    ('antigravity', '.gemini/config/skills', '.agents/skills'),
    ('claude', '.claude/skills', '.claude/skills'),
])
def test_discovery_and_removal(project, client, user_path, project_path, monkeypatch, capsys):
    name = 'auto-optimize'
    assert cli.main(['--client', client, 'install', name]) == 0
    capsys.readouterr()
    assert cli.main(['path', '--client', client, name]) == 0
    assert Path(capsys.readouterr().out.strip()) == Path.home() / user_path / name
    assert cli.main(['install', '--client', client, name, '--project']) == 0
    local = project / project_path / name
    assert (local / 'VERSION').read_text().strip() == __version__
    subdir = project / 'nested'
    subdir.mkdir()
    monkeypatch.chdir(subdir)
    assert cli.main(['list', '--client', client]) == 0
    assert str(local) in capsys.readouterr().out
    assert cli.main(['uninstall', '--client', client, name, '--project', str(project)]) == 0
    assert not local.exists()
    assert (Path.home() / user_path / name / 'SKILL.md').is_file()
    assert cli.main(['uninstall', '--client', client, name]) == 0
    assert cli.main(['path', '--client', client, name]) == 1


def test_shared_workspace_and_older_portable_copy(project):
    assert cli.main(['install', '--client', 'codex', '--project']) == 0
    skill = project / '.agents/skills/auto-optimize'
    # The first Windows port shipped without VERSION and was also installed by hand.
    (skill / cli.MARKER).unlink()
    (skill / 'VERSION').unlink()
    for client in ('codex', 'antigravity'):
        found, = cli.installations(client=client)
        assert found['name'] == 'auto-optimize' and not found.get('legacy')
        assert os.path.samefile(found['path'], skill)
    assert cli.main(['install', '--client', 'antigravity', '--project']) == 1
    assert (skill / 'SKILL.md').is_file()
    assert not cli.installations(client='claude')


def test_native_plugin_entries():
    root = Path(ROOT)
    market = json.loads((root / '.agents/plugins/marketplace.json').read_text())
    plugin, = market['plugins']
    source = root / plugin['source']['path']
    codex = json.loads((source / '.codex-plugin/plugin.json').read_text())
    agy = json.loads((root / '.antigravity-plugin/plugin.json').read_text())
    assert codex['name'] == plugin['name'] == agy['name'] == 'bioopt'
    assert codex['version'] == agy['version'] == __version__
    assert {Path(path).name for path in codex['skills']} == {'auto-optimize', 'bio-gates', 'model-optimize'}
    assert all((source / path / 'SKILL.md').is_file() for path in codex['skills'])
    assert (root / 'skills/auto-optimize/scripts/autoopt.py').is_file()


@pytest.mark.skipif(sys.version_info < (3, 11), reason='portable runner requires Python 3.11+')
@pytest.mark.parametrize('client', cli.CLIENTS)
def test_installed_portable_search(project, client, capsys, monkeypatch):
    # Exercise Claude's portable skill explicitly on Linux. Native defaults for all
    # three hosts are covered separately. Antigravity exercises repository input.
    assert cli.main(['install', '--client', client, 'auto-optimize', '--project']) == 0
    capsys.readouterr()
    assert cli.main(['path', '--client', client, 'auto-optimize']) == 0
    runner = Path(capsys.readouterr().out.strip()) / 'scripts' / 'autoopt.py'

    def invoke(*args):
        completed = subprocess.run([sys.executable, '-B', str(runner), *map(str, args)],
                                   capture_output=True, encoding='utf-8')
        assert completed.returncode == 0, completed.stderr
        return json.loads(completed.stdout)

    def git(tree, *args):
        subprocess.run(['git', '-C', str(tree), '-c', 'user.name=Test', '-c',
                        'user.email=test@example.invalid', '-c', 'commit.gpgSign=false', *args],
                       check=True, capture_output=True)

    assert invoke('doctor')['ready']
    spec = project.parent / 'spéc with spaces'
    spec.mkdir()
    user_git_config = spec / 'user.gitconfig'
    user_git_config.write_text('[core]\n\tautocrlf = true\n', encoding='utf-8')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(user_git_config))
    filename = 'answer.txt'
    source = project / filename
    source.write_bytes(b'42        \n')
    if os.name != 'nt':
        source.chmod(0o755)
    if client == 'antigravity':
        git(project, 'config', 'core.autocrlf', 'false')
        git(project, 'add', filename)
        git(project, 'commit', '-qm', 'Baseline')
        source_args = ['--source', project]
    else:
        source_args = ['--file', source]
    driver = spec / 'measure.py'
    driver.write_text(
        'import json, sys\nfrom pathlib import Path\n'
        'data = Path("answer.txt").read_bytes()\n'
        'if sys.argv[1] == "gate":\n    sys.exit(0 if data.strip() == b"42" else 1)\n'
        'print(json.dumps({"bytes": len(data)}))\n', encoding='utf-8')
    bench = ['{python}', '{spec}/measure.py', 'measure']
    config = spec / 'config.json'
    config.write_text(json.dumps({'files': [driver.name], 'metric': 'bytes', 'seeds': [1, 2, 3],
                                 'benchmark': bench, 'heldout': bench,
                                 'gate': ['{python}', '{spec}/measure.py', 'gate']}), encoding='utf-8')
    search = project.parent / 'run with spaces'

    def action(*args):
        return invoke('--run', search, *args)

    action('init', *source_args, '--config', config)
    starting_file = search / 'A0' / filename
    assert starting_file.read_bytes() == source.read_bytes()
    if os.name != 'nt':
        assert os.access(starting_file, os.X_OK)
    action('baseline')
    for value in (b'0\n', b'42\n'):
        trial = action('start', '--idea', 'Reduce output size')['active']['id']
        tree = search / trial
        (tree / filename).write_bytes(value)
        git(tree, 'add', filename)
        git(tree, 'commit', '-qm', 'Change output')
        result = action('score')['trials'][-1]
        assert result['kept'] == (value == b'42\n')
    final = action('finish')
    assert final['winner'] == 'A2'
    assert final['paired']['confirmed'] and final['heldout']['confirmed']
    assert (search / 'winner.patch').is_file()
    assert (search / 'final/dashboard.html').is_file()
    assert (search / 'final/final-report.md').is_file()
    assert source.read_bytes() == b'42        \n'
