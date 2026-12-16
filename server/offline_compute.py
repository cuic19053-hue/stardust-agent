"""Local pure functions for the workbench. The Unix socket is the only ingress."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import socketserver
import stat
import struct
from threading import BoundedSemaphore

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError

from proposal import direct_document_engine as documents
from proposal import direct_project_engine as projects
from proposal import direct_workbench_engine as workbench

# Never load app.py, the database store, or the model/credential broker as an application.
OPERATIONS = {
    "document-extract": (documents.ExtractInput, documents.extract),
    "document-index": (documents.IndexInput, documents.index),
    "project-render-diagram": (projects.Figure, projects.render_figure),
    "project-recommend-outline": (projects.ProjectSnapshot, projects.outline),
    "project-preview-fact-update": (projects.ProjectSnapshot, projects.preview_fact_update),
    "project-check-fact-update": (projects.Confirmation, projects.check_fact_update),
    "project-check-amendment": (projects.AmendmentSnapshot, projects.check_amendment),
    "figure-specs": (workbench.Figures, workbench.figure_specs),
}
LIMIT = 16 * 1024 * 1024
SOCKET = Path("/run/stardust-offline/compute.sock")


def dispatch(request):
    if not isinstance(request, dict) or request.keys() != {"op", "body"}:
        return 400, None
    op = request["op"]
    if not isinstance(op, str) or op not in OPERATIONS:
        return 404, None
    schema, handler = OPERATIONS[op]
    try:
        payload = schema.model_validate(request["body"])
        if op == "document-index" and payload.allow_private_embeddings:
            return 422, None
        return 200, jsonable_encoder(handler(payload))
    except HTTPException as error:
        return error.status_code, None
    except ValidationError:
        return 422, None


def extract_stream(request, stream):
    # Separate binary operation. The header may contain only parser inputs.
    body = request.get("body")
    if (request.keys() != {"op", "body"} or not isinstance(body, dict)
            or body.keys() != {"original_name", "kind"}):
        return 400, None
    try:
        meta = documents.ExtractInput(**body, content_base64="")
    except ValidationError:
        return 422, None
    with io.BytesIO() as contents:
        while True:
            prefix = stream.read(4)
            if len(prefix) != 4:
                return 400, None
            size, = struct.unpack("!I", prefix)
            if not size:
                break
            if size > 65536 or contents.tell() + size > documents.MAX_UPLOAD_BYTES:
                return 413, None
            block = stream.read(size)
            if len(block) != size:
                return 400, None
            contents.write(block)
        return 200, documents._extract(meta.original_name, meta.kind, contents.getvalue())


class Request(socketserver.StreamRequestHandler):
    timeout = 10

    def handle(self):
        try:
            length, = struct.unpack("!I", self.rfile.read(4))
            if not 0 < length <= LIMIT:
                return
            data = self.rfile.read(length)
            if len(data) != length:
                return
            frame = json.loads(data)
            if isinstance(frame, dict) and frame.get("op") == "document-stream":
                self.request.settimeout(50)
                status, result = extract_stream(frame, self.rfile)
            else:
                status, result = dispatch(frame)
            payload = json.dumps(result, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()
            if len(payload) > LIMIT:
                status, payload = 502, b"null"
        except (OSError, struct.error):
            return
        except Exception:
            # Neither exception messages nor submitted files belong in system logs.
            status, payload = 500, b"null"
        self.wfile.write(struct.pack("!II", status, len(payload)) + payload)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, path, handler=Request):
        self.capacity = BoundedSemaphore(2)
        super().__init__(str(path), handler)

    def process_request(self, request, client_address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.capacity.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.capacity.release()

    def handle_error(self, request, client_address):
        print("offline compute connection closed", flush=True)


if __name__ == "__main__":
    os.umask(0o007)
    if SOCKET.exists():
        if not stat.S_ISSOCK(SOCKET.lstat().st_mode):
            raise RuntimeError("Unexpected socket location")
        SOCKET.unlink()
    with Server(SOCKET) as server:
        SOCKET.chmod(0o660)
        server.serve_forever()
