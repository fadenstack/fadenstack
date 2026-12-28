Standalone agent binaries for Linux and for Macs with Apple silicon, no Python needed.

## Security fixes

- On a Mac, the model engine now answers on a Unix socket that only the agent's account can reach. Its metrics port
  needs a token as soon as the server provides one.

## Fixed

- On Linux, the agent's service could keep running an older `/usr/local/bin/faden-agent` after an update, if that
  file came first on the search path. Updating to 0.3.3 with the install line fixes this.
- On Linux, `faden-agent start` and `faden-agent join` now refuse to set up the service when the agent runs from
  `/tmp` or some other paths. An agent installed with the install line is not affected.

`faden-agent-linux-x86_64`, `faden-agent-linux-aarch64`, `faden-agent-macos-arm64` and `faden-agent-macos-arm64.pkg`,
each with a `.sha256` file. There is no build for Intel Macs.

Fadenstack-authored agent code is licensed under Apache-2.0.
Bundled dependencies retain their own licenses: each binary's
`.THIRD-PARTY-NOTICES.txt` carries their texts, and
`faden-agent license --third-party` prints the same.

Machines normally get them through the install line on the Fadenstack **Machines → Add a machine** page.
Each server's install line installs the agent version that server pins. The install line checks the download against the SHA-256 that the server pins, whether the file comes
from GitHub or from the server. Agents do not update themselves. After upgrading the server, run its install line
on each machine again.

The Linux binaries are built in Debian bookworm (glibc 2.36), so they run on that and newer.

[[mac-line]]
It runs on macOS 27 and newer. To check the signatures on a Mac:

```
codesign -dv --verbose=2 faden-agent-macos-arm64
pkgutil --check-signature faden-agent-macos-arm64.pkg
spctl --assess --type install -vv faden-agent-macos-arm64.pkg
```
