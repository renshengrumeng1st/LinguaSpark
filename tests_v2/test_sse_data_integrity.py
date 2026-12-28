"""Regression cases for non-empty Chat Completions SSE data records."""
import json
import unittest

from learning_assistant.services.ai_client import SSEContentParser


def frame(piece):
    value = {"choices": [{"delta": {"content": piece}}]}
    return b"data: " + json.dumps(value, ensure_ascii=False).encode() + b"\n\n"


STOP = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
DONE = b'data: [DONE]\n\n'
BAD = frame("不").replace(b'"content":', b'"content"!', 1)
HEALTHY = frame("我") + frame("不") + frame("同意") + STOP + DONE
DAMAGED = frame("我") + BAD + frame("同意") + STOP + DONE


def parse(*chunks):
    parser = SSEContentParser()
    seen = []
    for chunk in chunks:
        seen.extend(parser.feed(chunk))
    seen.extend(parser.close())
    text = "".join(parser.content)
    assert "".join(seen) == text
    return text, parser.failure_message(text)


class TestDataIntegrity(unittest.TestCase):
    def test_corrupt_middle_does_not_join_opposite_meaning(self):
        text, error = parse(DAMAGED)
        self.assertIsNotNone(error)
        self.assertIn("不完整", error)
        self.assertEqual(text, "我")

    def test_bad_at_start(self):
        text, error = parse(BAD, frame("伪完整"), DONE)
        self.assertIsNotNone(error)
        self.assertEqual(text, "")

    def test_bad_at_eof(self):
        self.assertIsNotNone(parse(frame("有内容"), b'data: {"choices":')[1])

    def test_utf8_damage(self):
        self.assertIsNotNone(parse(frame("甲"), b'data: {"content":"\xff"}\n\n', DONE)[1])

    def test_nonobject_data(self):
        for raw in [b"null", b"[]", b"true", b'"text"']:
            with self.subTest(raw=raw):
                self.assertIsNotNone(parse(frame("甲"), b"data: " + raw + b"\n\n", DONE)[1])

    def test_every_two_chunk_split_valid(self):
        for k in range(len(HEALTHY) + 1):
            self.assertEqual(parse(HEALTHY[:k], HEALTHY[k:]), ("我不同意", None), k)

    def test_every_two_chunk_split_damaged(self):
        for k in range(len(DAMAGED) + 1):
            text, error = parse(DAMAGED[:k], DAMAGED[k:])
            self.assertIsNotNone(error, k)
            self.assertEqual(text, "我", k)

    def test_one_byte_and_crlf(self):
        stream = HEALTHY.replace(b"\n", b"\r\n")
        self.assertEqual(parse(*(bytes([i]) for i in stream)), ("我不同意", None))

    def test_metadata_and_usage(self):
        chunks = [b": keep-alive\n\n", b"data: \n\n",
                  b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
                  frame("甲"), STOP,
                  b'data: {"choices":[],"usage":{"completion_tokens":1}}\n\n', DONE]
        self.assertEqual(parse(*chunks), ("甲", None))

    def test_multiline_valid_object(self):
        self.assertEqual(parse(b'data: {"choices":\ndata: [{"delta":{"content":"A"}}]}\n\n'), ("A", None))

    def test_project_legacy_eof_flush(self):
        self.assertEqual(parse(frame("好").rstrip()), ("好", None))

    def test_api_error_preserved(self):
        message = parse(frame("甲"), b'data: {"error":{"message":"test-only"}}\n\n')[1]
        self.assertIn("模型服务返回错误", message)
        self.assertNotIn("test-only", message)

    def test_length_and_filter_preserved(self):
        self.assertIn("截断", parse(frame("甲"), STOP.replace(b"stop", b"length"))[1])
        self.assertIn("过滤", parse(frame("甲"), STOP.replace(b"stop", b"content_filter"))[1])

    def test_marker_alone_is_not_success(self):
        self.assertIsNotNone(parse(DONE)[1])

    def test_request_isolation(self):
        self.assertIsNotNone(parse(DAMAGED)[1])
        self.assertEqual(parse(HEALTHY), ("我不同意", None))

    def test_undetectable_whole_event_omission_documented(self):
        # No sequence numbers or integrity field. This case stays undetectable.
        self.assertEqual(parse(frame("我"), frame("同意"), STOP, DONE), ("我同意", None))
