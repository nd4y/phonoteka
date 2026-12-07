"""Generated protobufs only; preserve OTLP data and the previous wire limits."""
from io import BytesIO
import os
from queue import Queue
import sys
import threading
from unittest.mock import patch

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from phonoteka import tracing


def test_export_blocks_without_spans_and_flushes_partial_batch_on_deadline(monkeypatch):
    waits = Queue()
    sent = Queue()

    class RecordingCondition(threading.Condition):
        def wait(self, timeout=None):
            if threading.current_thread().name == 'otlp-export':
                waits.put(timeout)
            return super().wait(timeout)

    def send(_processor, data, count):
        sent.put((data, count))

    monkeypatch.setattr(tracing.threading, 'Condition', RecordingCondition)
    monkeypatch.setattr(tracing, '_encode_export_batch', lambda batch: ([(b'trace', len(batch))], 0))
    monkeypatch.setattr(tracing.BoundedProcessor, '_send', send)
    processor = tracing.BoundedProcessor('https://localhost/generated', None)
    try:
        assert waits.get(timeout=3) is None
        processor.on_end(object())
        assert 0 < waits.get(timeout=3) <= 1
        assert sent.get(timeout=3) == (b'trace', 1)
        assert waits.get(timeout=3) is None
    finally:
        processor.shutdown()
        processor.thread.join(3)
    assert not processor.thread.is_alive()


def test_quantized_export_preserves_real_sdk_spans_and_atomic_encoding_failure():
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import Link, SpanContext, SpanKind, Status, StatusCode

    collector = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource({'service.name':'generated-quantum'}), shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(collector))
    try:
        for index in range(128):
            tracer = provider.get_tracer('generated-'+str(index % 2), '1')
            with tracer.start_as_current_span('http.client', kind=SpanKind.CLIENT,
                    links=[Link(SpanContext(1, 2, False))], attributes={'generated.index':index}) as current:
                current.add_event('generated-event', {'generated.value':index})
                current.set_status(Status(StatusCode.OK))
        spans = collector.get_finished_spans()
        expected = flattened([tracing.encode_spans(spans)])

        class Response:
            status_code = 200
            def __init__(self): self.raw = BytesIO(b'')
            def __enter__(self): return self
            def __exit__(self, *args): pass

        class Session:
            def __init__(self): self.sent = []
            def post(self, endpoint, *, data, **kwargs):
                assert len(data) <= 480*1024
                self.sent.append(ExportTraceServiceRequest.FromString(data))
                return Response()

        original = tracing.encode_spans
        for broken in (False, True):
            session = Session(); calls = []
            def encode(batch):
                calls.append((len(batch), threading.current_thread().name))
                if broken and any(s.attributes['generated.index'] == 17 for s in batch):
                    raise ValueError('generated-encoder-failure')
                return original(batch)
            with patch.object(tracing, 'encode_spans', side_effect=encode):
                processor = tracing.BoundedProcessor('https://localhost/generated', session)
                try:
                    # Admit one whole batch before the consumer can drain it.
                    with processor.lock:
                        for current in spans: processor.on_end(current)
                    assert processor.force_flush(2000)
                    assert all(name == 'otlp-export' for _, name in calls)
                    if broken:
                        assert processor.accepted == processor.dropped == 128
                        assert processor.exported == processor.failed == 0 and session.sent == []
                        # A failed encoding does not kill export or poison the next batch.
                        processor.on_end(spans[0]); assert processor.force_flush(2000)
                        assert processor.exported == 1 and processor.dropped == 128
                    else:
                        assert processor.accepted == processor.exported == 128
                        assert processor.dropped == processor.failed == 0
                        # Different instrumentation scopes are grouped by the SDK.
                        assert sorted(flattened(session.sent)) == sorted(expected)
                        assert len(session.sent) == 1
                finally:
                    processor.shutdown(); processor.thread.join(2)
                assert not processor.thread.is_alive()
    finally:
        provider.shutdown()


