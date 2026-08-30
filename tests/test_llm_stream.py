"""LLM streaming plumbing: long drama-directing calls must survive relays that
kill silent connections (HTTP 408) and the client-side read timeout."""
import io
import json
import unittest
from unittest import mock

import prompt_enhancer as pe


def _lines(*events, done=True):
    out = []
    for event in events:
        out.append(b"data: " + json.dumps(event).encode() + b"\n\n")
    if done:
        out.append(b"data: [DONE]\n\n")
    return out


class SseTextTests(unittest.TestCase):
    def test_openai_chat_deltas_are_assembled(self):
        lines = _lines(
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"content": "{\"dire"}}]},
            {"choices": [{"delta": {"content": "cted\":"}}]},
            {"choices": [{"delta": {"content": "[]}"}}]},
        )
        self.assertEqual(pe._sse_text(lines, "openai"), '{"directed":[]}')

    def test_anthropic_block_deltas_and_comment_lines(self):
        lines = ([b": ping\n\n"] + _lines(
            {"type": "content_block_delta", "delta": {"type": "text", "text": "AB"}},
            {"type": "content_block_delta", "delta": {"type": "thinking", "text": "zzz"}},
            {"type": "content_block_delta", "delta": {"type": "text", "text": "CD"}},
            {"type": "message_stop"},
        ))
        self.assertEqual(pe._sse_text(lines, "anthropic"), "ABCD")

    def test_responses_api_text_deltas(self):
        lines = _lines(
            {"type": "response.created"},
            {"type": "response.output_text.delta", "delta": "{\"ok\":"},
            {"type": "response.output_text.delta", "delta": "true}"},
        )
        self.assertEqual(pe._sse_text(lines, "responses"), '{"ok":true}')

    def test_stream_error_event_raises(self):
        lines = _lines({"error": {"message": "upstream overloaded"}}, done=False)
        with self.assertRaises(RuntimeError) as ctx:
            pe._sse_text(lines, "openai")
        self.assertIn("upstream overloaded", str(ctx.exception))

    def test_malformed_or_partial_lines_are_survivable(self):
        lines = [b"data: {not json\n\n", b"data: 42\n\n"] + _lines(
            {"choices": [{"delta": {"content": "tail"}}]})
        self.assertEqual(pe._sse_text(lines, "openai"), "tail")


class ReadResponseTests(unittest.TestCase):
    def _resp(self, ctype, body: bytes):
        resp = io.BytesIO(body)
        resp.headers = {"Content-Type": ctype}  # type: ignore[attr-defined]
        return resp

    def test_event_stream_content_type_uses_sse(self):
        body = b"".join(_lines({"choices": [{"delta": {"content": "hi"}}]}))
        self.assertEqual(pe._read_llm_response(self._resp("text/event-stream", body),
                                               "openai"), "hi")

    def test_json_fallback_when_provider_ignores_stream(self):
        body = json.dumps({"choices": [{"message": {"content": " plain "}}]}).encode()
        self.assertEqual(pe._read_llm_response(self._resp("application/json", body),
                                               "openai"), "plain")


class CallLlmStreamTests(unittest.TestCase):
    def test_openai_protocol_requests_streaming_and_assembles_answer(self):
        captured = {}

        class FakeResp(io.BytesIO):
            headers = {"Content-Type": "text/event-stream"}

        def fake_urlopen(req, timeout=None):
            captured["payload"] = json.loads(req.data)
            captured["accept"] = req.get_header("Accept")
            events = _lines(*[{"choices": [{"delta": {"content": p}}]}
                              for p in ("{\"a\"", ": 1", "}")])
            return FakeResp(b"".join(events))

        cfg = {"base_url": "http://relay:8317/v1", "api_key": "k", "model": "m",
               "extra": {"protocol": "openai"}}
        with mock.patch.object(pe, "llm_config", return_value=cfg), \
                mock.patch.object(pe.ai_config, "llm_call_options", return_value={}), \
                mock.patch.object(pe.urllib.request, "urlopen", side_effect=fake_urlopen):
            out = pe._call_llm("sys", "user", "drama_shots")

        self.assertEqual(out, '{"a": 1}')
        self.assertIs(captured["payload"]["stream"], True)
        self.assertEqual(captured["accept"], "text/event-stream")

    def test_provider_request_body_can_still_disable_stream(self):
        captured = {}

        class FakeResp(io.BytesIO):
            headers = {"Content-Type": "application/json"}

        def fake_urlopen(req, timeout=None):
            captured["payload"] = json.loads(req.data)
            return FakeResp(json.dumps(
                {"choices": [{"message": {"content": "{}"}}]}).encode())

        cfg = {"base_url": "http://relay:8317/v1", "api_key": "k", "model": "m",
               "extra": {"protocol": "openai",
                         "request_body": {"stream": False}}}
        with mock.patch.object(pe, "llm_config", return_value=cfg), \
                mock.patch.object(pe.ai_config, "llm_call_options", return_value={}), \
                mock.patch.object(pe.urllib.request, "urlopen", side_effect=fake_urlopen):
            out = pe._call_llm("sys", "user")

        self.assertEqual(out, "{}")
        self.assertIs(captured["payload"]["stream"], False)


if __name__ == "__main__":
    unittest.main()
