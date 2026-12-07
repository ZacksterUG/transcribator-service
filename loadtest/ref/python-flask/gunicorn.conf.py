bind = "0.0.0.0:8080"
workers = 4
worker_class = "gthread"
threads = 16
loglevel = "warning"


def post_fork(server, worker):
    import app
    app.pool.open()
    app.start_writer()
