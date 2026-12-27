"""Offline parser tests against golden captures and synthetic frames."""
import json
from pathlib import Path

import pytest

from gemini_web2api import wire
from gemini_web2api.wire import (
    FINAL_STATE,
    STREAMING_STATE,
    ThrottledError,
    UpstreamError,
    clean_text,
    completion_from_parsed,
    error_from_body,
    frame_prefix_for,
    parse_body,
    parse_stream_line,
)

FIXTURES = Path(__file__).parent / "fixtures"


def make_inner(text, state=FINAL_STATE, model="3.5 Flash-Lite"):
    candidate = [
        "rc_test", [text], None, None, None, None, None, None,
        [state] if state is not None else None, "en",
    ]
    inner = [None, ["c_test", "r_test"], None, None, [candidate]]
    while len(inner) < 43:
        inner.append(None)
    inner[42] = model
    return inner


def envelope(inner):
    return json.dumps([["wrb.fr", None, json.dumps(inner, ensure_ascii=False)]], ensure_ascii=False)


def framed(*json_lines):
    body = ")]}'\n\n"
    for line in json_lines:
        body += f"{frame_prefix_for(line)}\n{line}\n"
    return body


@pytest.mark.parametrize(
    "fixture,expected_text,expected_state",
    [
        ("resp1.txt", "PONG", FINAL_STATE),
        ("nort.txt", "PONG", FINAL_STATE),
        ("blocked.txt", "Your request may go against my [guidelines]", FINAL_STATE),
        ("fast_count.bin", "1\n2\n3", FINAL_STATE),
        ("fast_long.bin", "The history of tea begins in ancient southwest China", FINAL_STATE),
    ],
)
def test_golden_captures_parse(fixture, expected_text, expected_state):
    raw = (FIXTURES / fixture).read_text(errors="replace")
    parsed = parse_body(raw)
    assert parsed.has_candidate is True
    assert parsed.text.startswith(expected_text)
    assert parsed.state == expected_state
    assert parsed.finish_reason == "stop"
    assert parsed.served_model == "3.5 Flash-Lite"


def test_golden_fast_count_is_complete():
    raw = (FIXTURES / "fast_count.bin").read_text(errors="replace")
    parsed = parse_body(raw)
    assert parsed.text.splitlines()[-1] == "30"
    assert len(parsed.text.splitlines()) == 30


def test_golden_fast_long_reaches_final_sentence():
    raw = (FIXTURES / "fast_long.bin").read_text(errors="replace")
    parsed = parse_body(raw)
    assert parsed.text.endswith("plantations grow in India and Sri Lanka.")


def test_thinking_capture_parses_without_crashing():
    raw = (FIXTURES / "think.bin").read_text(errors="replace")
    parsed = parse_body(raw)
    assert parsed.has_candidate is True
    assert parsed.state == FINAL_STATE


def test_utf16_frame_prefix_matches_golden_headers():
    lines = (FIXTURES / "resp1.txt").read_text().split("\n")
    checked = 0
    for index in range(len(lines) - 1):
        stripped = lines[index].strip()
        if stripped.isdigit() and lines[index + 1].startswith("["):
            assert int(stripped) == frame_prefix_for(lines[index + 1])
            checked += 1
    assert checked > 3


def test_parser_handles_utf16_framing_with_non_ascii_quote():
    text = "It\u2019s fine"
    line = envelope(make_inner(text))
    body = framed(line)
    prefix = int(body.split("\n")[2])
    assert prefix != len(line.encode("utf-8")) + 2
    parsed = parse_body(body)
    assert parsed.text == text
    assert parsed.finish_reason == "stop"


def test_unframed_batched_body_is_not_truncated_to_arr0():
    metadata = json.dumps([["wrb.fr", None, json.dumps(make_inner("", state=None))]])
    candidate = envelope(make_inner("batched answer"))
    body = ")]}'\n\n" + json.dumps([json.loads(metadata)[0], json.loads(candidate)[0]])
    parsed = parse_body(body)
    assert parsed.text == "batched answer"


def test_first_envelope_metadata_only_then_candidate_envelope():
    metadata = envelope(make_inner("", state=None))
    candidate = envelope(make_inner("second envelope"))
    parsed = parse_body(framed(metadata, candidate))
    assert parsed.text == "second envelope"


