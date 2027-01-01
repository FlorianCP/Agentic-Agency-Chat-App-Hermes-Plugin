"""The assistant of the app is a Hermes profile. Each message that names a chat also names its profile."""


HEADER = "X-Plugin-Profile"  # In each request to the companion. It names the sender once for all messages.


def sender(ctx):
    """The name of this profile. "default" on a host without profiles."""
    name = getattr(ctx, "profile_name", None)
    return name if isinstance(name, str) and name else "default"
