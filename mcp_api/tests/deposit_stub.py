"""A local stand-in for the Zenodo deposit API."""

import hashlib

from aiohttp import web


class DepositStub:
    """Keeps drafts in memory and records every request it receives."""

    def __init__(self, bucket_on_other_host=None):
        self.depositions = {}
        self.requests = []  # (method, path, Authorization header)
        self.bodies = {}  # bucket key -> bytes
        self.next_id = 100
        self.origin = ""
        self.bucket_on_other_host = bucket_on_other_host
        self.corrupt_checksum = False
        self.redirect_to = None

    def _deposition(self, dep_id):
        dep = self.depositions[dep_id]
        bucket = self.bucket_on_other_host or f"{self.origin}/api/files/bucket-{dep_id}"
        return {**dep, "links": {"bucket": bucket, "html": f"{self.origin}/deposit/{dep_id}"}}

    async def handle(self, request):
        self.requests.append((request.method, request.path, request.headers.get("Authorization")))
        path = request.path
        if path.startswith("/api/files/"):
            if request.content_type != "application/octet-stream":  # as the real API
                return web.json_response({"status": 415, "message": "Invalid 'Content-Type' header"}, status=415)
            if self.redirect_to:
                return web.Response(status=307, headers={"Location": self.redirect_to})
            _, _, _, bucket_name, key = path.split("/", 4)
            body = await request.read()
            self.bodies[key] = body
            digest = hashlib.md5(body, usedforsecurity=False).hexdigest()
            if self.corrupt_checksum:
                digest = "0" * 32
            dep = self.depositions.get(int(bucket_name.rsplit("-", 1)[1]))
            if dep is not None:
                dep["files"].append({"id": f"f{len(dep['files'])}", "filename": key,
                                     "filesize": len(body), "checksum": digest})
            return web.json_response({"key": key, "size": len(body), "checksum": f"md5:{digest}"}, status=201)
        parts = path.split("/")  # '', api, deposit, depositions, id, [actions, name]
        if path == "/api/deposit/depositions" and request.method == "POST":
            body = await request.json() if request.can_read_body else {}
            dep_id = self.next_id
            self.next_id += 1
            self.depositions[dep_id] = {
                "id": dep_id, "state": "unsubmitted", "submitted": False,
                "metadata": {**body.get("metadata", {}), "prereserve_doi": {"doi": f"10.5281/zenodo.{dep_id}"}},
                "files": [],
            }
            return web.json_response(self._deposition(dep_id), status=201)
        dep_id = int(parts[4])
        dep = self.depositions.get(dep_id)
        if dep is None:
            return web.json_response({"message": "not found"}, status=404)
        if len(parts) == 7 and parts[5] == "files" and request.method == "DELETE":
            dep["files"] = [f for f in dep["files"] if f["id"] != parts[6]]
            return web.Response(status=204)
        if len(parts) == 5:
            if request.method == "GET":
                return web.json_response(self._deposition(dep_id))
            if request.method == "PUT":
                body = await request.json()
                dep["metadata"] = body["metadata"]
                return web.json_response(self._deposition(dep_id))
            if request.method == "DELETE":
                if dep["submitted"]:
                    return web.json_response({"message": "forbidden"}, status=403)
                del self.depositions[dep_id]
                return web.Response(status=201)  # as the real API: empty body
        action = parts[6]
        if action == "publish":
            dep.update(state="done", submitted=True, doi=f"10.5281/zenodo.{dep_id}", conceptdoi="10.5281/zenodo.99")
            return web.json_response(self._deposition(dep_id), status=202)
        if action == "newversion":
            new_id = self.next_id
            self.next_id += 1
            self.depositions[new_id] = {"id": new_id, "state": "unsubmitted", "submitted": False,
                                        "metadata": dict(dep["metadata"]), "files": []}
            return web.json_response(
                {"links": {"latest_draft": f"{self.origin}/api/deposit/depositions/{new_id}"}}, status=201)
        return web.json_response({"message": "unknown"}, status=400)

    async def start(self, add_cleanup):
        app = web.Application(client_max_size=1024 ** 3)
        app.router.add_route("*", "/{path:.*}", self.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        add_cleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self.origin = f"http://127.0.0.1:{runner.addresses[0][1]}"
        return self.origin
