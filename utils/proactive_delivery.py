"""Platform policy for scheduled sends, separate from interactive replies."""

QQ_OFFICIAL = frozenset({"qq_official", "qq_official_webhook"})


def proactive_platform_name(context, session_id):
    lookup = getattr(context, "get_platform_inst", None)
    platform = lookup(session_id.split(":", 1)[0]) if callable(lookup) else None
    return platform.meta().name if platform is not None else None
