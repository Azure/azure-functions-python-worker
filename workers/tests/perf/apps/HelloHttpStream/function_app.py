# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import azure.functions as func
from azurefunctions.extensions.http.fastapi import Request, StreamingResponse


app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)


async def hello_chunks():
    yield b"Hello, "
    yield b"World!"


@app.route(route="Hello", methods=["GET", "POST"])
async def hello(req: Request) -> StreamingResponse:
    return StreamingResponse(hello_chunks(), media_type="text/plain")
