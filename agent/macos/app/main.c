/*
 * The program of "Fadenstack Agent.app". macOS shows a background job under the name and icon of the app its
 * launchd job names (AssociatedBundleIdentifiers, launchd.plist(5)), and only when the job's own program is signed
 * by the app's team. Without that, System Settings > General > Login Items lists the agent under the signer's
 * company name and the packet-filter check, a shell script, as "sh". The agent is the faden-agent program; the
 * check starts here, by fixed paths and with an environment of its own: the script takes FADEN_PF_* variables in
 * its tests, and root's run of it takes none. Opened as an app, this does nothing.
 */
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc == 2 && strcmp(argv[1], "check-packet-filter") == 0) {
        /* darwin_service.Layout.pf_script: root's file in root's folder, as the script itself checks. */
        char *const args[] = {"sh", "/Library/Fadenstack/pf/check.sh", NULL};
        char *const environment[] = {"PATH=/usr/bin:/bin:/usr/sbin:/sbin", NULL};
        execve("/bin/sh", args, environment);
        return 126;
    }
    return 0;
}
