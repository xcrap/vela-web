# Linux ARM64

Run the full framework on native GNU/Linux ARM64. The reference host is **Debian 13 on AArch64** with glibc 2.38 or newer and a mounted `/proc` filesystem. The supervisor uses `/proc/self/exe` to replace workers. Applications use the same Vela controllers, models, templates and jobs on Linux and Apple Silicon. Each process runs a native executable. Python handles the management commands.

For a smaller notebook without the GNUstep dependencies, see [Portable Web](PORTABLE.md). The [compiler guide](https://github.com/xcrap/vela/blob/main/docs/linux.md) explains the separate Linux cross-build workflow. Build full framework releases on the target operating system. Linux x86-64 and musl are unsupported.

Web selects the native adapter driver automatically. For a direct check with Vela 0.9, run `VELA_DRIVER=legacy ./vela check path/to/app/main.vel`. Linux workspaces on 0.8 call this driver `reference`. Web respects explicit choices such as `VELA_DRIVER=self-hosted`, which limits commands to the standalone compiler subset.

## Prepare Debian

Install a current Rust compiler as described in the [Vela toolchain guide](https://github.com/xcrap/vela/blob/main/docs/linux.md). From a Vela checkout, check the machine type and install the native build dependencies.

```sh
uname -sm
sudo apt-get update
sudo apt-get install build-essential clang cmake ninja-build make pkg-config \
  libffi-dev robin-map-dev libicu-dev libxml2-dev libxslt1-dev \
  libcurl4-openssl-dev libssl-dev libsqlite3-dev libsodium-dev \
  libqrencode-dev libpng-dev zlib1g-dev ca-certificates curl python3 perl
./vela run examples/islands/main.vel
```

Expect `Linux aarch64`. Install `libpq-dev` and `libmariadb-dev` before the first application build for [PostgreSQL, MariaDB and MySQL](docs/database.md). SQLite is sufficient for the starter.

## Install the native libraries

Run the [installer](linux/runtime.sh) as your build user. It needs a new, absolute prefix with no spaces. The default is `$HOME/.local/vela-web`.

```sh
sh packages/vela-web/linux/runtime.sh
export PATH="$HOME/.local/vela-web/bin:$PATH"
gnustep-config --objc-flags
```

Look for `-fobjc-runtime=gnustep-2.0`. The host needs Clang, Objective-C ARC, blocks and the modern GNUstep ABI. The legacy GNU Objective-C runtime cannot link this host. Keep the export in each shell used for building. No system profiles or system library paths are changed.

The installer verifies SHA-256 digests before unpacking each source archive. It builds libdispatch from Swift 6.1.2, libobjc2 2.3, GNUstep Make 2.9.4 and GNUstep Base 1.32.0. HTTP uses libcurl with the system trust store. The build uses four jobs by default. For an offline runtime build, put the four pinned GitHub tag archives in one directory and run the following command **instead of** the default install.

```sh
JOBS=2 VELA_WEB_ARCHIVES="$HOME/archives" \
  sh packages/vela-web/linux/runtime.sh "$HOME/.local/vela-web-v1"
export PATH="$HOME/.local/vela-web-v1/bin:$PATH"
```

| Filename | Source tag |
| --- | --- |
| `swift-corelibs-libdispatch.tar.gz` | `swift-6.1.2-RELEASE` |
| `libobjc2.tar.gz` | `v2.3` |
| `tools-make.tar.gz` | `make-2_9_4` |
| `libs-base.tar.gz` | `base-1_32_0` |

If a build stops part way through installation, examine the log and retry in a fresh prefix. Upgrades can use a separate prefix while a running release retains its previous libraries.

## Run a full application

```sh
app=.build/team-notes
./vela web --framework new "$app" --typed --teams
./vela web routes "$app"
./vela web test "$app"
./vela web migrate "$app"
./vela web serve "$app" --port 8000
```

Open `http://127.0.0.1:8000/` and try the [team workflow](docs/teams.md) with synthetic accounts. Stop with Ctrl-C. The first build compiles the native adapters. Later builds reuse object files in `.build/web-objects`.

Use `--framework` before `new` to select this starter explicitly. Without a compatible `gnustep-config` and Clang on PATH a plain `web new` on Linux creates the portable notebook. Existing portable projects keep their `.vela-portable` marker.

## Check a release

```sh
./vela web release "$app" -o .build/team-release
ldd .build/team-release/server
.build/team-release/web routes
```

Check that all shared libraries resolve on the deployment host. Keep the same runtime prefix, including its library paths, accessible to the application account. For production choose a dedicated prefix that the service cannot modify. Install matching client libraries for the databases you use. Bundles also need `/usr/bin/python3` version 3.9 or later.

Follow [Running a release](docs/deployment.md) to create the key, migrate persistent data and serve behind a trusted HTTPS proxy. On Linux, `web service:plan` generates a Caddyfile and three systemd user services. Review the files as the intended application account. The command leaves installation and activation to the operator.

## Check the framework

Run as an ordinary user. The complete package suite includes the smaller notebooks and needs `libllhttp-dev` and the [concurrent transport](https://github.com/xcrap/vela-http/blob/main/CONCURRENT.md#build-and-test). Configure the [integration fixtures](docs/testing.md#framework-ci) for strict runs.

```sh
python3 -B -W error packages/vela-web/ci.py --framework -v
python3 -B -W error packages/vela-web/ci.py --framework --require-integrations -v
```

The strict run fails on skipped checks. It exercises worker failure and replacement, TLS proxies, private database processes, Redis, browser clients and local provider fixtures. Check the [coverage table](docs/coverage.md) for what still needs verification in a deployment.
