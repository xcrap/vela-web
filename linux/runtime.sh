#!/bin/sh
# Install the native Linux host dependencies in a new, private prefix.
# Run as the build user. No apt, sudo, changes to /etc or shell profiles.
set -eu
[ "$(uname -sm)" = "Linux aarch64" ] || { echo "Use a native Linux ARM64 host" >&2; exit 1; }
prefix=${1:-"$HOME/.local/vela-web"}
case "$prefix" in
    *[!A-Za-z0-9_./-]*|*/../*|*/..|*/./*|*/.) echo "Use a simple absolute installation path" >&2; exit 1 ;;
    /*) ;;
    *) echo "Use an absolute installation path" >&2; exit 1 ;;
esac
[ ! -e "$prefix" ] && [ ! -L "$prefix" ] || { echo "Choose a new prefix" >&2; exit 1; }
for tool in clang clang++ cmake ninja pkg-config make tar sha256sum; do
    command -v "$tool" >/dev/null || { echo "Missing $tool. See packages/vela-web/LINUX.md" >&2; exit 1; }
done
archive=${VELA_WEB_ARCHIVES:-}
if [ -n "$archive" ]; then archive=$(cd "$archive" && pwd); fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
extract() {
    name=${1##*/}
    if [ -n "$archive" ]; then
        cp "$archive/$name.tar.gz" "$name.tar.gz"
    else
        curl --fail --location --silent --show-error --retry 2 --proto '=https' \
            "https://codeload.github.com/$1/tar.gz/refs/tags/$2" -o "$name.tar.gz"
    fi
    printf '%s  %s.tar.gz\n' "$3" "$name" | sha256sum -c -
    mkdir "$name"
    tar -xzf "$name.tar.gz" --strip-components=1 -C "$name"
}
extract swiftlang/swift-corelibs-libdispatch swift-6.1.2-RELEASE 26e8f6d661415502c10f909835961cac4edf56a0ab9512a9988489fe98601385
extract gnustep/libobjc2 v2.3 5ead2276b42a534ac40437ce53b2231320b985539dc325453d93874be8d92869
extract gnustep/tools-make make-2_9_4 0c523b3c6e2db4520e35248efcd81b58097ac160099afade63189cb37f50ffac
extract gnustep/libs-base base-1_32_0 01a2748b297971ae662decf8244913db339d6d396e0ad6e177e4aa80134059cc

mkdir -p "$(dirname "$prefix")"
mkdir "$prefix"
export CC=clang CXX=clang++ OBJC=clang OBJCXX=clang++
export PATH="$prefix/bin:$PATH" CMAKE_PREFIX_PATH="$prefix"
export LD_LIBRARY_PATH="$prefix/lib" PKG_CONFIG_PATH="$prefix/lib/pkgconfig"
export LDFLAGS="-L$prefix/lib -Wl,-rpath,$prefix/lib" CPPFLAGS="-I$prefix/include"
export CMAKE_BUILD_PARALLEL_LEVEL=${JOBS:-4}

install_cmake() {
    source=$1
    shift
    cmake -G Ninja -S "$source" -B "build-$source" -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_INSTALL_PREFIX="$prefix" -DCMAKE_INSTALL_LIBDIR=lib \
        -DCMAKE_INSTALL_RPATH="$prefix/lib" -DFETCHCONTENT_FULLY_DISCONNECTED=ON "$@"
    cmake --build "build-$source"
    cmake --install "build-$source"
}
install_cmake swift-corelibs-libdispatch -DBUILD_TESTING=OFF -DENABLE_SWIFT=OFF
# Both libraries must retain Objective-C block captures through the same ABI.
install -m 0644 swift-corelibs-libdispatch/src/BlocksRuntime/Block_private.h "$prefix/include/"
export CFLAGS="$CPPFLAGS" CXXFLAGS="$CPPFLAGS" OBJCFLAGS="$CPPFLAGS" OBJCXXFLAGS="$CPPFLAGS"
install_cmake libobjc2 -DTESTS=OFF -DGNUSTEP_INSTALL_TYPE=NONE -DEMBEDDED_BLOCKS_RUNTIME=OFF
(
    cd tools-make
    ./configure --prefix="$prefix" --with-layout=fhs --with-library-combo=ng-gnu-gnu \
        --enable-objc-arc --with-runtime-abi=gnustep-2.0
    make -j "$CMAKE_BUILD_PARALLEL_LEVEL"
    make install
)
(
    cd libs-base
    # The HTTP and storage adapters use libcurl with TLS. No GNUstep URL transport.
    ./configure --prefix="$prefix" --disable-tls
    make -j "$CMAKE_BUILD_PARALLEL_LEVEL"
    make install
)
printf 'Use this runtime with\nexport PATH="%s/bin:$PATH"\n' "$prefix"
