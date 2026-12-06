"""THROWAWAY diagnostics for the Windows node hang (never merged)."""
import os
import subprocess
import threading
import time
import warnings

PRELUDE = """
const mark = (s) => process.stderr.write('MARK ' + s + ' node_ms=' + (performance.now()|0) + '\\n');
mark('start');
setTimeout(() => {
  mark('WATCHDOG resources=' + JSON.stringify(process.getActiveResourcesInfo()));
}, 8000).unref();
"""


def _instrument(program):
    head = "import { EventEmitter } from 'node:events';"
    assert head in program
    program = program.replace(head, head + PRELUDE, 1)
    program = program.replace("const {source, command, requested} = JSON.parse(input);",
                              "mark('stdin-eof len=' + input.length); const {source, command, requested} = JSON.parse(input);")
    program = program.replace("const {Brindle} = await import(", "mark('import'); const {Brindle} = await import(")
    program = program.replace("await before();\nawait asked({text:requested});",
                              "mark('hooks'); await before();\nawait asked({text:requested});")
    return program + "\nmark('end');\n"


def timed_node(node, program, payload):
    lines = []
    t0 = time.monotonic()
    stamp = lambda s: lines.append(f"{time.monotonic() - t0:7.2f}s {s}")  # noqa: E731
    p = subprocess.Popen([node, "--input-type=module", "-e", _instrument(program)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stamp(f"popen returned pid={p.pid}")
    out = []

    def read(stream, sink, tag):
        for line in stream:
            stamp(f"{tag} {line.rstrip()}")
            sink.append(line)
        stamp(f"{tag} EOF")

    readers = [threading.Thread(target=read, args=(p.stdout, out, "OUT"), daemon=True),
               threading.Thread(target=read, args=(p.stderr, [], "ERR"), daemon=True)]
    for r in readers:
        r.start()
    p.stdin.write(payload)
    p.stdin.close()
    stamp("stdin written+closed")
    try:
        p.wait(45)
        stamp(f"process exited rc={p.returncode}")
    except subprocess.TimeoutExpired:
        stamp("process STILL RUNNING at 45s; threads=" + ",".join(t.name for t in threading.enumerate()))
        p.kill()
        p.wait()
    for r in readers:
        r.join(15)
        if r.is_alive():
            stamp("reader still alive 15s after exit (pipe held by another process?)")
    total = time.monotonic() - t0
    report = f"DIAG node call total={total:.2f}s worker={os.environ.get('PYTEST_XDIST_WORKER')}\n" + "\n".join(lines)
    warnings.warn(report)
    assert total < 10, report
    return "".join(out)