def message(resources=1, scopes=1, spans=4, payload=0):
    value = ExportTraceServiceRequest(); number = 0
    for r in range(resources):
        resource = value.resource_spans.add(); resource.schema_url = 'generated-resource-schema'
        resource.resource.attributes.add(key='service.name').value.string_value = f'generated-{r}'
        resource.MergeFromString(b'\xa0\x06\x01')  # Unknown wrapper field survives CopyFrom.
        for s in range(scopes):
            scope = resource.scope_spans.add(); scope.schema_url = 'generated-scope-schema'
            scope.scope.name = f'generated-{s}'; scope.scope.version = '1'
            scope.MergeFromString(b'\xa0\x06\x02')
            for _ in range(spans):
                number += 1; span = scope.spans.add()
                span.trace_id = (r+1).to_bytes(16, 'big'); span.span_id = number.to_bytes(8, 'big')
                span.parent_span_id = b'\x01'*8; span.name = 'http.client'; span.kind = 3
                span.start_time_unix_nano = number; span.end_time_unix_nano = number+1
                span.attributes.add(key='server.address').value.string_value = 'localhost'
                span.attributes.add(key='generated-payload').value.string_value = 'x'*payload
                event = span.events.add(); event.name = 'generated-event'; event.time_unix_nano = number
                span.links.add(trace_id=b'\x02'*16, span_id=b'\x03'*8)
                span.status.code = 1
    return value


def old_single(resource, scope, span):
    """Independent reference: the previous serializer's single-span envelope."""
    value = ExportTraceServiceRequest()
    target = value.resource_spans.add(); target.CopyFrom(resource); target.ClearField('scope_spans')
    group = target.scope_spans.add(); group.CopyFrom(scope); group.ClearField('spans')
    group.spans.add().CopyFrom(span)
    return value.SerializeToString()


def flattened(values):
    result = []
    for value in values:
        for resource in value.resource_spans:
            metadata = type(resource)(); metadata.CopyFrom(resource); metadata.ClearField('scope_spans')
            for scope in resource.scope_spans:
                instrumentation = type(scope)(); instrumentation.CopyFrom(scope); instrumentation.ClearField('spans')
                for span in scope.spans:
                    result.append((metadata.SerializeToString(), instrumentation.SerializeToString(), span.SerializeToString()))
    return result


def parsed(packets):
    return [ExportTraceServiceRequest.FromString(data) for data, _ in packets]


def test_grouping_preserves_every_span_and_all_resource_scope_metadata():
    value = message(resources=2, scopes=2, spans=8)
    packets, dropped = tracing._wire_batches(value)
    old = [old_single(r, s, span) for r in value.resource_spans for s in r.scope_spans for span in s.spans]
    assert dropped == 0 and sum(count for _, count in packets) == 32
    assert flattened(parsed(packets)) == flattened([value])
    assert sum(len(data) for data, _ in packets) < sum(map(len, old))
    assert all(len(data) <= 480*1024 for data, _ in packets)


def test_grouping_does_not_mutate_reused_input_protobuf():
    value = message(resources=2, scopes=2, spans=17, payload=200)
    before = value.SerializeToString()
    first, dropped = tracing._wire_batches(value)
    second, again = tracing._wire_batches(value)
    assert dropped == again == 0 and first == second
    assert value.SerializeToString() == before
    assert flattened(parsed(first)) == flattened([ExportTraceServiceRequest.FromString(before)])


@pytest.mark.parametrize('text,expected', [('a'*256,'a'*256), ('a'*257,'a'*256), ('é'*130,'é'*128), ('🙂'*65,'🙂'*64)])
def test_attribute_utf8_byte_boundary_is_preserved(text, expected):
    assert tracing.safe({'http.route':text,'private.lyrics':'must not export'}) == {'http.route':expected}


def test_string_subclasses_keep_original_attribute_normalization():
    class Text(str): pass
    value = tracing.safe({'http.route':Text('generated')})
    assert value == {'http.route':'generated'} and type(value['http.route']) is str


def test_original_single_span_wire_boundary_includes_metadata():
    value = message(spans=2); resource = value.resource_spans[0]; scope = resource.scope_spans[0]
    low, high = 0, 9000
    while low < high:
        middle = (low+high+1)//2
        scope.spans[0].attributes[1].value.string_value = 'x'*middle
        if len(old_single(resource, scope, scope.spans[0])) <= 8192: low = middle
        else: high = middle-1
    scope.spans[0].attributes[1].value.string_value = 'x'*low
    scope.spans[1].attributes[1].value.string_value = 'x'*(low+1)
    assert len(old_single(resource, scope, scope.spans[0])) <= 8192
    assert len(old_single(resource, scope, scope.spans[1])) > 8192
    packets, dropped = tracing._wire_batches(value)
    assert dropped == 1 and sum(count for _, count in packets) == 1
    expected = ExportTraceServiceRequest.FromString(old_single(resource, scope, scope.spans[0]))
    assert flattened(parsed(packets)) == flattened([expected])


