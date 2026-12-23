"""Start WorkflowIQ:  python -m workflowiq [port] [--no-browser]"""

import sys
import threading
import webbrowser

from .server import serve

args = [a for a in sys.argv[1:] if not a.startswith("--")]
port = int(args[0]) if args else 8000
server = serve(port)
url = f"http://127.0.0.1:{port}/"
print(f"WorkflowIQ is running at {url}  (press Ctrl+C to stop)")
if "--no-browser" not in sys.argv:
    threading.Timer(0.5, webbrowser.open, args=(url,)).start()
try:
    server.serve_forever()
except KeyboardInterrupt:
    print("\nStopped.")
