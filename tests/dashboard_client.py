"""Send dashboard writes using the same origin and marker as the browser."""


def dashboard_post(client, path, *, headers=None, **kwargs):
    base = {"Origin": str(client.make_url("/").origin()), "X-Enc-Dashboard": "1"}
    return client.post(path, headers={**base, **(headers or {})}, **kwargs)
