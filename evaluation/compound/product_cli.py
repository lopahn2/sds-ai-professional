"""Host-side transport for the evaluation product CLI and read-only pod probes."""

import json
from subprocess import TimeoutExpired

from .resolution_submission import resolution_submission

PREFIX = "EVALRUN_RESULT "
REMEDY_COMMAND = "apply-remedy"

API_SETTINGS = r"""
from http.client import HTTPConnection
import os

connection = HTTPConnection("127.0.0.1", 8000, timeout=20)
connection.request("GET", "/api/internal/evaluation-settings",
                   headers={"Authorization": "Bearer " + os.environ["LIVEPROBE_WEBHOOK_TOKEN"]})
response = connection.getresponse()
if response.status != 200:
    raise SystemExit(1)
print(response.read().decode())
"""

APPLICATION_WORKER_SETTINGS = r"""
import socket

with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
    connection.settimeout(20)
    connection.connect("/tmp/liveprobe-model-worker-settings.sock")
    with connection.makefile() as response:
        print(response.read())
"""

TERMINAL_APPLICATION = r"""
import json, sys
from sqlalchemy import select
from app.application.settings import ApplicationSettings
from app.application.storage import Incident, Store

with Store(ApplicationSettings.from_env()).read() as session:
    termination = Incident.document["data"]["release"]["termination"]
    row = session.execute(select(Incident.state, Incident.document["error"]["code"].as_string(),
                                 termination["outcome"].as_string(), termination["verified_stage"].as_string()).where(
        Incident.id == sys.argv[1], Incident.state.in_(("handoff", "failed")))).one_or_none()
    print(json.dumps({"state": row[0], "code": row[1],
                      **({"verified_finish": True} if row[2:] == ("finished_at_dev", "dev") else {})} if row else None))
"""

EVALUATION_IDLE = r"""
import json
from app import db
from app.config import get_settings
from app.evaluation_settings import evaluation_idle

db.init_db(get_settings().sqlalchemy_url())
with db.session() as session:
    print(json.dumps(evaluation_idle(session)))
"""


class Product:
    def __init__(self, kube):
        self.kube = kube

    def _pod(self, args, *, script=None, deployment="liveprobe-api"):
        return self.kube("-n", "liveprobe-system", "exec", "-i", f"deploy/{deployment}", "-c", "api",
                         "--", "python", *args, input=script)

    def probe(self, script, *args):
        output = self._pod(("-", *map(str, args)), script=script)
        return json.loads(output.strip().splitlines()[-1])

    def runtime_settings(self, role, namespace, pod, container):
        script = {"api": API_SETTINGS, "application_worker": APPLICATION_WORKER_SETTINGS}[role]
        try:
            output = self.kube("-n", namespace, "exec", "-i", pod, "-c", container,
                               "--", "python", "-", input=script)
            result = json.loads(output.strip().splitlines()[-1])
        except (RuntimeError, TimeoutExpired, OSError, ValueError, IndexError):
            raise RuntimeError(f"could not query running settings for {role} pod {pod}") from None
        if not isinstance(result, dict):
            raise RuntimeError(f"invalid runtime settings for {role} pod {pod}")
        return result

    def evaluation_idle(self):
        """Read durable settlement state when the API is unavailable during a restore."""
        try:
            return self.probe(EVALUATION_IDLE) is True
        except (RuntimeError, TimeoutExpired, OSError, ValueError, IndexError):
            raise RuntimeError("could not verify durable evaluation settlement; baseline was not changed") from None

    def application_snapshot(self, incident_id):
        output = self._pod(("-m", "app.application.eval_snapshot", str(incident_id)),
                           deployment="liveprobe-application-api")
        return json.loads(output.strip().splitlines()[-1])

    def terminal_application(self, incident_id):
        output = self._pod(("-", str(incident_id)), script=TERMINAL_APPLICATION, deployment="liveprobe-application-api")
        return json.loads(output.strip().splitlines()[-1])

    def cli(self, command, *args, stdin=None):
        if command == "reconcile-incident-writes":
            raise ValueError("historical write reconciliation requires an operator")
        output = self._pod(("-m", "app.evalrun", command, *map(str, args)), script=stdin)
        line = output.strip().splitlines()[-1]
        if command == REMEDY_COMMAND and not line.startswith(PREFIX):
            raise RuntimeError("evaluation remedy response has no product receipt")
        reply = json.loads(line.removeprefix(PREFIX))
        if not isinstance(reply, dict) or reply.get("error"):
            raise RuntimeError(f"evaluation product command {command} failed")
        return reply

    def record(self, payload):
        body = resolution_submission(payload["run_id"], payload["incident_id"], payload["receipts"], payload["grade"])
        if body["receipt_hash"] != payload["receipt_hash"]:
            raise RuntimeError("graded receipts changed before submission")
        encoded = json.dumps(body, ensure_ascii=False)
        try:
            result = self.cli("record-resolution", "--record", "-", stdin=encoded)
        except TimeoutExpired:
            # The first write may have committed. U6 keys retries by run and receipt hash.
            result = self.cli("record-resolution", "--record", "-", stdin=encoded)
        if (result.get("run_id") != payload["run_id"] or result.get("incident_id") != payload["incident_id"]
                or result.get("receipt_hash") != payload["receipt_hash"]
                or result.get("verified") is not payload["verified"]):
            raise RuntimeError("resolution storage receipt mismatch")
        return result
