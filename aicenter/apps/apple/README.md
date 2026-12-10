# AICenter Mac App

This directory contains the SwiftUI online Mac client described in
`opencodex/mac.app.plan.md`.

## Local verification

Run the package checks from this directory:

```sh
cd aicenter/apps/apple
swift test
swift build
swift run AICenterMacSmoke
node Tests/rich-content.test.js
```

To create an installable local build, run:

```sh
Packaging/package-macos-app.sh
```

This creates `AICenter.app`, a ZIP, and a DMG in a timestamped directory under
`/tmp` (or in the path passed as the script's first argument). The app defaults to
`http://127.0.0.1:18787`; set `AICENTER_GATEWAY_URL` to use another Gateway.
The local build uses an ad-hoc signature and is not notarized for public
distribution.

The tests cover chat selection and history loading, socket lifecycle, stale
response handling, new-chat submission, and frozen profiles. The smoke target
checks native item replacement and streaming delta merging. The rich-content
smoke checks packaged Markdown, image, and KaTeX rendering. Open this package in
Xcode and run the `AICenterMacApp` executable target. Set
`AICENTER_GATEWAY_URL` for a local SSH tunnel; the default is
`http://127.0.0.1:18787`. The app uses `source=desktop` for Commands and does
not require a local Codex installation.

The transcript uses one WKWebView per chat window and applies item-level DOM
updates from the Gateway stream. This keeps WebKit process count and repeated
Markdown/KaTeX parsing low as a conversation grows.
