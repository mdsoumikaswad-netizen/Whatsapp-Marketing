# One worker process so exactly one background sender runs; threads handle web traffic.
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"
workers = 1
threads = 8
timeout = 120
accesslog = "-"
