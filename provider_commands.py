"""Source-only provider registration, publication and repair commands."""

from pathlib import Path

from development import provider_name
from provider_cache import Cache
import provider_catalog as catalog
from provider_remote import Registry, restore
import providers
import updates


def add_commands(commands):
    import registry_publish
    registry_publish.add_command(commands)
    verify = commands.add_parser("package:verify", help="verify locked provider files offline")
    verify.add_argument("app", type=Path)
    index = commands.add_parser("package:index", help="build a static provider index in a new directory")
    index.add_argument("directory", type=Path)
    index.add_argument("-o", "--output", type=Path, required=True)
    for task, help_text in (
        ("add", "register a local provider or resolve one from an HTTPS index"),
        ("discover", "register providers from a local catalog or HTTPS index"),
        ("search", "list packages available in a pinned HTTPS index"),
        ("restore", "restore missing locked files from a catalog or approved index"),
        ("update", "preview or apply changes from a catalog or pinned HTTPS index"),
    ):
        command = commands.add_parser("package:" + task, help=help_text)
        if task != "search":
            command.add_argument("app", type=Path)
        command.add_argument("source", help="local directory or HTTPS URL to index.json")
        command.add_argument("--ca-file", type=Path, help="trusted private HTTPS root certificate")
        command.add_argument("--token-env", metavar="NAME", help="read a private registry token from NAME")
        command.add_argument("--cache", type=Path, metavar="DIR", help="reuse verified registry files in DIR")
        command.add_argument("--offline", action="store_true", help="read only from --cache without network access")
        if task != "restore":
            command.add_argument("--sha256", help="expected SHA-256 digest of the remote index")
        if task in ("add", "restore"):
            command.add_argument("--provider", help="select one provider from the remote index")
        if task == "add":
            command.add_argument("--version", help="select an exact or caret version for this installation only")
        if task == "update":
            command.add_argument("--apply", action="store_true", help="apply the reviewed package changes")
    show = commands.add_parser("package:list", help="show provider boot order and versions")
    show.add_argument("app", type=Path, nargs="?", default=Path.cwd())


def run(args, app=None):
    command = args.command
    if command == "package:publish":
        import registry_publish
        return registry_publish.run(args)
    if command == "package:index":
        return catalog.build(args.directory.absolute(), args.output.absolute())
    if command == "package:list":
        for key, value in providers.read(app).items():
            print(key, value["version"])
        return
    if command == "package:verify":
        print(f"Verified {len(updates.verify(app))} files")
        return

    pin = getattr(args, "sha256", None)
    if "://" in args.source:
        if command != "package:restore" and pin is None:
            raise ValueError("Remote packages require --sha256 from a trusted source")
        cache = Cache(args.cache, app) if args.cache else None
        source = Registry(args.source, args.ca_file, pin, cache=cache, offline=args.offline, token_env=args.token_env)
    else:
        if (pin is not None or args.ca_file or getattr(args, "provider", None) or getattr(args, "version", None)
                or command == "package:search" or args.token_env is not None or args.cache or args.offline):
            raise ValueError("Registry options require an HTTPS URL")
        source = Path(args.source).absolute()

    if command == "package:search":
        for item, bundle in source.packages():
            print(item["provider"], item["version"], bundle.digest)
    elif command == "package:restore":
        restore(app, source, provider_name(args.provider) if args.provider is not None else None)
    elif command == "package:update":
        import provider_update
        provider_update.run(app, source, args.apply)
    elif command == "package:add" and isinstance(source, Registry):
        if not args.provider:
            raise ValueError("Remote package:add requires --provider NAME")
        if args.version is not None and (not args.version or args.version.startswith("^^")):
            raise ValueError("Invalid version requirement")
        providers.install(app, source, False, target=provider_name(args.provider), rule=args.version or "*")
    else:
        providers.install(app, source, command == "package:discover")
