# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import asyncio
import contextvars
import threading
import weakref

from typing import Type

from .retrycontext import RetryContext
from .tracecontext import TraceContext


_LOG_CORRELATION_VERSION = 1
_invocation_scope = contextvars.ContextVar('invocation_scope', default=None)
_invocation_marker = contextvars.ContextVar('invocation_marker', default=None)


class _InvocationScope:
    def __init__(self, invocation_id):
        self.invocation_id = invocation_id
        self.active = True


class _InvocationMarker:
    def __init__(self, invocation_id):
        self.invocation_id = invocation_id
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        try:
            self.task_ref = weakref.ref(task) if task is not None else None
        except TypeError:
            self.task_ref = None


class _InvocationLocal(threading.local):
    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name == 'invocation_id':
            # A reused thread's TLS can outlive the Context that wrote it.
            marker = _InvocationMarker(value) if value is not None else None
            super().__setattr__('_invocation_marker', marker)
            _invocation_marker.set(marker)

    def __delattr__(self, name):
        super().__delattr__(name)
        if name == 'invocation_id':
            super().__setattr__('_invocation_marker', None)
            _invocation_marker.set(None)


_invocation_id_local = _InvocationLocal()


def _begin_invocation_scope(invocation_id):
    scope = _InvocationScope(invocation_id)
    return (scope, _invocation_scope.set(scope),
            _invocation_marker.set(object()))


def _end_invocation_scope(state):
    scope, scope_token, marker_token = state
    scope.active = False
    _invocation_marker.reset(marker_token)
    _invocation_scope.reset(scope_token)


def _get_invocation_correlation():
    marker = _invocation_marker.get()
    thread_marker = getattr(_invocation_id_local, '_invocation_marker', None)
    invocation_id = None
    if isinstance(marker, _InvocationMarker) and marker.task_ref is not None:
        # A task-written stamp does not belong to another task on the thread.
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is not None and marker.task_ref() is task:
            invocation_id = marker.invocation_id
    elif marker is not None and marker is thread_marker:
        invocation_id = getattr(_invocation_id_local, 'invocation_id', None)
    return invocation_id, _invocation_scope.get()


class Context:
    def __init__(self,
                 func_name: str,
                 func_dir: str,
                 invocation_id: str,
                 thread_local_storage: Type[threading.local],
                 trace_context: TraceContext,
                 retry_context: RetryContext) -> None:
        self.__func_name = func_name
        self.__func_dir = func_dir
        self.__invocation_id = invocation_id
        self.__thread_local_storage = thread_local_storage
        self.__trace_context = trace_context
        self.__retry_context = retry_context

    @property
    def invocation_id(self) -> str:
        return self.__invocation_id

    @property
    def thread_local_storage(self) -> Type[threading.local]:
        return self.__thread_local_storage

    @property
    def function_name(self) -> str:
        return self.__func_name

    @property
    def function_directory(self) -> str:
        return self.__func_dir

    @property
    def trace_context(self) -> TraceContext:
        return self.__trace_context

    @property
    def retry_context(self) -> RetryContext:
        return self.__retry_context


def get_context(invoc_request, name: str,
                directory: str) -> Context:
    """ For more information refer:
    https://aka.ms/azfunc-invocation-context
    """
    trace_context = TraceContext(
        invoc_request.trace_context.trace_parent,
        invoc_request.trace_context.trace_state,
        invoc_request.trace_context.attributes)

    retry_context = RetryContext(
        invoc_request.retry_context.retry_count,
        invoc_request.retry_context.max_retry_count,
        invoc_request.retry_context.exception)

    return Context(
        name, directory, invoc_request.invocation_id,
        _invocation_id_local, trace_context, retry_context)