def test_large_valid_batch_splits_without_losing_or_duplicating_spans():
    value = message(spans=128, payload=7600)
    assert all(len(old_single(r, s, span)) <= 8192 for r in value.resource_spans for s in r.scope_spans for span in s.spans)
    packets, dropped = tracing._wire_batches(value)
    assert dropped == 0 and len(packets) >= 2
    assert all(0 < len(data) <= 480*1024 for data, _ in packets)
    assert sum(count for _, count in packets) == 128
    assert flattened(parsed(packets)) == flattened([value])


def test_oversized_resource_metadata_is_still_rejected():
    value = message(spans=1)
    value.resource_spans[0].resource.attributes[0].value.string_value = 'generated-'+'x'*8192
    packets, dropped = tracing._wire_batches(value)
    assert packets == [] and dropped == 1


def test_single_envelope_size_matches_original_at_varint_boundaries():
    for metadata_length in (0, 100, 127, 128, 8000, 8192):
        for payload_length in (0, 1, 100, 127, 128, 7900, 8000, 8192):
            value = message(spans=1, payload=payload_length)
            resource = value.resource_spans[0]; scope = resource.scope_spans[0]
            resource.resource.attributes[0].value.string_value = 'x'*metadata_length
            original = old_single(resource, scope, scope.spans[0])
            packets, dropped = tracing._wire_batches(value)
            if len(original) > 8192:
                assert dropped == 1 and packets == []
            else:
                assert dropped == 0 and sum(count for _, count in packets) == 1
                assert flattened(parsed(packets)) == flattened([ExportTraceServiceRequest.FromString(original)])


@pytest.mark.parametrize('deny_priority', (False, True))
def test_processor_accounts_for_spans_in_grouped_packets_not_packet_count(monkeypatch, deny_priority):
    value = message(spans=128, payload=7000)
    value.resource_spans[0].scope_spans[0].spans[-1].attributes[1].value.string_value = 'x'*9000

    class Response:
        status_code = 200
        def __init__(self): self.raw = BytesIO(b'')
        def __enter__(self): return self
        def __exit__(self, *args): pass

    class Session:
        def __init__(self): self.sent = []
        def post(self, endpoint, *, data, **kwargs):
            assert len(data) <= 480*1024
            self.sent.append(ExportTraceServiceRequest.FromString(data))
            return Response()

    session = Session()
    priority = os.getpriority(os.PRIO_PROCESS, 0) if sys.platform == 'linux' else None
    if deny_priority and hasattr(os, 'setpriority'):
        def denied(*args): raise PermissionError('generated-priority-denied')
        monkeypatch.setattr(os, 'setpriority', denied)
    def encode_batch(batch):
        selected = type(value)(); selected.CopyFrom(value)
        group = selected.resource_spans[0].scope_spans[0]; group.ClearField('spans')
        for index in batch: group.spans.add().CopyFrom(value.resource_spans[0].scope_spans[0].spans[index])
        return selected

    with patch.object(tracing, 'encode_spans', side_effect=encode_batch):
        processor = tracing.BoundedProcessor('https://localhost/generated', session)
        try:
            for index in range(128): processor.on_end(index)
            assert processor.force_flush(2000)
            assert processor.accepted == 128 and processor.exported == 127
            assert processor.dropped == 1 and processor.failed == processor.partial == 0
            expected, _ = tracing._wire_batches(value)
            assert flattened(session.sent) == flattened(parsed(expected))
            if priority is not None:
                assert os.getpriority(os.PRIO_PROCESS, 0) == priority
                worker_priority = os.getpriority(os.PRIO_PROCESS, processor.thread.native_id)
                assert worker_priority == (priority if deny_priority else min(19, priority+5))
        finally:
            processor.shutdown(); processor.thread.join(timeout=2)
        assert not processor.thread.is_alive()


def test_shared_service_resource_packets_match_sdk_across_scope_changes():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import Link, SpanContext, Status, StatusCode

    saved = InMemorySpanExporter()
    providers = []
    for index in range(2):
        provider = TracerProvider(resource=tracing.ServiceResource({'service.name': str(index)}),
                                  shutdown_on_exit=False)
        provider.add_span_processor(SimpleSpanProcessor(saved))
        providers.append(provider)
    scopes = [providers[0].get_tracer('phonoteka', '1'),
              providers[1].get_tracer('phonoteka', '1'),
              providers[1].get_tracer('other', '2', attributes={'scope.label': 'test'})]
    try:
        for index in range(128):
            scope = scopes[0 if index < 39 else 1 if index < 95 else 2]
            with scope.start_as_current_span('dns.lookup', links=[Link(SpanContext(1, 2, False))]) as span:
                span.set_attribute('dns.question.name', 'example.test')
                span.add_event('resolved')
                span.set_status(Status(StatusCode.OK))
        spans = saved.get_finished_spans()
        expected = []
        for offset in range(0, len(spans), 16):
            packets, lost = tracing._wire_batches(tracing.encode_spans(spans[offset:offset + 16]))
            assert lost == 0
            expected.extend(packets)
        with patch.object(tracing, '_encode_span', wraps=tracing._encode_span) as native:
            assert tracing._encode_export_batch(spans) == (expected, 0)
            assert native.call_count >= 16
    finally:
        for provider in providers:
            provider.shutdown()


