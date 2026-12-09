# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import asyncio
import contextvars
import functools

from typing import Any

from ..bindings import context as context_module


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
            result = functools.partial(execute_sync, func)
            return result(params)
        finally:
            invocation_id_cv.reset(token)
            context.thread_local_storage.invocation_id = None
    finally:
        if scope is not None:
            context_module._end_invocation_scope(scope)
