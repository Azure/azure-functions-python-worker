# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Invocation log-correlation interface used by the proxy worker.

The proxy discovers this through ``get_log_correlation()`` and checks
``version``; runtimes without the getter use the proxy's legacy resolver.
"""
from .bindings import context as _context
from .utils.executor import invocation_id_cv


class LogCorrelation:
    version = 1

    def begin_invocation(self, invocation_id):
        """Scope logs to an invocation; pass the result to end_invocation."""
        scope_state = _context._begin_invocation_scope(invocation_id)
        return scope_state, invocation_id_cv.set(invocation_id)

    def end_invocation(self, state):
        scope_state, token = state
        try:
            invocation_id_cv.reset(token)
        finally:
            _context._end_invocation_scope(scope_state)

    def get_scope(self, context=None):
        """Return the invocation scope (``invocation_id``, ``active``) in
        ``context``, or in the current context when omitted."""
        scope_cv = _context._invocation_scope
        return context.get(scope_cv) if context is not None else scope_cv.get()

    def get_invocation_correlation(self):
        """Return ``(stamped_invocation_id, scope)`` for the current context.

        ``stamped_invocation_id`` is set only when the thread-local ID was
        written by the current task, or by this thread in this context.
        """
        return _context._get_invocation_correlation()


_log_correlation = LogCorrelation()


def get_log_correlation() -> LogCorrelation:
    return _log_correlation