def test_tcp_phase_templates_match_pinned_otlp_for_local_and_exceptional_spans():
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import Link, NonRecordingSpan, SpanContext, Status, StatusCode, TraceFlags, TraceState

    provider = TracerProvider(resource=tracing.ServiceResource({'service.name': 'wire-test'}), shutdown_on_exit=False)
    saved = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(saved))
    tracer = provider.get_tracer('transport')
    templates = {}
    try:
        for index in range(65):
            parent = SpanContext((1 << 127) + index, (1 << 63) + index, index == 5,
                                 TraceFlags(1), TraceState([('vendor', 'v')]) if index == 6 else TraceState())
            ctx = trace.set_span_in_context(NonRecordingSpan(parent))
            with tracer.start_as_current_span('http.receive_body', context=ctx,
                    attributes={'network.transport':'tcp'}, links=[Link(parent)] if index == 4 else []) as span:
                if index == 1: span.set_status(Status(StatusCode.ERROR))
                if index == 2: span.set_attribute('error.type', 'TimeoutError')
                if index == 3: span.add_event('close')
        spans = saved.get_finished_spans()
        with patch.object(tracing, '_encode_span', wraps=tracing._encode_span) as sdk:
            actual = [tracing._encode_transport_phase(s, templates).SerializeToString() for s in spans]
            assert 2 <= sdk.call_count < len(spans)
        assert actual == [tracing._encode_span(s).SerializeToString() for s in spans]
        expected = []
        for offset in range(0, len(spans), 16):
            packets, dropped = tracing._wire_batches(tracing.encode_spans(spans[offset:offset+16]))
            assert dropped == 0
            expected.extend(packets)
        assert tracing._encode_export_batch(spans) == (expected, 0)
    finally:
        provider.shutdown()


def test_http_dns_templates_preserve_attribute_order_types_and_parent_flags():
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import NonRecordingSpan, SpanContext, SpanKind, Status, StatusCode, TraceFlags

    provider = TracerProvider(resource=tracing.ServiceResource({'service.name': 'wire-test'}), shutdown_on_exit=False)
    saved = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(saved))
    tracer = provider.get_tracer('http-dns')
    try:
        for index in range(30):
            parent = SpanContext(index + 1, index + 10, False, TraceFlags(1 if index % 2 else 3))
            context = trace.set_span_in_context(NonRecordingSpan(parent))
            with tracer.start_as_current_span('network.connect', context=context, attributes={'network.transport': 'tcp'}):
                pass
            attrs = {'dns.question.name': 'local.test', 'dns.answers.count': 1}
            if index == 2:
                attrs = dict(reversed(attrs.items()))
            elif index == 3:
                attrs['dns.answers.count'] = True
            with tracer.start_as_current_span('dns.lookup', context=context, attributes=attrs):
                pass
            with tracer.start_as_current_span('http.client', context=context, kind=SpanKind.CLIENT,
                                              attributes={'http.request.method': 'GET', 'http.route': '/api/get'}) as span:
                span.set_attribute('http.response.status_code', 503 if index == 7 else 200)
                if index == 7:
                    span.set_status(Status(StatusCode.ERROR))
                elif index == 8:
                    span.add_event('retry')
        spans = saved.get_finished_spans()
        templates = {}
        with patch.object(tracing, '_encode_span', wraps=tracing._encode_span) as sdk:
            actual = [tracing._encode_transport_phase(s, templates).SerializeToString() for s in spans]
            assert 3 < sdk.call_count < len(spans)
        assert actual == [tracing._encode_span(s).SerializeToString() for s in spans]
        packets, dropped = tracing._encode_export_batch(spans)
        assert not dropped and sum(count for _, count in packets) == len(spans)
        assert flattened(parsed(packets)) == flattened([tracing.encode_spans(spans)])
    finally:
        provider.shutdown()
