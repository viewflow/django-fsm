"""A local ASGI desk supervises the MCP subprocess and survives its exit."""

import argparse
import asyncio
import os
from uuid import uuid4

import django
from django.conf import settings
from django.core.management import call_command


def seed() -> None:
    from .models import Request
    from . import square

    if not Request.objects.filter(pk="R-1042").exists():
        key = settings.DATA / "seed-key"
        if not key.exists():
            key.write_text(uuid4().hex)
        try:
            payment = square.payment(key.read_text())
        except square.Unverified as exc:
            status = f" (HTTP {exc.status})" if exc.status else ""
            hint = (
                "Check SQUARE_SANDBOX_TOKEN and the Sandbox account permissions."
                if exc.status in (401, 403) or isinstance(exc, square.AccessDenied)
                else "Check the provider and connection, then restart with the same data directory."
            )
            raise SystemExit(
                f"Could not verify the test payment{status}. {hint}"
            ) from None
        Request.objects.create(request_id="R-1042", payment_id=payment, amount=2000)


def run(port: int) -> None:
    import uvicorn
    from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
    from django.core.asgi import get_asgi_application
    from . import views

    app = ASGIStaticFilesHandler(get_asgi_application())
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, lifespan="off", access_log=False
    )
    # Reserve the port before creating a Sandbox payment or launching a child.
    with config.bind_socket() as sock:
        call_command("migrate", run_syncdb=True, interactive=False, verbosity=0)
        seed()

        async def serve() -> None:
            views.start("A")
            await uvicorn.Server(config).serve(sockets=[sock])

        asyncio.run(serve())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--sandbox", action="store_true")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    if args.sandbox and not os.environ.get("SQUARE_SANDBOX_TOKEN"):
        parser.error("Set SQUARE_SANDBOX_TOKEN for --sandbox")
    os.environ["SIMPLE_MCP_SANDBOX"] = str(int(args.sandbox))
    os.environ["DJANGO_SETTINGS_MODULE"] = "tests.simple_mcp.settings"
    django.setup()
    try:
        run(args.port)
    except KeyboardInterrupt:
        pass
