# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import asyncio
import contextvars

from typing import Any

from ..bindings import context as context_module
from ..otel import configure_opentelemetry, otel_manager


def get_current_loop():
    return asyncio.events.get_event_loop()


async def execute_async(function, args) -> Any:
    return await function(**args)


def execute_sync(function, args) -> Any:
    return function(**args)


invocation_id_cv = contextvars.ContextVar('invocation_id', default=None)


def run_sync_func(invocation_id, context, func, params):
    # This helper exists because we need to access the current
    # invocation_id from ThreadPoolExecutor's threads.
    # R2P2 also overlays this module onto older published runtime packages.
    scope = (context_module._begin_invocation_scope(invocation_id)
             if getattr(context_module, '_LOG_CORRELATION_VERSION', None) == 1
             else None)
    try:
        context.thread_local_storage.invocation_id = invocation_id
        token = invocation_id_cv.set(invocation_id)
        try:
            if (otel_manager.get_azure_monitor_available()
                    or otel_manager.get_otel_libs_available()):
                # A pooled thread must not retain this invocation's span.
                invocation_context = contextvars.copy_context()
                invocation_context.run(configure_opentelemetry, context)
                return invocation_context.run(execute_sync, func, params)
            return execute_sync(func, params)
        finally:
            invocation_id_cv.reset(token)
            context.thread_local_storage.invocation_id = None
    finally:
        if scope is not None:
            context_module._end_invocation_scope(scope)
