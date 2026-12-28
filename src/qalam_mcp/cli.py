import argparse
import asyncio
import getpass
import json
import os
import secrets
import sys
from pathlib import Path

from . import auth
from .client import QalamClient
from .errors import QalamError
from .lms.service import LmsService
from .session import LmsSessionStore, SessionStore


def configuration() -> dict:
    # The venv executable makes this independent of an agent's working directory and PATH.
    executable = Path(sys.executable).parent / ("qalam-mcp.exe" if os.name == "nt" else "qalam-mcp")
    return {"mcpServers": {"qalam": {"command": str(executable), "args": ["serve"]}}}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="NUST Qalam and LMS tools for any MCP agent.")
    sub = root.add_subparsers(dest="command")
    serve = sub.add_parser("serve", help="Start the MCP server (stdio by default).")
    serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    login = sub.add_parser(
        "login", help="Sign into Qalam and the LMS once; password prompt is hidden."
    )
    login.add_argument("--username")
    login.add_argument("--lms-username", help="Only if the LMS username differs.")
    login.add_argument("--only", choices=auth.SYSTEMS, help="Sign into one system only.")
    login.add_argument(
        "--browser",
        action="store_true",
        help="Sign in in a visible browser window: Qalam, or the LMS with --only lms.",
    )
    login.add_argument(
        "--cdp-url", help="Use an existing Chromium debug endpoint for browser login."
    )
    login.add_argument("--timeout", type=int, default=300)
    login.add_argument(
        "--remember-qalam",
        action="store_true",
        help="Opt in to automatic Qalam re-login. Saves the password in this system's "
        "credential store, never in a file. Direct HTTPS only; logout removes it.",
    )
    status = sub.add_parser("status", help="Check Qalam and LMS sign-ins.")
    status.add_argument("--offline", action="store_true")
    logout = sub.add_parser("logout", help="Forget the shared local sign-ins.")
    logout.add_argument("--only", choices=auth.SYSTEMS)
    sub.add_parser(
        "shortcut",
        help="Add Sign in to NUST and NUST login safe to the "
        "Desktop, or to the applications menu on Linux.",
    )
    sub.add_parser("config", help="Print local MCP JSON configuration; contains no credentials.")
    token = sub.add_parser(
        "token", help="Create/show the separate secret used for HTTP MCP access."
    )
    token.add_argument("--rotate", action="store_true")
    return root


def lms_browser_result(result: dict, lms: LmsService, timeout: int) -> dict:
    """Finishes the LMS part of a login in a browser, keeping the Qalam part as it was."""
    from . import browser_auth

    print(
        "The LMS signs in on NUST's own page. Complete it in the browser window that opens; "
        "it closes by itself.",
        file=sys.stderr,
    )
    lms_login = auth.each(
        {"lms": lambda: asyncio.run(browser_auth.lms_browser_login(lms, timeout))}
    )
    result = {**result, "lms": lms_login["lms"]}
    return {**result, "ok": all(r["ok"] for name, r in result.items() if name != "ok")}


def main() -> None:
    args = parser().parse_args()
    store = SessionStore()
    lms = LmsService(LmsSessionStore(store.directory))
    try:
        if args.command in (None, "serve"):
            from .server import BearerAuth, create_server

            def csv_env(name):
                return [v.strip() for v in os.environ.get(name, "").split(",") if v.strip()] or None

            server = create_server(
                allowed_hosts=csv_env("QALAM_ALLOWED_HOSTS"),
                allowed_origins=csv_env("QALAM_ALLOWED_ORIGINS"),
            )
            if getattr(args, "transport", "stdio") == "stdio":
                server.run(transport="stdio")
            else:
                import uvicorn

                token = os.environ.get("QALAM_MCP_TOKEN", "").strip()
                path = store.directory / "access-token"
                if not token and path.exists():
                    token = path.read_text().strip()
                if len(token) < 32:
                    raise QalamError(
                        "TOKEN_REQUIRED",
                        "Run qalam-mcp token first, or set "
                        "QALAM_MCP_TOKEN to a secret of at least 32 characters.",
                    )
                app = BearerAuth(server.streamable_http_app(), token)
                uvicorn.run(
                    app, host=args.host, port=args.port, log_level="warning", access_log=False
                )
            return
        if args.command == "login":
            if args.remember_qalam and (args.browser or args.cdp_url or args.only == "lms"):
                raise QalamError("INVALID_OPTIONS", "--remember-qalam requires direct Qalam login.")
            if args.browser and args.only == "lms":
                result = lms_browser_result({}, lms, args.timeout)
            elif args.browser or args.cdp_url:
                from .browser_auth import browser_login

                print(
                    "Complete Qalam sign-in in the browser. Waiting for your student portal… "
                    "(The LMS is separate: qalam-mcp login --only lms.)",
                    file=sys.stderr,
                )
                result = asyncio.run(browser_login(store, args.timeout, args.cdp_url))
            else:
                username = args.username or input("NUST username: ")
                password = getpass.getpass("NUST password: ")
                systems = [args.only] if args.only else None
                result = auth.login(
                    QalamClient(store),
                    lms,
                    username,
                    password,
                    systems,
                    args.lms_username,
                    remember_qalam=args.remember_qalam,
                )
                password = None
                if result.get("lms", {}).get("error") == "LMS_BROWSER_LOGIN_REQUIRED":
                    result = lms_browser_result(result, lms, args.timeout)
        elif args.command == "status":
            result = auth.status(QalamClient(store), lms, not args.offline)
        elif args.command == "logout":
            result = auth.logout(QalamClient(store), lms, [args.only] if args.only else None)
        elif args.command == "shortcut":
            from . import shortcuts

            result = {"ok": True, "paths": [str(path) for path in shortcuts.create()]}
        elif args.command == "config":
            result = configuration()
            if "QALAM_STATE_DIR" in os.environ:
                result["mcpServers"]["qalam"]["env"] = {"QALAM_STATE_DIR": str(store.directory)}
        elif args.command == "token":
            with store.locked():
                path = store.directory / "access-token"
                if args.rotate or not path.exists():
                    store.write_private("access-token", secrets.token_urlsafe(48))
                print(path.read_text().strip())
            return
        else:
            return
        print(json.dumps(result, indent=2))
        if result.get("ok") is False:
            sys.exit(1)
    except QalamError as exc:
        print(json.dumps(exc.as_dict()), file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print("Cancelled.", file=sys.stderr)
        sys.exit(130)
    except OSError:
        print(
            "Could not access the local state directory. Check QALAM_STATE_DIR permissions.",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
