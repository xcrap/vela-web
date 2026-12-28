"""Generate reviewable Caddy, systemd and launchd files without loading any service."""

from pathlib import Path
import plistlib
import re
import sys
import tempfile


def add_commands(commands):
    service = commands.add_parser("service:plan", help="write Caddy, systemd and launchd files to a new directory")
    service.add_argument("app", type=Path, nargs="?", default=Path.cwd())
    service.add_argument("--manager", choices=("launchd", "systemd"),
                         default="systemd" if sys.platform == "linux" else "launchd")
    service.add_argument("--socket", type=Path, required=True)
    service.add_argument("--origin", required=True)
    service.add_argument("--active", type=Path, help="stable private socket link used by the proxy during cutovers")
    service.add_argument("--storage", type=Path, required=True)
    service.add_argument("--key-file", type=Path, required=True)
    service.add_argument("--previous-key-file", type=Path, action="append", default=[])
    service.add_argument("--label", default="local.vela.notes")
    service.add_argument("-o", "--output", type=Path, required=True)


def proxy(origin, socket):
    match = re.fullmatch(r"https://[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::([1-9][0-9]{0,4}))?", origin)
    if not match or ".." in origin or len(origin) > 260 or int(match[1] or "443") > 65535:
        raise ValueError("Expected a lowercase HTTPS origin without a trailing slash")
    if len(socket.as_posix().encode()) >= 104 or not re.fullmatch(r"/[0-9a-zA-Z/_.-]+", str(socket)):
        raise ValueError("Choose a short, absolute socket path with simple ASCII names")
    return f"""{origin} {{
    reverse_proxy unix/{socket} {{
        header_up Host {{http.request.hostport}}
        header_up X-Forwarded-For {{http.request.remote.host}}
        header_up X-Forwarded-Proto https
    }}
}}
"""


def unit(label, argv):
    # Quote literal arguments without shell expansion, systemd environment
    # expansion or specifier substitution. The launcher changes into the app.
    def quote(arg):
        if any(ord(c) < 32 or ord(c) == 127 for c in arg):
            raise ValueError("Control characters in a service argument")
        return '"' + arg.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'

    command = " ".join(quote(arg) for arg in argv)
    return f"""[Unit]
Description=Vela Web {label}
After=network.target

[Service]
Type=exec
ExecStart={command}
UMask=0077
NoNewPrivileges=yes
Restart=always
RestartSec=10
TimeoutStopSec=25
KillMode=mixed

[Install]
WantedBy=default.target
"""


def plan(args, app):
    if not re.fullmatch("[a-z][a-z0-9.-]{1,90}", args.label):
        raise ValueError("Expected a lowercase service label")
    if args.output.exists() or args.output.is_symlink():
        raise ValueError(f"Destination already exists: {args.output}")
    socket, key, storage = args.socket.absolute(), args.key_file.absolute(), args.storage.absolute()
    caddy = proxy(args.origin, socket)
    if args.active:
        active = args.active.absolute()
        if active == socket or active.with_name(active.name + ".previous") == socket:
            raise ValueError("Choose distinct paths for the listener and proxy link")
        caddy = proxy(args.origin, active)
    services = {
        "web": ["start", "--origin", args.origin, "--socket", str(socket), "--key-file", str(key)],
        "queue": ["queue:work", "--watch"],
        "scheduler": ["schedule:work"],
    }
    for previous in args.previous_key_file:
        services["web"].extend(["--previous-key-file", str(previous.absolute())])
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        stage = Path(tmp) / "plan"
        stage.mkdir(mode=0o700)
        (stage / "Caddyfile").write_text(caddy)
        for name, command in services.items():
            label = args.label + "." + name
            argv = [str(app / "web"), *command, "--storage", str(storage)]
            if args.manager == "systemd":
                (stage / (label + ".service")).write_text(unit(label, argv))
                continue
            config = {
                "Label": label,
                "ProgramArguments": argv,
                "WorkingDirectory": str(app),
                "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10, "ExitTimeOut": 25,
                "StandardOutPath": str(storage / (name + ".log")),
                "StandardErrorPath": str(storage / (name + ".error.log")),
                "Umask": 0o077,
            }
            (stage / (label + ".plist")).write_bytes(plistlib.dumps(config))
        stage.rename(args.output)
    print(f"Generated {args.output}. No services installed.")
