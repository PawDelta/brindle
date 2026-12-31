import json
import sys
from pathlib import Path

import pytest

from brindle import config, connections, quota, spawn, subscription_usage
from brindle.db import Agent, DB, Workspace


@pytest.mark.parametrize(("args", "payload", "unused"), [
    pytest.param(
        ['_hook', 'pre-tool', '--agent', 'worker'],
        {'tool_name': 'Read', 'tool_input': {'file_path': 'README.md'}}, ('brindle.service.dto',),
        id='pre-tool', marks=pytest.mark.variant('Fresh PreToolUse process skips service DTO imports'),
    ),
    pytest.param(
        ['_hook', 'tool-done', '--agent', 'worker'],
        {'tool_name': 'Read', 'tool_input': {'file_path': 'README.md'}}, ('brindle.cli',),
        id='tool-done', marks=pytest.mark.variant('Fresh PostToolUse process keeps the environment opt-out without CLI imports'),
    ),
    pytest.param(
        ['_hook', 'await-mail', '--agent', 'worker'], {}, ('brindle.cli', 'brindle.login_pause'),
        id='await-mail', marks=pytest.mark.variant('Fresh mail waiter keeps the environment opt-out without loading login'),
    ),
    pytest.param(
        ['_statusline'], {'model': {'display_name': 'Sonnet'}}, ('brindle.providers', 'brindle.autopilot'),
        id='statusline', marks=pytest.mark.variant('Fresh bound status line records usage without provider imports'),
    ),
])
def test_hook_start_cost(tmp_path, monkeypatch, brindle_home, args, payload, unused):
    # A real worker row exercises hook bookkeeping. A headless worker
    # has no waiter, so await-mail returns immediately.
    root = str(tmp_path)
    db = DB()
    db.add_workspace(Workspace('ws', root, 'ws', 'worktree', 'worker', 'main', root, None, 'session', 0))
    agent = Agent('worker', 'ws', 'developer', 'claude', None, 'assign', 'waiting', '%1', None, 0, headless=1)
    db.add_agent(agent)
    monkeypatch.delenv('BRINDLE_CLAUDE_USAGE_IDENTITY', raising=False)
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[1] / 'src'))
    payload = {'session_id': 'session', 'cwd': root, **payload}
    opt_out = args[1:2] in (['tool-done'], ['await-mail'])
    if opt_out:
        monkeypatch.setenv('DO_NOT_TRACK', '1')
    if args == ['_statusline']:
        claude_config = tmp_path / 'claude-config'
        claude_config.mkdir(exist_ok=True)
        (claude_config / '.brindle-signed-in').touch()
        (claude_config / '.brindle-mcp-copied').touch()
        (claude_config / '.claude.json').write_text(
            json.dumps({'oauthAccount': {'accountUuid': 'account', 'organizationUuid': 'org'}}), encoding='utf-8')
        config.set_user(connections.KEY, {'claude': {'method': 'sign_in'}})
        identity = json.dumps(['account', 'org'])
        monkeypatch.setenv(subscription_usage.STATUS_IDENTITY, identity)
        monkeypatch.setenv(subscription_usage.STATUS_AUTH, 'auto')
        monkeypatch.setenv('BRINDLE_CLAUDE_MANAGED_SETTINGS', '')
        monkeypatch.delenv('BRINDLE_NO_ACTIVE_PING', raising=False)
        payload['rate_limits'] = {'five_hour': {'used_percentage': 22}}
        project = tmp_path / '.claude'
        project.mkdir()
        (project / 'settings.json').write_text(
            json.dumps({'statusLine': {'type': 'command', 'command': 'echo Sonnet'}}), encoding='utf-8')
    fast = spawn.read([sys.executable, '-X', 'importtime', '-m', 'brindle', *args],
                      cwd=root, input=json.dumps(payload))
    if opt_out:
        state = json.loads((brindle_home / 'active-ping.json').read_text(encoding='utf-8'))
        assert state['environment_opt_out'] is True
    if args == ['_statusline']:
        key = subscription_usage.cache_key('claude', who=identity)
        assert quota.get('claude', identity_key=key).windows[0].used == 22
    fast_agent = db.get_agent(agent.id)
    db.update_agent(agent.id, status=agent.status, session_ref=agent.session_ref)
    full = spawn.read([sys.executable, '-c', 'from brindle.cli import app; app()', *args],
                      cwd=root, input=json.dumps(payload))
    assert fast.returncode == full.returncode == 0
    assert fast.stdout == full.stdout
    if args == ['_statusline']:
        assert fast.stdout.splitlines() == ['Sonnet']
    full_agent = db.get_agent(agent.id)
    assert (fast_agent.status, fast_agent.session_ref) == (full_agent.status, full_agent.session_ref)
    imported = {line.rsplit('|', 1)[-1].strip() for line in fast.stderr.splitlines()
                if line.startswith('import time:')}
    assert imported.isdisjoint(unused), imported.intersection(unused)
