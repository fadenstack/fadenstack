/**
 * Admin → Server certificate: the server's own certificate authority, for people to install on their devices.
 *
 * Shown only when the server serves HTTPS with a certificate its own (or an operator's private) authority
 * issued: /api/install/address then names the authority file's SHA-256. The file is public and holds no key
 * (/api/install/ca.crt). With a public issuer, or HTTPS off, there is nothing to install.
 *
 * The fingerprints shown are each certificate's, worked out here from the file, as devices show them. They
 * came over the same connection as the file, so the page says to compare them with the value read on the
 * server itself.
 */
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Card from "@mui/material/Card";
import CardContent from "@mui/material/CardContent";
import CircularProgress from "@mui/material/CircularProgress";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";

import DownloadIcon from "@mui/icons-material/Download";

import { nodesApi } from "~/api/nodes";

import {
  CA_DOWNLOAD_URL,
  CERT_COMMANDS,
  fingerprintSha256,
  pemCertificates,
} from "./serverCertificateCommands";

type Os = "windows" | "macos" | "linux" | "android" | "ios";
const OSES: Os[] = ["windows", "macos", "linux", "android", "ios"];

/** Each system's steps (i18n keys under server_certificate.steps.<os>) and the commands that go with them. */
const STEPS: Record<Os, { keys: string[]; commands: { labelKey: string; command: string }[] }> = {
  windows: {
    keys: ["1", "2", "3"],
    commands: [{ labelKey: "server_certificate.terminal_admin", command: CERT_COMMANDS.windows }],
  },
  macos: {
    keys: ["1", "2"],
    commands: [{ labelKey: "server_certificate.terminal", command: CERT_COMMANDS.macos }],
  },
  linux: {
    keys: ["3"],
    commands: [
      { labelKey: "server_certificate.steps.linux.1", command: CERT_COMMANDS.debian },
      { labelKey: "server_certificate.steps.linux.2", command: CERT_COMMANDS.fedora },
    ],
  },
  android: { keys: ["1", "2", "3"], commands: [] },
  ios: { keys: ["1", "2", "3"], commands: [] },
};

function Command({ command }: { command: string }) {
  return (
    <Box
      component="code"
      sx={{
        display: "block",
        p: 1,
        // 6 px inside the 12 px card: half the theme radius.
        borderRadius: 0.5,
        bgcolor: "action.hover",
        fontFamily: "monospace",
        fontSize: 13,
        overflowX: "auto",
        whiteSpace: "pre",
      }}
    >
      {command}
    </Box>
  );
}

export default function ServerCertificatePage() {
  const { t } = useTranslation();
  const [sha256, setSha256] = useState<string | null | undefined>(undefined);
  const [failed, setFailed] = useState(false);
  const [os, setOs] = useState<Os>("windows");
  const [fingerprints, setFingerprints] = useState<string[]>([]);

  useEffect(() => {
    let live = true;
    nodesApi
      .installAddress()
      .then((address) => {
        if (!live) return;
        setSha256(address?.ca_sha256 ?? null);
        if (address?.ca_sha256) {
          fetch(CA_DOWNLOAD_URL)
            .then((response) => (response.ok ? response.text() : ""))
            .then((pem) => Promise.all(pemCertificates(pem).map(fingerprintSha256)))
            .then((found) => {
              if (live) setFingerprints(found);
            })
            .catch(() => undefined);
        }
      })
      .catch(() => {
        if (live) setFailed(true);
      });
    return () => {
      live = false;
    };
  }, []);

  const steps = STEPS[os];
  return (
    <Stack spacing={2} sx={{ maxWidth: 900 }}>
      <Typography variant="body1">{t("server_certificate.intro")}</Typography>
      {failed && <Alert severity="error">{t("server_certificate.failed")}</Alert>}
      {!failed && sha256 === undefined && <CircularProgress size={24} aria-label={t("common.loading")} />}
      {!failed && sha256 === null && <Alert severity="info">{t("server_certificate.none")}</Alert>}
      {!failed && sha256 && (
        <>
          <Card variant="outlined">
            <CardContent>
              <Stack spacing={1.5}>
                <Box>
                  <Button variant="contained" startIcon={<DownloadIcon />} href={CA_DOWNLOAD_URL} download="ca.crt">
                    {t("server_certificate.download")}
                  </Button>
                </Box>
                <Typography variant="body2" color="text.secondary">
                  {t("server_certificate.public_only")}
                </Typography>
                {fingerprints.length > 0 && (
                  <>
                    <Typography variant="subtitle2">{t("server_certificate.fingerprint")}</Typography>
                    {fingerprints.map((fingerprint) => (
                      <Command key={fingerprint} command={fingerprint} />
                    ))}
                    <Typography variant="body2">{t("server_certificate.compare")}</Typography>
                    <Command command={CERT_COMMANDS.fingerprintOnServer} />
                  </>
                )}
              </Stack>
            </CardContent>
          </Card>
          <Card variant="outlined">
            <CardContent>
              <Typography variant="h6" component="h2" gutterBottom>
                {t("server_certificate.steps_title")}
              </Typography>
              <Tabs
                value={os}
                onChange={(_e, value: Os) => setOs(value)}
                variant="scrollable"
                aria-label={t("server_certificate.steps_title")}
              >
                {OSES.map((name) => (
                  <Tab key={name} value={name} label={t(`server_certificate.os.${name}`)} />
                ))}
              </Tabs>
              <Stack spacing={1.5} sx={{ mt: 2 }}>
                {os === "linux" &&
                  steps.commands.map(({ labelKey, command }) => (
                    <Box key={command}>
                      <Typography variant="body2" gutterBottom>
                        {t(labelKey)}
                      </Typography>
                      <Command command={command} />
                    </Box>
                  ))}
                <Box component="ol" sx={{ m: 0, pl: 3 }}>
                  {steps.keys.map((key) => (
                    <Typography component="li" variant="body2" key={key} sx={{ mb: 0.5 }}>
                      {t(`server_certificate.steps.${os}.${key}`)}
                    </Typography>
                  ))}
                </Box>
                {os !== "linux" &&
                  steps.commands.map(({ labelKey, command }) => (
                    <Box key={command}>
                      <Typography variant="body2" gutterBottom>
                        {t(labelKey)}
                      </Typography>
                      <Command command={command} />
                    </Box>
                  ))}
              </Stack>
            </CardContent>
          </Card>
        </>
      )}
    </Stack>
  );
}
