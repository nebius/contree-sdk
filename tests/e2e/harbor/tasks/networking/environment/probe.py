import socket
import sys


allowed, blocked = sys.argv[1:]
with socket.create_connection((allowed, 443), timeout=3):
    pass
try:
    connection = socket.create_connection((blocked, 443), timeout=3)
except OSError:
    pass
else:
    connection.close()
    raise SystemExit(f"Unexpected access to {blocked}")
