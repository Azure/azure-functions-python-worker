# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
import concurrent.futures
import threading
import unittest
from unittest.mock import MagicMock, patch

from opentelemetry import context as otel_context, trace
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)

from azure_functions_runtime_v1.otel import otel_manager
from azure_functions_runtime_v1.utils.executor import (
    invocation_id_cv,
    run_sync_func,
)


class TestSyncInvocationContext(unittest.TestCase):

    def setUp(self):
        self.context = MagicMock()
        self.context.thread_local_storage = threading.local()
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    def tearDown(self):
        self.executor.shutdown()

    def _get_current_invocation_ids(self):
        return (self.context.thread_local_storage.invocation_id,
                invocation_id_cv.get())

    def test_invocation_id_cleared_after_success(self):
        observed_invocation_ids = []

        def invoke():
            observed_invocation_ids.append(self._get_current_invocation_ids())

        self.executor.submit(
            run_sync_func,
            'test-invocation', self.context, invoke, {}).result()

        remaining_invocation_ids = self.executor.submit(
            self._get_current_invocation_ids).result()
        self.assertEqual(
            observed_invocation_ids,
            [('test-invocation', 'test-invocation')])
        self.assertEqual(remaining_invocation_ids, (None, None))

    def test_invocation_id_cleared_after_exception(self):
        def invoke():
            self.assertEqual(
                self._get_current_invocation_ids(),
                ('test-invocation', 'test-invocation'))
            raise RuntimeError('test error')

        with self.assertRaisesRegex(RuntimeError, 'test error'):
            self.executor.submit(
                run_sync_func,
                'test-invocation', self.context, invoke, {}).result()

        remaining_invocation_ids = self.executor.submit(
            self._get_current_invocation_ids).result()
        self.assertEqual(remaining_invocation_ids, (None, None))

    def test_sync_trace_context_is_scoped_to_reused_executor_thread(self):
        def current_trace_id():
            return trace.get_current_span().get_span_context().trace_id

        with patch.multiple(
            otel_manager,
            _otel_libs_available=True,
            _context_api=otel_context,
            _trace_context_propagator=TraceContextTextMapPropagator(),
        ):
            for fails, trace_digit in ((False, '1'), (True, '2')):
                with self.subTest(fails=fails):
                    trace_id = trace_digit * 32
                    self.context.trace_context.trace_parent = (
                        f'00-{trace_id}-1234567890abcdef-01')
                    self.context.trace_context.trace_state = ''

                    def invoke():
                        self.assertEqual(current_trace_id(), int(trace_id, 16))
                        if fails:
                            raise RuntimeError('test error')

                    result = self.executor.submit(
                        run_sync_func, 'test-invocation', self.context, invoke,
                        {})
                    if fails:
                        with self.assertRaisesRegex(RuntimeError, 'test error'):
                            result.result(timeout=5)
                    else:
                        result.result(timeout=5)

                    self.assertEqual(
                        self.executor.submit(current_trace_id).result(timeout=5),
                        0)
