#!/bin/sh
set -eu
cd "$(dirname "$0")"
swiftc=$(xcrun --find swiftc)
host=$(cd "$(dirname "$swiftc")/../lib/swift/host" && pwd -P)
test -d "$host/SwiftParser.swiftmodule" || {
  echo "Peckish needs a Swift toolchain with host SwiftParser and SwiftSyntax." >&2
  exit 2
}
xcrun --sdk macosx swiftc -O -swift-version 6 -warnings-as-errors \
  -I "$host" -L "$host" -Xlinker -rpath -Xlinker "$host" \
  Sources/*.swift -o peckish
echo "Built $PWD/peckish"
