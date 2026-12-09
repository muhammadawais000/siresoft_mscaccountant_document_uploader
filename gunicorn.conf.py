"""Gunicorn settings, read from the working directory (/app in the image).

The access log shows the path without the query string: the portal's Scan link carries a
one-time code (/scan?code=...), and codes must not reach the logs.
"""

access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(m)s %(U)s %(H)s" %(s)s %(b)s %(L)s'
