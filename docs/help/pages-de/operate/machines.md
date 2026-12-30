# GPU-Maschinen {#gpu-machines}

Eine GPU-Maschine tritt Fadenstack bei, indem Sie einen Befehl auf ihr ausführen und sie in der Konsole genehmigen.
Danach verwalten Sie sie über die Konsole: ihre Hardware, ihre Logs, Wartung, Leeren und die Cluster, zu denen sie
gehört.

![KI-Infrastruktur → Maschinen: zwei Maschinen im Zustand healthy, gpu-01 und gpu-02, und oben „Maschine hinzufügen“](../images/operate/machines.png)

Die Konsole nennt sie **Maschinen**. Der Agent, die API und manche Meldungen sagen noch *node* bzw. *Knoten*; gemeint
ist dasselbe.

## Bevor Sie beginnen {#before-you-start}

- Sie sind in der Konsole als Administrator angemeldet.
- Die Maschine erfüllt die [Systemanforderungen](requirements.md#gpu-machines): Linux auf x86_64 mit einer
  NVIDIA-GPU oder eine NVIDIA DGX Spark, mit Docker oder Podman.
- Oder sie ist ein Mac mit Apple Silicon (M1 oder neuer) unter macOS 27 oder neuer (siehe [Ein Mac](#a-mac)).
- `nvidia-smi` gibt auf der Maschine Ihre Karte aus. Eine Maschine, die ihre GPU nicht sieht, tritt trotzdem bei,
  kann aber keinem Cluster hinzugefügt werden.
- Die Maschine erreicht den Server unter einer Adresse, die Sie kennen, z. B. `https://ai.example.internal`.

## Eine Maschine hinzufügen {#add-a-machine}

![Der Bereich „Maschine hinzufügen“: die zu kopierende Installationszeile, die Adressen des Servers zur Wahl, die Liste der Maschinen, die auf Genehmigung warten, und „Genehmigungsschritt überspringen“](../images/operate/add-machine-panel.png){ width="360" }

1. Öffnen Sie in der Konsole **KI-Infrastruktur → Maschinen** und wählen Sie **Maschine hinzufügen**.
2. Wenn der Bereich angibt, dass der Server mehr als eine Adresse hat, wählen Sie die, die die Maschine erreichen
   kann.
3. Wählen Sie **Befehl kopieren**.
4. Führen Sie den Befehl in einem Terminal auf der Maschine aus. Er installiert den Agent, zeigt einen kurzen Code an
   und wartet.
5. Suchen Sie zurück in der Konsole die wartende Maschine im Bereich unter **Wartet auf Genehmigung**. Die Seite
   **Maschinen** zeigt außerdem an, wie viele Maschinen warten, mit **Prüfen**.
6. Prüfen Sie, ob der Code mit dem auf der Maschine übereinstimmt, und wählen Sie **Genehmigen**. **Nicht diese**
   lehnt sie ab.

Die Maschine wird als **healthy** aufgeführt, und ihre Seite zeigt ihre GPUs. Als Nächstes: Nehmen Sie sie in einen
[Cluster](clusters.md) auf.

Um den Computer hinzuzufügen, auf dem der Server selbst läuft, führen Sie dort `faden deploy --local-node` aus (siehe
[Server und Modelle auf einer Maschine](installing.md#server-and-models-on-one-machine)). Die Installationszeile aus
**Maschine hinzufügen** wird dort abgelehnt, wenn der Agent eine Loopback-Adresse meldet, etwa 127.0.0.1 oder
localhost.

Ab 0.7.5 tritt eine Maschine unter einem Namen bei, der aus ihrer Maschinen-ID gebildet wird: `machine-` und zwölf
Zeichen unter Linux, `mac-` und zwölf Zeichen auf einem Mac, etwa `mac-3f9a2c1b7d04`. Der Name enthält nichts vom
Hostnamen der Maschine, der oft den Namen einer Person trägt. Ist in der Konfiguration des Agents eine Agent-ID
gesetzt, gilt diese. Eine Maschine, die vor 0.7.5 beigetreten ist, behält den Namen, unter dem sie beigetreten ist.

??? info "Mehr zu den Adressen des Servers"
    Jede Adresse ist mit ihrer Netzwerkschnittstelle aufgeführt; der Befehl ändert sich mit Ihrer Auswahl.

### Die Installationszeile {#the-install-line}

```bash
curl -fsSLO https://ai.example.internal/api/install/faden-agent.sh && sudo sh faden-agent.sh --join https://ai.example.internal
```

Das Installationsprogramm wird von Ihrem Server erzeugt: Es kennt bereits die Adresse des Servers und die
Agent-Version, die der Server erwartet. Es wird auf die Festplatte geschrieben, bevor es läuft, sodass Sie es vorher
lesen können. Es lädt den Agent herunter, installiert ihn und stellt eine Beitrittsanfrage. Wenn der Server eine
eigene Kopie der Agent-Builds bereithält, wird der Download gegen sie geprüft (siehe
[Maschinen ohne Internetzugang](#machines-without-internet-access)).

Mit `sudo` läuft der Systemdienst des Agents unter dem Konto, das die Zeile ausgeführt hat, oder als root, wenn die
Zeile in einer Root-Shell läuft. Der Agent nimmt dieses Konto in die Gruppe `docker` auf. Die Mitgliedschaft in
dieser Gruppe kommt Root-Rechten auf der Maschine gleich. Schützen Sie dieses Konto wie root.

Tritt eine Maschine erneut bei, enden die Zugangsdaten, die sie vorher hatte.

Solange der Server ein selbst erstelltes Zertifikat verwendet, ist die Zeile in der Konsole länger: Sie ruft zuerst
die Zertifizierungsstelle des Servers ab und prüft sie gegen einen Fingerabdruck, der in der Zeile steht, sodass
nichts als vertrauenswürdig gilt, was nicht von Ihrem Server stammt (siehe
[HTTPS und Vertrauen](https.md#the-machines)).

### Ohne sudo {#without-sudo}

Lassen Sie `sudo` in der Zeile weg. Unter Ihrem eigenen Benutzer ausgeführt, legt das Installationsprogramm den
Agent in `~/.local/bin` ab und betreibt ihn als systemd-Benutzerdienst. Nichts fragt nach einem Passwort. Ihr
Benutzer muss aber Docker (oder Podman) verwenden dürfen. Ist er dafür in der Gruppe `docker`, schützen Sie sein
Konto wie root.

Ein Benutzerdienst endet, wenn Sie sich abmelden, es sei denn, *linger* ist für Ihren Benutzer eingeschaltet. Das
Installationsprogramm schaltet es ein; wo die Maschine das nicht zulässt, meldet es das und nennt den Befehl, den ein
Administrator einmal ausführt:

```bash
sudo loginctl enable-linger <user>
```

Wenn Ihr Benutzer `sudo` ohne Passwort verwenden kann, Sie aber trotzdem einen Benutzerdienst möchten, ergänzen Sie
die Zeile um `--user`, weiterhin ohne `sudo`.

### Ein Mac {#a-mac}

!!! note "Vorschau"
    Ab Version 0.7.4 bietet der Server den Mac-Agent als [Preview](preview.md) an.

Ein Mac mit Apple Silicon unter macOS 27 oder neuer tritt mit derselben Zeile bei. Führen Sie sie im Terminal als
Benutzer aus, der `sudo` verwenden darf (ein Administrator). `sudo` fragt nach dessen Passwort. Ein Intel-Mac und
ältere macOS-Versionen werden abgelehnt, bevor etwas heruntergeladen wird. Ohne `sudo` bricht die Zeile ab und
verlangt es: Auf einem Mac läuft der Agent immer als Systemdienst.

Ein Mac tritt unter einem Namen bei, der aus seiner Maschinen-ID gebildet wird, nicht unter seinem Hostnamen, den
macOS meist aus dem Vornamen des Benutzers bildet. Ein Mac, der vor 0.7.5 beigetreten ist, behält den Namen, unter
dem er beigetreten ist, und die Konsole, die Protokolle und die Einträge im Audit-Log zeigen ihn. Seine Umgebung zum
Bereitstellen von Modellen heißt stattdessen nach der ID des Macs in Fadenstack, außer Sie geben ihr im Assistenten
unter „Cluster“ einen Namen (siehe [Modelle auf einem Mac bereitstellen](../administer/serve-on-a-mac.md)). Eine
Umgebung, die vor 0.7.5 angelegt wurde, behält ihren Namen und ihre Beschreibung, die den Hostnamen enthalten können.

Das Installationsprogramm legt für den Agent ein verborgenes Konto an, `_fadenagent`, das sich nicht anmelden kann
und kein Administrator ist. Nachdem Sie die Maschine genehmigt haben, läuft der Agent unter diesem Konto als
Systemdienst `com.fadenstack.agent`, ab dem Start des Macs und ohne dass jemand angemeldet ist. Seine Dateien:

| Was | Wo |
|---|---|
| Der Agent | `/Library/Fadenstack/agent/` und der Befehl `/usr/local/bin/faden-agent` |
| Sein Name und sein Symbol in den **Systemeinstellungen**, ab Agent-Version 0.3.3 | `/Library/Fadenstack/Fadenstack Agent.app` |
| Einstellungen | `/Library/Fadenstack/agent.env` |
| Seine Identität und sein Zustand, nur für den Agent lesbar | `/var/db/fadenstack/agent/` |
| Protokoll, vom System rotiert | `/var/log/fadenstack/agent.log` |

In den **Systemeinstellungen** unter **Allgemein** > **Anmeldeobjekte & Erweiterungen** stehen der Agent und seine
Paketfilter-Prüfung bei den Objekten, die im Hintergrund laufen dürfen. Ab Agent-Version 0.3.3 stehen beide dort als
**Fadenstack Agent**. Auf einem Mac, auf dem ein früherer Agent lief, kann der Eintrag des Agenten seinen früheren
Namen und sein Symbol behalten: **faden-agent**, ohne Entwickler. Lassen Sie den Eintrag des Agenten eingeschaltet.
Ist er aus, startet macOS den Agent nicht.

!!! warning "FileVault"
    Mit eingeschaltetem FileVault startet ein Mac, der unerwartet neu gestartet ist (etwa nach einem
    Stromausfall), den Agent erst, wenn jemand am Mac das Volume entsperrt. Bis dahin bleibt die Maschine offline.
    Für einen geplanten Neustart ohne dieses Problem verwenden Sie `sudo fdesetup authrestart`: Der Mac startet
    mit entsperrtem Volume bis zum Anmeldefenster neu, und der Agent startet, ohne dass sich jemand anmeldet.

Auf einem Mac brauchen alle Agent-Befehle, die den Dienst ändern, `sudo`: `sudo faden-agent status`,
`sudo faden-agent stop` und `sudo faden-agent uninstall`, das den Dienst, das Konto `_fadenagent`, den Zustand und
die Protokolle entfernt. Zum Aktualisieren führen Sie die Installationszeile erneut aus: Läuft der neue Agent nicht
stabil, kehrt der Mac zum vorherigen zurück.

!!! warning "Zuerst die Bereitstellungen stoppen"
    Bevor Sie die Installationszeile erneut ausführen oder `sudo faden-agent join` aufrufen, wählen Sie für jede
    Bereitstellung auf dem Mac **Stopp**. Starten Sie die Bereitstellungen wieder, sobald das erledigt ist.

    Beide richten den Paketfilter-Job des Agenten neu ein, während der Agent läuft (siehe
    [Die Paketfilter-Regel](#the-packet-filter-rule)). Prüft der Agent die Regel in diesem Moment, stoppt er jede
    Bereitstellung, auch auf einem Mac, der noch Mitglied des Servers ist. Unter Umständen muss der Mac bei der
    Installation erneut beitreten, während der Agent noch läuft, etwa weil der Server nicht erreichbar ist. Der Agent
    beendet dann den Beitrittsschritt, weil dieser sich unter dem Konto des Agenten mit dem Server verbindet. Die
    Installation schlägt fehl, und die Bereitstellungen werden gestoppt und zeigen **Fehlgeschlagen**. Auf dieselbe
    Weise kann der Agent auch die Prüfung beenden, ob der Mac noch Mitglied ist.

    Führen Sie auch keine eigenen Tools als `_fadenagent` aus, etwa mit `sudo -u`. Der Agent erkennt Tools,
    die auf einem Port lauschen (auch nur innerhalb des Macs) oder sich nach außerhalb verbinden. Ebenso erkennt er
    Tools mit Sockets, die er nicht lesen kann. Er beendet sie und stoppt die Bereitstellung.

#### Die Paketfilter-Regel {#the-packet-filter-rule}

Die Installation schaltet den Paketfilter des Macs ein, `pf`, und legt eine Regel für das Konto des Agenten an. Die
Programme des Agenten nehmen eingehende TCP-Verbindungen nur auf den Ports 8100 bis 8999 (Modellverkehr) und 9468
(Metriken) an. Verbinden dürfen sich nur der Host des Servers und Hosts, die Sie als Aufrufer hinzufügen. Anderer
eingehender TCP- und UDP-Verkehr von außerhalb des Macs an sie wird verworfen. Ausgehenden Verkehr filtert die Regel
nicht.

Die Regel hat einen eigenen Anker, `com.apple/280.Fadenstack`. Die Installation lässt `/etc/pf.conf` und Ihre
übrigen Regeln unverändert. Solange der Agent installiert ist, prüft ein Root-Job den Filter etwa alle 10 Sekunden
und protokolliert in `/var/log/fadenstack/pf.log`. Schaltet jemand den Filter aus,
etwa mit `sudo pfctl -d`, oder ändert die Regel, stellt der Job beides wieder her. Die Bereitstellung kann
vorher schon stoppen.

Solange die Regel nicht aktiv ist, stoppt der Agent die Bereitstellung und lehnt Starts ab. War die letzte Prüfung
des Jobs in Ordnung, liegt aber mehr als 30 Sekunden zurück, etwa auf einem ausgelasteten Mac, wartet der Agent bis
zu einer weiteren Minute auf die nächste, bevor er die Bereitstellung stoppt. Zum Prüfen der Regel führen Sie
`sudo faden-agent status` aus. Siehe
[Wenn der Agent eine Bereitstellung stoppt](../administer/serve-on-a-mac.md#when-the-agent-stops-a-deployment).

`sudo faden-agent uninstall` entfernt nur die eigenen Regeln und Tabellen des Agenten und beendet diesen Job. Der
Paketfilter ist dann wieder aus, sofern ihn nichts anderes eingeschaltet hält.

#### Wer ein Modell auf dem Mac erreicht {#who-can-reach-a-model-on-the-mac}

Ein anderer Host, etwa ein Gateway oder Prometheus, erreicht die Ports 8100 bis 8999 und 9468 nur, wenn Sie ihn als
Aufrufer hinzufügen. Damit kommt er nur durch den Paketfilter: Die Ports 8100 bis 8999 verlangen weiterhin gegenseitiges
TLS mit dem Client-Zertifikat des Servers. Port 9468 liefert nur zusammengefasste Metriken, ohne Prompt-Text. Ab
Agent-Version 0.3.3 verlangt er das Token dieser Installation, `FADEN_BACKEND_NATIVE_METRICS_TOKEN` in
`~/fadenstack/.env`. Der Prometheus des Servers legt es vor. Ein eigener Prometheus braucht es als Bearer-Token unter
`authorization`. Um Aufrufer hinzuzufügen, führen Sie auf dem Mac `sudo faden-agent join <server> --caller HOST` aus, mit einem `--caller`
pro Host. Jeder Beitritt ersetzt die Liste. Geben Sie also jedes Mal alle zusätzlichen Aufrufer an. Ein Beitritt ohne
`--caller` oder eine erneut ausgeführte Installationszeile entfernt alle zusätzlichen Aufrufer. Stoppen Sie vorher die
Bereitstellungen, wie die Warnung oben sagt.

Ab Agent-Version 0.3.3 nimmt die Engine Anfragen an das Modell nur über einen Unix-Socket an. Der Socket liegt in einem
Ordner, den nur das Konto des Agenten öffnen kann. Andere Konten auf diesem Mac, Container und Webseiten erreichen das
Modell darüber nicht. Die Engine öffnet außerdem TCP-Ports auf 127.0.0.1 für die internen Gloo-Gruppen von PyTorch. Über
diese Ports laufen keine Anfragen an das Modell. Ein Administrator des Macs kann weiterhin das Konto des Agenten annehmen
und das Modell direkt nutzen. Solche Anfragen umgehen die Anmeldung am Gateway, seine Richtlinien, Limits,
[Prüfungen zur KI-Kennzeichnung und Belege](../administer/content-marking.md) und fehlen im Anfrageprotokoll und in den
Zahlen unter **Nutzung**. Machen Sie nur die Personen zu Administratoren dieses Macs, die ihn verwalten.

Zu einem Mac mini als dauerhaft laufendem Knoten (FileVault, Energieeinstellungen, Netzwerk, Modellspeicher) siehe
[Modelle auf einem Mac bereitstellen](../administer/serve-on-a-mac.md#a-mac-mini-as-a-dedicated-node).

### Ohne jede Maschine zu genehmigen {#without-approving-each-machine}

Für Ansible, cloud-init, Image-Builds oder viele Maschinen auf einmal:

1. Wählen Sie in **Maschine hinzufügen** die Option **Genehmigungsschritt überspringen**.
2. Schreiben Sie bei Bedarf eine **Notiz** (für welche Maschine oder welches Rack), und wählen Sie
   **Token erstellen**.
3. Kopieren Sie den Befehl. Er enthält ein einmal verwendbares Token, das abläuft; es wird nur einmal angezeigt.

Eine Maschine, die ihn ausführt, tritt von selbst bei; es gibt nichts zu genehmigen.

### Maschinen ohne Internetzugang {#machines-without-internet-access}

Das Installationsprogramm versucht zuerst das veröffentlichte Release des Projekts und greift andernfalls auf die
eigene Kopie des Agents auf dem Server zurück. Der Server hat eine solche Kopie, wenn Sie die Builds in
`~/fadenstack/agent-binaries/` ablegen: `faden-agent-linux-x86_64` und `faden-agent-linux-aarch64`, für einen Mac
`faden-agent-macos-arm64`, mit ihren `.sha256`-Dateien, von der Release-Seite des Projekts. Ersetzen Sie sie nach
jedem Upgrade des Servers.

??? info "Wie das Installationsprogramm den Download gegen die Kopie des Servers prüft"
    Mit dieser Kopie wird jeder Download, aus welcher Quelle auch immer, gegen sie geprüft. Eine Kopie, die nicht
    der Build des Release des Servers ist, wird beiseitegelassen, wenn der Server den eigenen Digest des Release
    lesen kann: Die Maschinen bekommen dann das Release, geprüft gegen diesen Digest, und eine Maschine ohne
    Internetzugang kann nicht installieren. Ohne Kopie meldet das Installationsprogramm
    `this backend published no digest, so nothing was verified`, und eine Maschine ohne Internetzugang bricht mit
    `could not download the agent` ab.

## Was die Seite einer Maschine zeigt {#what-a-machines-page-shows}

Öffnen Sie **Maschinen** und wählen Sie eine Maschine aus.

![Die Seite einer Maschine: Status und Agent-Version, die Aktionen Wartung, Leeren und weitere, ihre Hardware und die darauf gefundenen vLLM-Container](../images/operate/machine.png)

| Teil | Was er zeigt |
|---|---|
| **Status** | **healthy**, **degraded**, **unhealthy** oder **offline**, mit Chips für **Wartung**, **Wird geleert** und **Agent *Version* verfügbar**, wenn der Server einen neueren Agent erwartet. Die Version des Agents selbst steht unter dem Namen. **Live** aktualisiert die Seite von selbst. |
| **Hardware** | Auslastung von **CPU**, **Speicher**, **Festplatte**, **GPU** und **Netzwerk**, die **GPU-Geräte** und **System** (Betriebssystem, Architektur, Docker, Netzwerkschnittstellen). |
| **Systemprotokolle** | Die letzten 15 Minuten der eigenen Logs der Maschine. **In Logs öffnen** öffnet die vollständige Seite **Logs** für diese Maschine. |
| **Bereitstellungen auf dieser Maschine** | Was ihre Cluster bereitstellen. |
| **vLLM auf dieser Maschine** | vLLM-Container, die Fadenstack nicht gestartet hat (siehe [Vorhandene vLLM-Server](existing-vllm.md)). |
| **Befehle** und **Zeitverlauf** | Worum der Server die Maschine gebeten hat und was daraufhin geschah. |
| **Rohinventar & Auslastung** | Alles, was der Agent meldet, als Daten. |

Und ihre Aktionen:

| Aktion | Was sie tut |
|---|---|
| **Wartung** / **Wartung beenden** | Markiert die Maschine zur Wartung (siehe unten) |
| **Leeren** / **Leeren beenden** | Zieht ihre Modellkopien auf die anderen Maschinen des Clusters um (siehe [Cluster](clusters.md#drain-a-machine)) |
| **Inventar aktualisieren** | Der Agent liest die Hardware erneut ein |
| **Diagnose** | Sammelt die Diagnoselogs des Agents und den Systemzustand |
| **Systemaktualisierungen** | Auf Linux-Maschinen: Sucht nach Paketen des Betriebssystems und Firmware-Updates, installiert sie und kann die Maschine neu starten |
| Enrollment token | Ein einmal verwendbares Token für diese Maschine |

### Systemaktualisierungen {#system-updates}

Führen Sie dies einmal auf jeder Linux-Maschine aus, deren Agent nicht als root läuft:

```bash
sudo faden-agent init
```

Damit bekommt das Konto des Agents `sudo`-Rechte für die Befehle, die Systemaktualisierungen verwendet, und für keine
anderen. Lief init mit einem früheren Agent, führen Sie es erneut aus. Wo
`sudo` ein Passwort verlangen würde, schlägt der Schritt fehl und nennt init.

apt stellt keine Rückfragen und behält geänderte Konfigurationsdateien. Ein apt-Upgrade dauert bis zu 30 Minuten.

Solange die Maschine Modelle bedient, werden das Installieren und **Jetzt neu starten** mit Begründung abgelehnt. **Nach Updates suchen** bleibt möglich.

| Wenn die Maschine | Was Sie tun |
|---|---|
| eine Modell-Runtime hat, die startet, läuft oder stoppt | Stoppen Sie die Runtime. Leeren zieht sie nicht um. |
| in einem Cluster ist, der nicht gestoppt ist | [Leeren Sie sie](clusters.md#drain-a-machine), bis keine Kopien übrig sind. |
| der Head eines Clusters ist | Stoppen Sie den Cluster. Der Head kann nicht geleert werden. |
| einen vLLM-Container hat, den Fadenstack routet | Beenden Sie das Routing. |

Die Maschine startet nur von selbst neu, wenn ihr Profil das erlaubt und sie meldet, dass ein Neustart nötig ist.
Das melden nur Debian und Ubuntu. Sonst meldet Systemaktualisierungen den nötigen Neustart und bietet **Jetzt neu starten** an.

### Maschinenprofile {#machine-profiles}

Ein Profil unter **Maschinenprofile** enthält nur Einstellungen für Systemaktualisierungen. Es bestimmt die
Paketverwaltung, ob ein Upgrade mit apt Pakete hinzufügen oder entfernen darf, Neustarts und Firmware-Updates. Jede
Änderung am Profil einer Maschine geht sofort an die Maschine. Die Seite der Maschine zeigt **Ausstehend**, bis die
Maschine sie bestätigt, dann **Übernommen**. Hat eine Maschine sie nicht bestätigt, bekommt sie sie erneut, wenn sie
sich verbindet.

## Wartung und Leeren {#maintenance-and-draining}

| | Was es tut | Wann Sie es verwenden |
|---|---|---|
| **Wartung** | Markiert eine Maschine zur Wartung: Es wird nichts Neues auf ihr platziert, sie kann keinem Cluster hinzugefügt werden, und was bereits auf ihr läuft, läuft weiter. | Während Sie an einer Maschine arbeiten. |
| **Leeren** | Räumt eine Maschine: Ihre Modellkopien ziehen auf die anderen Maschinen des Clusters um, jede beantwortet weiter Anfragen, bis ihr Ersatz läuft, und keine neuen Kopien landen auf ihr. Sie sehen vorher, welche Kopien umziehen können und welche nicht. | Bevor Sie eine Maschine neu starten, ihre Hardware ändern oder sie aus ihrem Cluster nehmen. Details: [Eine Maschine leeren](clusters.md#drain-a-machine). |

Beides gibt es auch in der Liste **Maschinen**, als Schaltflächen **Wartung aktivieren** und **Leeren** in der Zeile
der Maschine.

## Den Agent aktualisieren {#update-the-agent}

Wenn eine Maschine **Agent *Version* verfügbar** zeigt, führen Sie dieselbe Installationszeile erneut auf ihr aus,
auf dieselbe Weise wie beim ersten Mal (mit oder ohne `sudo`). Der Agent startet mit dem neuen Build neu; nichts muss
genehmigt werden, und die Modelle laufen weiter. Siehe [Upgrade](upgrading.md#update-the-machines-agents).

## Auf der Maschine selbst {#on-the-machine-itself}

`faden-agent` ohne Argumente bietet ein Menü an. Die Befehle:

| Befehl | Was er tut |
|---|---|
| `faden-agent status` | Ob der Dienst läuft |
| `faden-agent show` | Die verwendete Konfiguration, die Adresse des Servers und ob der Agent zu HTTPS gewechselt hat |
| `faden-agent configure --set KEY=VALUE` | Ändert eine Einstellung, z. B. `BACKEND_URL` oder `ADVERTISE_HOST` |
| `faden-agent stop` | Stoppt den Dienst und deaktiviert ihn; ein Benutzerdienst wird außerdem entfernt (`sudo` bei einem Systemdienst) |
| `faden-agent run` | Läuft im Vordergrund, damit Sie sehen, was schiefgeht |
| `faden-agent scan` | Listet die Modelle auf, die bereits im Modellspeicher der Maschine liegen |

| | Systemdienst | Benutzerdienst |
|---|---|---|
| Das eigene Log des Agents, im Systemjournal | `journalctl -u faden-agent` | `journalctl --user -u faden-agent` |
| Den Agent nach dem Ändern einer Einstellung neu starten | `sudo systemctl restart faden-agent` | `systemctl --user restart faden-agent` |

### Eine Maschine mit mehreren Netzwerken {#a-machine-with-several-networks}

Die Adresse, mit der eine Maschine aufgeführt ist, ist die, die sie dem Server und den anderen Maschinen zur
Verwendung mitteilt. Nennt sie eine Adresse, die diese nicht erreichen können (ein VPN, eine Container-Bridge),
setzen Sie die richtige und starten Sie den Agent neu:

```bash
faden-agent configure --set ADVERTISE_HOST=192.0.2.21
```

Das Netzwerk, in dem ein Cluster läuft, wählen Sie separat beim Anlegen des Clusters.

## Eine Maschine entfernen {#remove-a-machine}

1. Wenn die Maschine zu einem Cluster gehört, nehmen Sie sie zuerst heraus: Wählen Sie auf der Seite des Clusters
   die Maschine und **Aus Cluster entfernen** (siehe [Cluster](clusters.md#remove-a-machine-from-a-cluster)).
2. Stoppen Sie auf der Maschine den Agent: `sudo faden-agent stop` (oder `faden-agent stop` bei einem
   Benutzerdienst). Auf einem Mac stoppt `sudo faden-agent uninstall` ihn und entfernt ihn samt Konto, Zustand und
   Protokollen.
3. Prüfen Sie, dass nichts mehr läuft: `pgrep -af faden-agent` gibt nichts aus.
4. Wählen Sie in **Maschinen** in ihrer Zeile **Maschine löschen**, geben Sie zur Bestätigung ihren Namen ein und
   wählen Sie **Löschen**. Wurden Runtimes oder Provider auf ihr eingerichtet, können Sie diese mit löschen.

Das Löschen einer Maschine widerruft ihre Mitgliedschaft. Um sie zurückzuholen, führen Sie die Installationszeile
erneut auf ihr aus; sie stellt dann wie beim ersten Mal eine Beitrittsanfrage.

!!! warning
    Löschen Sie eine Maschine erst, wenn ihr Agent gestoppt ist. Eine Maschine, die gelöscht wird, während ihr Agent
    noch läuft, fragt immer wieder nach dem Beitritt.

## Wenn es nicht funktioniert {#when-it-does-not-work}

| Sie sehen | Was Sie tun |
|---|---|
| Das Installationsprogramm fragt nach einem `sudo`-Passwort, das Sie nicht haben | Lassen Sie `sudo` in der Zeile weg (siehe [Ohne sudo](#without-sudo)). |
| **`ERROR: this backend publishes no agent build for linux-…`** | Für diese Maschine gibt es keinen Agent-Build: Unter Linux läuft der Agent nur auf x86_64 und aarch64. |
| **`ERROR: the download does not match the expected digest.`** | Der Download ist nicht der Build, den der Server erwartet, meist weil die Kopie in `~/fadenstack/agent-binaries/` aus einem älteren Release stammt. Ersetzen Sie sie durch die Builds des aktuellen Releases. |
| **`ERROR: this backend publishes no agent build for darwin-arm64.`** | Dieser Server hält noch keinen Mac-Build des Agents bereit (siehe den Vorschau-Hinweis unter [Ein Mac](#a-mac)). |
| **`ERROR: this is an Intel Mac.`** oder **`… needs macOS 27 or newer.`** | Der Agent läuft nur auf Macs mit Apple Silicon unter macOS 27 oder neuer. |
| **`ERROR: on a Mac the agent installs as a system service. Run this with sudo`** | Führen Sie die Zeile so aus, wie die Konsole sie anzeigt, mit `sudo`, als Benutzer, der `sudo` verwenden darf. |
| **`… _fadenagent … Refusing to continue`** auf einem Mac | Es gibt ein Konto dieses Namens, das Fadenstack nicht angelegt hat oder das sich seitdem verändert hat. Es wurde nichts geändert; fragen Sie, wer den Mac verwaltet. |
| Die Maschine erscheint nie zur Genehmigung | Eine Anfrage läuft ab, wenn sie niemand rechtzeitig genehmigt; führen Sie die Zeile erneut aus, um einen neuen Code zu erhalten. Kann die Maschine den Server überhaupt nicht erreichen, meldet das Installationsprogramm `could not reach` mit der Adresse: Wählen Sie in **Maschine hinzufügen** eine andere Adresse. |
| Das Installationsprogramm bricht mit **`Enrollment refused (403): …`** oder nur mit einer 403 ab | Die Maschine meldet eine Loopback-Adresse, etwa 127.0.0.1 oder localhost. Ist es der Computer, auf dem der Server läuft, fügen Sie ihn mit `faden deploy --local-node` hinzu. |
| Die Maschine ist beigetreten, zeigt aber keine GPU | Der Treiber funktioniert in Ihrer Shell, aber nicht für den Dienst. Prüfen Sie, ob `nvidia-smi` in einem Standardpfad liegt und ob der Dienst den Agent ausführt, den Sie installiert haben: `sudo systemctl show faden-agent -p ExecStart` (oder `systemctl --user show faden-agent -p ExecStart`). |
| Systemaktualisierungen schlägt fehl und nennt `sudo faden-agent init` | Führen Sie es einmal auf dieser Maschine aus und versuchen Sie es erneut. Ein Update des Agents führt es nicht aus. |
| `sudo faden-agent init` lehnt wegen `/opt` ab | Ein anderer Benutzer als root darf `/opt` oder einen Ordner darüber ändern. Sorgen Sie dafür, dass nur root sie ändern darf, und führen Sie init erneut aus. |
| Die Maschine selbst lehnt das Update ab | Von ihr gestartete Modell-Container laufen noch, ihre Ray-Runtime läuft ohne bestätigtes Leeren, oder Docker antwortet nicht. Stoppen Sie die Container, leeren Sie die Maschine oder prüfen Sie Docker. |
| **Alles aktualisieren** hat keine Firmware installiert | Firmware ist nur dabei, wenn im Profil **Firmware-Updates (fwupd)** eingeschaltet und `fwupdmgr` installiert ist. **Firmware** beachtet diese Einstellung nicht. |

Mehr: [Fehlerbehebung](troubleshooting.md).
