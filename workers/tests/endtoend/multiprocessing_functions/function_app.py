# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
import json
import multiprocessing
import os
import sys
from concurrent.futures import ProcessPoolExecutor

import azure.functions as func

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)

CHILD_TIMEOUT_SEC = 60


def child_process() -> None:
    return None


def _main_module_info() -> dict:
    main_module = sys.modules.get('__main__')
    return {
        'main_present': main_module is not None,
        'main_file': getattr(main_module, '__file__', None),
    }


@app.route(route="spawn_process")
def spawn_process(req: func.HttpRequest) -> func.HttpResponse:
    # Mirrors the reproduction in
    # https://github.com/Azure/azure-functions-python-worker/issues/1903
    result = _main_module_info()
    context = multiprocessing.get_context('spawn')
    process = context.Process(target=child_process)
    process.start()
    process.join(CHILD_TIMEOUT_SEC)
    if process.is_alive():
        process.kill()
        process.join()
    result['exit_code'] = process.exitcode
    return func.HttpResponse(json.dumps(result), mimetype='application/json')


@app.route(route="spawn_process_pool")
def spawn_process_pool(req: func.HttpRequest) -> func.HttpResponse:
    result = _main_module_info()
    context = multiprocessing.get_context('spawn')
    with ProcessPoolExecutor(max_workers=1, mp_context=context) as executor:
        child_pid = executor.submit(os.getpid).result(CHILD_TIMEOUT_SEC)
    result['parent_pid'] = os.getpid()
    result['child_pid'] = child_pid
    return func.HttpResponse(json.dumps(result), mimetype='application/json')
