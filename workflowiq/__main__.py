"""Start WorkflowIQ:  python -m workflowiq [port] [--no-browser] [--users users.json]

With --users every request needs a login and roles apply (see workflowiq/auth.py).
Set WORKFLOWIQ_AUDIT_KEY to a long secret to seal the audit log (see workflowiq/blackbox.py).
"""

import sys
import threading
import webbrowser

from .server import serve

argv = sys.argv[1:]
users = argv[argv.index("--users") + 1] if "--users" in argv else None
args = [a for a in argv if not a.startswith("--") and a != users]
port = int(args[0]) if args else 8000
server = serve(port, users_path=users)
url = f"http://127.0.0.1:{port}/"
print(f"WorkflowIQ is running at {url}  (press Ctrl+C to stop)")
if "--no-browser" not in sys.argv:
    threading.Timer(0.5, webbrowser.open, args=(url,)).start()
try:
    server.serve_forever()
except KeyboardInterrupt:
    print("\nStopped.")
