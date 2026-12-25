Standalone agent binaries for Linux, no Python needed.

## Security fixes

- The agent now forwards only regular log files from the Ray session folder. It skips a log file that is a link.

`faden-agent-linux-x86_64` and `faden-agent-linux-aarch64`, each with a `.sha256` file.

Fadenstack-authored agent code is licensed under Apache-2.0.
Bundled dependencies retain their own licenses: each binary's
`.THIRD-PARTY-NOTICES.txt` carries their texts, and
`faden-agent license --third-party` prints the same.

Machines normally get them through the install line on the Fadenstack **Machines → Add a machine** page.
Fadenstack 0.7.4.1 is the first server release whose install line gets this version. An older server's install line
installs the version that server pins instead. The install line checks the download against the SHA-256 that the server pins, whether the file comes
from GitHub or from the server. Agents do not update themselves. After upgrading the server, run its install line
on each machine again.

The Linux binaries are built in Debian bookworm (glibc 2.36), so they run on that and newer.
