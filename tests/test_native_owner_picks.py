import pytest

from brindle.native.client import Reply
from brindle.native.events import read
from brindle.native.loop import NativeAgent
from brindle.native.permissions import Permissions
from brindle.native.runner import Stop
from brindle.native.tools import Toolbox


def test_stop_keeps_partial_reply_in_transcript_and_next_request(tmp_path):
    transcript = tmp_path / "native.jsonl"
    secret = "sk-ant-api03-" + "Ab1Cd2Ef3Gh4" * 3
    partial = f"I found {secret} in the config"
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
        ("I found [redacted] in the config", "stopped"),
    ]
    end = page["events"][-1]
    assert end["type"] == "turn_end" and end["reason"] == "stopped"
    assert replies[0]["seq"] < end["seq"]
    assert not page["deltas"]
    assert secret not in transcript.read_text()

    assert agent.run("What did you find?") == "Continuing."
    assert requests[1][-2] == {"role": "assistant", "content": partial, "tool_calls": []}
