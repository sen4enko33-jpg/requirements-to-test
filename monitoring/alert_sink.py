"""The receiver of the alerts in this repository (step 4.3): Alertmanager posts its webhook here, and every alert is
written as one line to the log of the container (docker compose logs alert-sink). It stands for the channel of the
on-call engineer (Slack, Telegram, PagerDuty) in a real deployment. Standard library only."""
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Sink(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        for a in body.get("alerts", []):
            labels, notes = a.get("labels", {}), a.get("annotations", {})
            print(f"ALERT {a.get('status', '?').upper()} {labels.get('alertname')} severity={labels.get('severity')} "
                  f"{ {k: v for k, v in labels.items() if k not in ('alertname', 'severity')} } | "
                  f"{notes.get('summary', '')} | action: {notes.get('action', '')}", flush=True)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):          # only the alerts in the log
        pass


if __name__ == "__main__":
    print("alert-sink: waiting for Alertmanager on :9095", flush=True)
    HTTPServer(("0.0.0.0", 9095), Sink).serve_forever()
    sys.exit(0)
