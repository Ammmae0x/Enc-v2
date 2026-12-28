"""Local test fixture. Two processes refuse SIGTERM and otherwise exit after 10s."""

import os
import signal
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = os.fork()
if child:
    print(child, flush=True)
time.sleep(10)
