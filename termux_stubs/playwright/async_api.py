class TimeoutError(Exception):
    pass


def async_playwright(*args, **kwargs):
    raise RuntimeError("Browser login is not available in Termux - send the SSID with /token")
