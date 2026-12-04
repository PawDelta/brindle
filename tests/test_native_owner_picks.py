import json

import pytest

from brindle.native import events
from brindle.native.client import Reply
from brindle.native.events import read
from brindle.native.loop import NativeAgent
from brindle.native.permissions import Permissions
from brindle.native.runner import Stop
from brindle.native.tools import Toolbox


@pytest.mark.parametrize("secret_case", [
    "split-token",
    "multiline-prefix",
    pytest.param("overlapping-values", marks=pytest.mark.variant("An incomplete value overlaps a complete secret")),
])
def test_stop_keeps_partial_reply_in_transcript_and_next_request(tmp_path, monkeypatch, secret_case):
    transcript = tmp_path / "native.jsonl"
    secret = "sk-ant-api03-" + "Ab1Cd2Ef3Gh4" * 3
    partial = f"I found {secret} in the config"
    masked = "I found [redacted] in the config"
    history = partial
    if secret_case == "multiline-prefix":
        secret = "sample-credential-first-line"
        monkeypatch.setenv("TEST_SERVICE_SECRET", secret + "\nsample-credential-second-line")
        partial = f"I found {secret}\nsample-credential-sec"
        masked = history = "I found [redacted]"
    elif secret_case == "overlapping-values":
        secret = "alpha-fragment"
        complete = f"{secret} beta-fragment"
        monkeypatch.setenv("TEST_FIRST_SECRET", complete)
        monkeypatch.setenv("TEST_SECOND_SECRET", "beta-fragment gamma-fragment")
        partial = f"I found {complete}"
        masked = history = "I found [redacted]"
    stop = Stop()
    requests = []

    class Client:
        def complete(self, system, messages, tools, on_text, **kwargs):
            requests.append(list(messages))
            if len(requests) == 1:
                on_text(partial[:20])
                on_text(partial[20:])
                stop.handle(2, None)
            return Reply("Continuing.", [], "stop")

    agent = NativeAgent(Client(), Toolbox(), Permissions("acceptEdits", []), "sys",
                        transcript=transcript, on_text=lambda text: None)
    with pytest.raises(KeyboardInterrupt), stop.turn():
        agent.run("Find the configured value.")

    page = read(transcript)
    replies = [event for event in page["events"] if event["type"] == "assistant"]
    assert [(event["content"], event["stop_reason"]) for event in replies] == [
        (masked, "stopped"),
    ]
    end = page["events"][-1]
    assert end["type"] == "turn_end" and end["reason"] == "stopped"
    assert replies[0]["seq"] < end["seq"]
    assert not page["deltas"]
    assert secret not in transcript.read_text()

    saved = tmp_path / "history.json"
    agent.save(saved)
    assert json.loads(saved.read_text())["messages"][-1]["content"] == masked
    assert agent.run("What did you find?") == "Continuing."
    assert requests[1][-2] == {"role": "assistant", "content": history, "tool_calls": []}


@pytest.mark.parametrize("committed", [False, True], ids=["torn-record", "committed-record"])
def test_stop_during_assistant_commit_reconciles_transcript_and_history(tmp_path, monkeypatch, committed):
    transcript = tmp_path / "native.jsonl"
    text = "Here is what I found."
    stop = Stop()
    requests = []

    class Client:
        def complete(self, system, messages, tools, on_text, **kwargs):
            requests.append(list(messages))
            on_text(text)
            return Reply(text, [], "stop")

    agent = NativeAgent(Client(), Toolbox(), Permissions("acceptEdits", []), "sys",
                        transcript=transcript, on_text=lambda text: None)
    drop_tail = events._drop_cut_off_tail
    clear = agent.events.deltas.clear

    def interrupt_write(file):
        drop_tail(file)
        if agent.events.seq == 2 and not stop.taken:
            file.write(b'{"type":"assistant"')
            stop.handle(2, None)

    def interrupt_after_write():
        if agent.events.seq == 2:
            stop.handle(2, None)
        clear()

    with monkeypatch.context() as patch:
        if committed:
            patch.setattr(agent.events.deltas, "clear", interrupt_after_write)
        else:
            patch.setattr(events, "_drop_cut_off_tail", interrupt_write)
        with pytest.raises(KeyboardInterrupt), stop.turn():
            agent.run("Investigate.")

    records = [json.loads(line) for line in transcript.read_text().splitlines()]
    replies = [(event["content"], event["stop_reason"]) for event in records if event["type"] == "assistant"]
    assert replies == [(text, "stop" if committed else "stopped")]
    assert [event["seq"] for event in records] == list(range(1, len(records) + 1))
    assert records[-1]["type"] == "turn_end" and records[-1]["reason"] == "stopped"
    agent.run("Continue.")
    assert [m["content"] for m in requests[1] if m["role"] == "assistant"] == [text]