def test_candidate_discovered_by_dfs_when_index_drifts():
    inner = [None, ["c", "r"], None, None, None, [[make_inner("drifted")[4][0]]]]
    parsed = parse_body(framed(envelope(inner)))
    assert parsed.text == "drifted"
    assert parsed.state == FINAL_STATE


def test_partial_state_is_reported_as_length_not_stop():
    parsed = parse_body(framed(envelope(make_inner("cut off", state=STREAMING_STATE))))
    assert parsed.state == STREAMING_STATE
    assert parsed.finish_reason == "length"
    completion = completion_from_parsed(parsed)
    assert completion.finish_reason == "length"


def test_stream_line_ignores_frame_prefix_and_guard():
    prefix_line = parse_stream_line("177")
    guard_line = parse_stream_line(")]}'")
    assert prefix_line.has_candidate is False
    assert guard_line.has_candidate is False


def test_empty_body_raises_instead_of_empty_completion():
    parsed = parse_body(")]}'\n\n")
    assert parsed.has_candidate is False
    with pytest.raises(UpstreamError) as exc:
        completion_from_parsed(parsed)
    assert exc.value.code == "empty_response"


def test_candidate_that_cleans_to_nothing_is_an_empty_response():
    parsed = parse_body(envelope(make_inner('<FollowUp label="more" query="q"/>')))
    assert parsed.has_candidate is True
    with pytest.raises(UpstreamError) as exc:
        completion_from_parsed(parsed)
    assert exc.value.code == "empty_response"


def test_stream_consumption_rejects_non_prefix_rewrite():
    from gemini_web2api.gemini import _consume_stream_line

    raw = (FIXTURES / "blocked.txt").read_text(errors="replace")
    emitted, holder, deltas = "", {}, []
    raised = None
    for line in raw.split("\n"):
        try:
            emitted, delta = _consume_stream_line(line, emitted, holder)
        except UpstreamError as exc:
            raised = exc
            break
        if delta:
            deltas.append(delta)
    assert raised is not None
    assert raised.code == "upstream_rewrite"
    assert "".join(deltas).startswith("I cannot provide instructions")
    assert "guidelines" not in "".join(deltas)


def test_stream_consumption_emits_prefix_extensions_only():
    from gemini_web2api.gemini import _consume_stream_line

    holder = {}
    emitted, d1 = _consume_stream_line(envelope(make_inner("Hel", state=STREAMING_STATE)), "", holder)
    emitted, d2 = _consume_stream_line(envelope(make_inner("Hello", state=FINAL_STATE)), emitted, holder)
    emitted, d3 = _consume_stream_line(envelope(make_inner("Hell", state=FINAL_STATE)), emitted, holder)
    assert (d1, d2, d3) == ("Hel", "lo", None)
    assert emitted == "Hello"
    assert holder["state"] == FINAL_STATE


def test_throttle_error_envelope_maps_to_429():
    err_line = json.dumps([["er", None, None, None, None, 405, None, None, None, 9]])
    body = framed(err_line, json.dumps([["e", 4, None, None, 140]]))
    with pytest.raises(ThrottledError) as exc:
        parse_body(body)
    assert exc.value.status == 429
    assert exc.value.retry_after
    assert isinstance(exc.value, UpstreamError)


def test_bad_request_error_envelope_is_not_throttle():
    err_line = json.dumps([["er", None, None, None, None, 400, None, None, None, 3]])
    body = framed(err_line, json.dumps([["e", 4, None, None, 137]]))
    with pytest.raises(UpstreamError) as exc:
        parse_body(body)
    assert not isinstance(exc.value, ThrottledError)
    assert exc.value.code == "upstream_rejected"


def test_normal_trailing_e_envelope_is_not_an_error():
    raw = (FIXTURES / "resp1.txt").read_text(errors="replace")
    assert '"e",10' in raw
    assert error_from_body(raw) is None


def test_bard_error_info_is_mapped():
    raw = envelope(make_inner("x")).replace("x", "") + '{"x":"BardErrorInfo",[1003,null,"no"]}'
    err = error_from_body(raw)
    assert err is not None
    assert err.code == "bard_error_info"


def test_clean_text_strips_ui_markup_and_code_refs():
    raw = (
        "Answer<FollowUp label=\"Want more?\" query=\"more\"/>"
        "<ElicitationsGroup><Elicitation label=\"a\" query=\"b\"/></ElicitationsGroup>"
    )
    assert clean_text(raw) == "Answer"
    code = '```python?code_reference&code_event_index=1\nprint("hi")\n```\nAfter'
    assert clean_text(code) == "After"
