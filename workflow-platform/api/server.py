"""
server.py - Pure Python HTTP server exposing the Workflow Decision Platform REST API.
Endpoints: submit, status, audit, list, workflows, explain, stats
"""

import json
import sys
import os
import traceback
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from core.config_loader import ConfigLoader
from core.state_manager import StateManager, AuditLogger, init_db
from core.workflow_executor import WorkflowExecutor
from models.models import WorkflowRequest

CONFIG_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config")

# Global singletons
# init_db() is called by the test harness or by run() — not at import time
config_loader = ConfigLoader(CONFIG_DIR)
state_manager  = StateManager()
audit_logger   = AuditLogger()
executor       = WorkflowExecutor(state_manager, audit_logger)


def json_response(handler, status: int, data: dict):
    body = json.dumps(data, indent=2, default=str).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(body)


class WorkflowHandler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        print(f"[HTTP] {self.address_string()} - {fmt % args}")

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        qs = parse_qs(parsed.query)

        try:
            # GET /workflows — list all configured workflows
            if path == "/workflows":
                return json_response(self, 200, {
                    "workflows": config_loader.list_workflows(),
                    "count": len(config_loader.list_workflows())
                })

            # GET /requests — list submitted requests
            elif path == "/requests":
                workflow_id = qs.get("workflow_id", [None])[0]
                status = qs.get("status", [None])[0]
                limit = int(qs.get("limit", [50])[0])
                offset = int(qs.get("offset", [0])[0])
                requests = state_manager.list_requests(workflow_id, status, limit, offset)
                return json_response(self, 200, {"requests": requests, "count": len(requests)})

            # GET /requests/{id} — get request result
            elif path.startswith("/requests/"):
                request_id = path.split("/requests/")[1]
                req = state_manager.get_request(request_id)
                if not req:
                    return json_response(self, 404, {"error": "Request not found"})
                return json_response(self, 200, req)

            # GET /audit/{request_id} — full audit trail
            elif path.startswith("/audit/"):
                request_id = path.split("/audit/")[1]
                trail = audit_logger.get_audit_trail(request_id)
                req = state_manager.get_request(request_id)
                return json_response(self, 200, {
                    "request_id": request_id,
                    "status": req["status"] if req else "unknown",
                    "audit_trail": trail,
                    "event_count": len(trail)
                })

            # GET /explain/{request_id} — human-readable decision explanation
            elif path.startswith("/explain/"):
                request_id = path.split("/explain/")[1]
                return json_response(self, 200, self._explain(request_id))

            # GET /history/{request_id} — status change history
            elif path.startswith("/history/"):
                request_id = path.split("/history/")[1]
                history = state_manager.get_history(request_id)
                return json_response(self, 200, {"request_id": request_id, "history": history})

            # GET /health
            elif path == "/health":
                return json_response(self, 200, {
                    "status": "ok",
                    "service": "Workflow Decision Platform",
                    "version": "1.0.0",
                    "workflows_loaded": len(config_loader.list_workflows())
                })

            else:
                return json_response(self, 404, {"error": f"Unknown endpoint: {path}"})

        except Exception as e:
            traceback.print_exc()
            return json_response(self, 500, {"error": str(e)})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(body)
        except Exception:
            return json_response(self, 400, {"error": "Invalid JSON body"})

        try:
            # POST /submit/{workflow_id}
            if path.startswith("/submit/"):
                workflow_id = path.split("/submit/")[1]
                config = config_loader.get(workflow_id)
                if not config:
                    return json_response(self, 404, {"error": f"Workflow '{workflow_id}' not found"})

                request = WorkflowRequest(workflow_id=workflow_id, payload=data)
                result = executor.execute(request, config)
                status_code = 200 if not result.is_duplicate else 200
                return json_response(self, status_code, result.to_dict())

            # POST /workflows/reload/{workflow_id}
            elif path.startswith("/workflows/reload/"):
                workflow_id = path.split("/workflows/reload/")[1]
                config = config_loader.reload(workflow_id)
                if not config:
                    return json_response(self, 404, {"error": "Workflow not found"})
                return json_response(self, 200, {"message": f"Reloaded {workflow_id}", "config": config.to_summary()})

            else:
                return json_response(self, 404, {"error": f"Unknown endpoint: {path}"})

        except Exception as e:
            traceback.print_exc()
            return json_response(self, 500, {"error": str(e), "trace": traceback.format_exc()})

    def _explain(self, request_id: str) -> dict:
        req = state_manager.get_request(request_id)
        if not req:
            return {"error": "Request not found"}

        result = req.get("result", {})
        audit = audit_logger.get_audit_trail(request_id)

        lines = []
        lines.append(f"=== DECISION EXPLANATION for Request {request_id} ===")
        lines.append(f"Workflow : {result.get('workflow_name', 'N/A')}")
        lines.append(f"Decision : {result.get('decision', 'N/A').upper()}")
        lines.append(f"Status   : {result.get('status', 'N/A').upper()}")
        lines.append(f"Reason   : {result.get('decision_reason', 'N/A')}")

        scoring = result.get("scoring")
        if scoring:
            lines.append(f"\n--- SCORING SUMMARY ---")
            lines.append(f"Total Score     : {scoring.get('total_score')}/{scoring.get('max_possible_score')}")
            lines.append(f"Score %         : {scoring.get('score_percentage')}%")
            lines.append(f"Band            : {scoring.get('scoring_band', '').upper()}")
            lines.append(f"Pass Threshold  : {scoring.get('pass_threshold')}")
            lines.append(f"Auto-Approve At : {scoring.get('auto_approve_threshold')}")
            lines.append(f"\nContributing Rules:")
            for r in scoring.get("contributing_rules", []):
                lines.append(f"  ✓ {r['rule_name']} (+{r['score']} pts)")

        lines.append(f"\n--- STAGE TRACE ---")
        for stage in result.get("stage_results", []):
            s_status = stage.get("status", "")
            icon = "✓" if s_status == "passed" else "✗" if s_status == "failed" else "↺"
            lines.append(f"\n[{stage['order']}] {icon} {stage['stage_name']} ({stage['stage_type']})")
            lines.append(f"    Status: {s_status.upper()} | Duration: {stage.get('duration_ms', 0):.1f}ms | Retries: {stage.get('retry_count', 0)}")
            for rule in stage.get("rule_results", []):
                r_icon = "✓" if rule.get("outcome") == "passed" else "✗"
                score_str = f" +{rule.get('score_impact', 0)}pts" if rule.get("score_impact", 0) > 0 else ""
                mand = " [MANDATORY]" if rule.get("mandatory") else ""
                lines.append(f"      {r_icon} {rule.get('rule_name')}{mand}{score_str}")
                if rule.get("reason"):
                    lines.append(f"         → {rule['reason']}")

        lines.append(f"\n--- AUDIT EVENTS ({len(audit)}) ---")
        for evt in audit:
            lines.append(f"  [{evt['timestamp']}] {evt['event_type']}" +
                         (f" | stage={evt['stage_id']}" if evt.get('stage_id') else "") +
                         (f" | rule={evt['rule_id']}" if evt.get('rule_id') else ""))

        return {
            "request_id": request_id,
            "explanation_text": "\n".join(lines),
            "structured": {
                "decision": result.get("decision"),
                "status": result.get("status"),
                "reason": result.get("decision_reason"),
                "scoring": result.get("scoring"),
                "stage_count": len(result.get("stage_results", [])),
                "audit_event_count": len(audit),
                "total_duration_ms": result.get("total_duration_ms")
            }
        }


def run(host="0.0.0.0", port=8080):
    init_db()   # initialise DB at server startup (not at import time)
    server = HTTPServer((host, port), WorkflowHandler)
    print(f"""
╔══════════════════════════════════════════════════════════════╗
║        Workflow Decision Platform — REST API Server          ║
╠══════════════════════════════════════════════════════════════╣
║  Listening on: http://{host}:{port:<38}║
║                                                              ║
║  Endpoints:                                                  ║
║   GET  /health                  — Health check               ║
║   GET  /workflows               — List all workflows         ║
║   POST /submit/<workflow_id>    — Submit a request           ║
║   GET  /requests/<id>           — Get request result         ║
║   GET  /audit/<id>              — Full audit trail           ║
║   GET  /explain/<id>            — Decision explanation       ║
║   GET  /history/<id>            — Status change history      ║
║   GET  /requests                — List requests (with filters)║
╚══════════════════════════════════════════════════════════════╝
    """)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[Server] Shutting down...")
        server.server_close()


if __name__ == "__main__":
    run()
