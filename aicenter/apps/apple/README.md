# AICenter Mac App

This directory contains the SwiftUI online Mac client described in
`opencodex/mac.app.plan.md`.

## Local verification

The host used for development has Swift command-line tools but no full Xcode
installation. The shared Foundation client and projection core can still be
verified directly:

```sh
cd aicenter/apps/apple
swiftc -emit-module -emit-library -module-name AICenterCore \
  Sources/AICenterCore/*.swift \
  -o /tmp/libAICenterCore.dylib \
  -emit-module-path /tmp/AICenterCore.swiftmodule
swiftc -I /tmp -L /tmp -lAICenterCore \
  Sources/AICenterMacSmoke/main.swift -o /tmp/aicenter-mac-smoke
DYLD_LIBRARY_PATH=/tmp /tmp/aicenter-mac-smoke
```

The smoke target verifies native item replacement and streaming delta merging.
With Xcode installed, open this package and run the `AICenterMacApp` executable
target. Set `AICENTER_GATEWAY_URL` for a local SSH tunnel; the default is
`http://127.0.0.1:8787`. The app uses `source=desktop` for Commands and does
not require a local Codex installation.
