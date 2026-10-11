"""Распределённая трассировка: идентификаторы и буфер спанов (раздел 24, п. 8)."""
import pytest

from lc_common import tracing as tr


def test_ids_have_w3c_shape():
    assert len(tr.new_trace_id()) == 32 and len(tr.new_span_id()) == 16
    assert tr.new_trace_id() != tr.new_trace_id()


def test_traceparent_roundtrip():
    t, s = tr.new_trace_id(), tr.new_span_id()
    h = tr.format_traceparent(t, s)
    assert h == f"00-{t}-{s}-01"
    assert tr.parse_traceparent(h) == (t, s, True)
    assert tr.parse_traceparent(tr.format_traceparent(t, s, sampled=False)) == (t, s, False)


@pytest.mark.parametrize("bad", [None, "", "garbage", "00-" + "0" * 32 + "-" + "1" * 16 + "-01",
                                 "00-" + "a" * 32 + "-" + "0" * 16 + "-01", "01-" + "a" * 32 + "-" + "b" * 16 + "-01",
                                 "00-" + "A" * 31 + "-" + "b" * 16 + "-01"])
def test_invalid_traceparent_is_ignored(bad):
    assert tr.parse_traceparent(bad) is None


def test_span_duration_and_dict():
    sp = tr.Span(tr.new_trace_id(), "agent.chunk", "agent:w1", parent_id="a" * 16, attrs={"ids": 10})
    assert sp.duration_ms is None
    d = sp.finish().to_dict()
    assert d["duration_ms"] >= 0 and d["status"] == "ok" and d["parent_id"] == "a" * 16 and d["attrs"] == {"ids": 10}
    sp2 = tr.Span(tr.new_trace_id(), "x", "s").finish("error")
    assert sp2.status == "error"


def test_buffer_filters_by_trace_and_is_bounded():
    buf = tr.SpanBuffer(max_size=5)
    a, b = tr.new_trace_id(), tr.new_trace_id()
    for i in range(4):
        buf.add(tr.Span(a, f"s{i}", "svc").finish())
    buf.add(tr.Span(b, "other", "svc").finish())
    got = buf.drain(a)
    assert [sp["name"] for sp in got] == ["s0", "s1", "s2", "s3"] and len(buf) == 1
    assert [sp["name"] for sp in buf.drain()] == ["other"] and len(buf) == 0
    for i in range(12):                                             # переполнение: самые старые отбрасываются
        buf.add(tr.Span(a, f"n{i}", "svc").finish())
    assert len(buf) == 5 and buf.drain()[0]["name"] == "n7"


def test_context_manager_records_error_and_reraises():
    buf = tr.SpanBuffer()
    t = tr.new_trace_id()
    with buf.span(t, "ok", "svc", item=1):
        pass
    with pytest.raises(ValueError):
        with buf.span(t, "bad", "svc"):
            raise ValueError("x")
    names = {sp["name"]: sp["status"] for sp in buf.drain()}
    assert names == {"ok": "ok", "bad": "error"}
