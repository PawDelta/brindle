"""THROWAWAY diagnostics for the Windows node hang (never merged)."""
import json
import shutil
import subprocess
import time

import pytest

from brindle import opencode

WATCH = """
setTimeout(() => {
  process.stderr.write('WATCHDOG resources=' + JSON.stringify(process.getActiveResourcesInfo()) + '\\n');
  process.exit(3);
}, 6000).unref();
const mark = (s) => process.stderr.write('MARK ' + s + ' hr=' + (performance.now()|0) + '\\n');
mark('start');
"""

BODY = """
import { EventEmitter } from 'node:events';
__WATCH__
let input = ''; for await (const chunk of process.stdin) input += chunk;
mark('stdin-eof len=' + input.length);
const {source, command, requested} = JSON.parse(input);
globalThis.fakeSpawn = (cmd, args) => {
  const p = new EventEmitter(); p.stdout = new EventEmitter();
  p.stdin = {end() {queueMicrotask(() => {
    if (args.includes('opencode-pre-tool')) p.stdout.emit('data', JSON.stringify({decision: 'allow'}));
    p.emit('close', 0);
  })}}; return p;
};
process.env.BRINDLE_AGENT_ID = 'test'; process.env.BRINDLE_OPENCODE_POLICY = '';
process.env.OPENCODE_CONFIG_CONTENT = '{}';
__CLOCK__
mark('before-import');
const {Brindle} = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
mark('after-import');
const replies = [], counts = [];
const hooks = await Brindle({client: {postSessionIdPermissionsPermissionId: async r => {replies.push(r); return {}}}});
mark('after-Brindle');
const before = () => hooks['tool.execute.before']({sessionID:'s', callID:'c', tool:'bash'}, {args:{command}});
const asked = async (changes = {}) => {
  const {sessionID = 's', callID = 'c', permission = 'bash', text = command} = changes;
  await hooks.event({event:{type:'permission.asked', properties:{id:'p', sessionID,
    permission, tool:{callID}, metadata:{command:text}}}}); counts.push(replies.length);
};
await before(); mark('before1');
await asked({text:requested}); mark('asked1'); await asked({sessionID:'other'}); mark('asked2');
await asked({callID:'other'}); mark('asked3'); await asked({permission:'edit'}); mark('asked4');
await asked(); mark('asked5'); await asked(); mark('asked6');
await before(); clock += 60000; await asked(); mark('asked7');
console.log(JSON.stringify([counts, replies.map(r => r.body.response)]));
mark('end');
"""


@pytest.mark.parametrize("variant", ["frozen-clock", "real-clock"])
def test_diag(tmp_path, variant):
    node = shutil.which("node")
    print("NODE", node, subprocess.run([node, "--version"], capture_output=True, text=True).stdout)
    clock = "let clock = 1000; Date.now = () => clock;" if variant == "frozen-clock" else "let clock = 0;"
    program = BODY.replace("__WATCH__", WATCH).replace("__CLOCK__", clock)
    source = opencode.PLUGIN.replace('import { spawn } from "node:child_process"',
                                    'const spawn = globalThis.fakeSpawn').replace("__BRINDLE__", '["fake"]')
    target = (tmp_path / "x").as_posix()
    payload = json.dumps({"source": source, "command": f"git -C {target} status",
                          "requested": f"git -C {target} checkout status file"})
    for label, extra in (("stdin-arg", {}), ):
        start = time.monotonic()
        p = subprocess.Popen([node, "--input-type=module", "-e", program], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            out, err = p.communicate(payload, timeout=20)
        except subprocess.TimeoutExpired:
            p.kill()
            out, err = p.communicate()
            print("PYTHON-TIMEOUT")
        print(f"VARIANT {variant} {label} rc={p.returncode} secs={time.monotonic() - start:.2f}")
        print("STDOUT", out)
        print("STDERR", err)
