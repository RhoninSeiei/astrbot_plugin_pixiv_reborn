from contextlib import AsyncExitStack, asynccontextmanager, suppress

REQUEST_FAILED = "请求未完成，请稍后再试。"


def _active_reporter(context):
    lookup = getattr(context, "get_registered_star", None)
    metadata = lookup("astrbot_plugin_jetlink") if callable(lookup) else None
    if getattr(metadata, "activated", False) is True:
        return getattr(metadata, "star_cls", None)
    return None


@asynccontextmanager
async def observed_get(session, url, *, context=None, proxy=None, **kwargs):
    """Observe the connection of a single proxied request without changing its result."""
    reporter = attempt = None
    if proxy:
        with suppress(Exception):
            reporter = _active_reporter(context)
            if callable(getattr(reporter, "report_proxy_failure", None)):
                attempt = reporter.begin_proxy_attempt(component="plugin", target="pixiv")

    async with AsyncExitStack() as stack:
        try:
            response = await stack.enter_async_context(
                session.get(url, proxy=proxy, **kwargs)
            )
        except Exception as error:
            if attempt is not None:
                with suppress(Exception):
                    from aiohttp import ClientProxyConnectionError

                    if (
                        isinstance(error, ClientProxyConnectionError)
                        and _active_reporter(context) is reporter
                    ):
                        attempt.observe_aiohttp_error(error)
                        reporter.report_proxy_failure(attempt)
            raise
        yield response
