"""Runs the real deploy/update.sh against a throwaway repository.

sudo, systemctl, chown, sleep, pip and python are stand-ins; git is real. The
environment variable FAIL names the one step that breaks.
"""
import getpass
import os
import subprocess
from pathlib import Path

import pytest

UPDATE_SH = Path(__file__).resolve().parent.parent / 'deploy' / 'update.sh'

STUBS = {
    'sudo': 'shift 2; exec "$@"',
    'chown': 'exit 0',
    'sleep': 'exit 0',
    'systemctl': '''echo "systemctl $*" >> "$CALLS"
case "$1" in
    list-units) echo lernmanager.service ;;
    daemon-reload) [ "$FAIL" = daemon-reload ] && [ ! -e "$CALLS.once" ] && { touch "$CALLS.once"; exit 1; } ;;
    restart) [ "$FAIL" = restart ] && [ ! -e "$CALLS.once" ] && { touch "$CALLS.once"; exit 1; } ;;
esac
exit 0''',
    'pip': '''echo "pip $(cat "${!#}")" >> "$CALLS"
{ [ "$FAIL" = pip ] && grep -q new "${!#}"; } && exit 1
[ "$FAIL" = pip-always ] && exit 1
exit 0''',
    'python': '''echo "python ${1##*/}" >> "$CALLS"
[ "$FAIL" = "${1##*/}" ] && exit 1
exit 0''',
    'git': '''[ "$FAIL" = "git-$1" ] && exit 1
exec "$REAL_GIT" "$@"''',
}


class Server:
    def __init__(self, root, script_text):
        self.app = root / 'app'
        self.calls = root / 'calls'
        self.service = root / 'lernmanager.service'
        bin_dir = root / 'bin'
        bin_dir.mkdir()
        real_git = subprocess.check_output(['which', 'git'], text=True).strip()
        self.env = dict(os.environ, HOME=str(root), CALLS=str(self.calls),
                        REAL_GIT=real_git, PATH=f"{bin_dir}:{os.environ['PATH']}",
                        GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.invalid',
                        GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid',
                        SELF_UPDATED='1', FAIL='')

        script = script_text.replace('/tmp/', f'{root}/')  # first: root is under a tmp dir
        for old, new in (('APP_DIR="/opt/lernmanager"', f'APP_DIR="{self.app}"'),
                         ('APP_USER="lernmanager"', f'APP_USER="{getpass.getuser()}"'),
                         ('"/etc/systemd/system/lernmanager.service"', f'"{self.service}"'),
                         ('[ "$EUID" -ne 0 ]', 'false')):
            assert old in script, old
            script = script.replace(old, new)
        self.script = root / 'update.sh'
        self.script.write_text(script)

        origin = root / 'origin'
        self._git(root, 'init', '-q', '-b', 'main', str(origin))
        self.old = self._commit(origin, 'old')
        self._git(root, 'clone', '-q', str(origin), str(self.app))
        self.new = self._commit(origin, 'new')
        self.service.write_text('old')

        venv = self.app / 'venv' / 'bin'
        venv.mkdir(parents=True)
        (self.app / 'data').mkdir()
        for name, body in STUBS.items():
            target = (venv if name in ('pip', 'python') else bin_dir) / name
            target.write_text(f'#!/bin/bash\n{body}\n')
            target.chmod(0o755)

    def _git(self, cwd, *args):
        return subprocess.check_output(['git', *args], cwd=cwd, env=self.env, text=True).strip()

    def _commit(self, repo, version):
        files = {'requirements.txt': version, 'deploy/lernmanager.service': version,
                 'deploy/backup_db.py': version}
        if version == 'new':
            files['migrate/migrate_001_x.py'] = version
        for name, text in files.items():
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text(text)
        self._git(repo, 'add', '-A')
        self._git(repo, 'commit', '-q', '-m', version)
        return self._git(repo, 'rev-parse', 'HEAD')

    def deploy(self, fail=''):
        result = subprocess.run(['bash', str(self.script)], env=dict(self.env, FAIL=fail),
                                capture_output=True, text=True, timeout=60)
        self.code = result.returncode
        self.output = result.stdout + result.stderr
        self.log = self.calls.read_text().splitlines() if self.calls.exists() else []
        self.head = self._git(self.app, 'rev-parse', 'HEAD')
        return self


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path, UPDATE_SH.read_text())


def test_successful_deploy(server):
    server.deploy()
    assert (server.code, server.head, server.service.read_text()) == (0, server.new, 'new')


@pytest.mark.parametrize('fail', ['pip', 'daemon-reload', 'backup_db.py', 'migrate_001_x.py', 'restart'])
def test_failure_after_the_pull_restores_everything(server, fail):
    server.deploy(fail)
    assert (server.code, server.head, server.service.read_text()) == (1, server.old, 'old'), server.output
    assert [line for line in server.log if line.startswith('pip')][-1] == 'pip old'
    assert server.output.count('Initiating rollback') == 1
    assert 'Rollback successful' in server.output


def test_failed_reset_rolls_back(server):
    server.deploy('git-reset')
    # the rollback's own reset fails too: that must be said, and the service restarted
    assert server.code == 2, server.output
    assert 'Rollback incomplete, failed: code' in server.output
    assert 'systemctl restart lernmanager' in server.log


def test_rollback_goes_on_when_restoring_dependencies_fails(server):
    server.deploy('pip-always')
    assert (server.code, server.head) == (2, server.old), server.output
    assert 'failed: dependencies' in server.output
    assert 'systemctl restart lernmanager' in server.log


@pytest.mark.parametrize('fail', ['git-fetch', 'git-rev-parse'])
def test_failure_before_the_pull_changes_nothing(server, fail):
    server.deploy(fail)
    assert (server.code, server.head, server.service.read_text()) == (1, server.old, 'old'), server.output
    assert server.output.count('Nothing was changed yet') == 1
    assert 'systemctl restart lernmanager' not in server.log
