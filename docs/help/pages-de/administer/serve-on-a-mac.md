# Modelle auf einem Mac bereitstellen (experimentell)

!!! note "Experimentell"
    Das Bereitstellen auf einem Mac ist neu in dieser Version. Es funktioniert, aber rechnen Sie mit Änderungen. Melden Sie Probleme.

Ein Mac mit Apple-Silicon kann ein Modell allein bereitstellen: ein Mac, ein Modell zur Zeit, kein Cluster. Diese
Seite beschreibt die Einrichtung in der Konsole, was die Statuskarte des Macs zeigt, wie viel Speicher ein Modell
nutzen darf und was ein Mac nicht kann.

## Voraussetzungen

- Auf dem Mac ist der Fadenstack-Agent installiert, und er erscheint unter **KI-Infrastruktur → Maschinen**
  (siehe [Maschinen verbinden](../operate/machines.md)). Der Agent muss mindestens Version 0.3.0 haben.
- Er hat genug Speicher für das Modell. Ein Mac gibt der Engine des Modells etwa vier Fünftel seines Speichers
  (der Rest bleibt macOS), abzüglich einer Reserve: 3 GiB bei 36 GiB, 4 GiB bei 64 GiB, 6 GiB bei 128 GiB.
  Ein Mac braucht mindestens 24 GB Speicher, um ein Modell bereitzustellen.
- Läuft auch der Fadenstack-Server auf diesem Mac, erreicht ein Einbruch in den Server das Modell und umgekehrt.
  Läuft der Server auf einer zweiten Maschine, braucht jede Seite einen eigenen Einbruch.

## Den Mac einrichten

1. Öffnen Sie den Mac unter **KI-Infrastruktur → Maschinen**.
2. Wählen Sie **Modelle bereitstellen**. Dadurch entsteht eine Umgebung nur für diesen Mac, die sich
   öffnet. Wiederholen Sie den Schritt, öffnet sich dieselbe Umgebung. Sie können den Mac auch unter
   **KI-Infrastruktur → Cluster → Cluster erstellen** wählen: Der Assistent legt dieselbe Umgebung unter dem Namen
   an, den Sie ihr geben (siehe [Cluster](../operate/clusters.md#pick-a-mac)).
3. Stellen Sie ein Modell wie üblich bereit (siehe [Bereitstellungen](deployments.md)). Die erste Bereitstellung lädt
   die Laufzeit auf den Mac, was einige Minuten dauert.

Das Laden eines Modells dauert länger als der Start eines Containers: ein kleines Modell braucht ein bis zwei Minuten,
ein großes mehrere. Die Bereitstellung zeigt **Modell wird geladen**, bis sie bereit ist; wird ein Modell nicht
rechtzeitig bereit, gilt die Bereitstellung als fehlgeschlagen.

## Die Statuskarte des Macs

| Zeile | Bedeutung | Was zu tun ist |
|---|---|---|
| Native Laufzeit | Installiert und bereit, oder wird mit dem ersten Modell geladen. | Nichts. |
| Sandbox | An: Die Engine kann die eigenen Dateien des Agenten nicht lesen. | An lassen. Nur zum Testen ausschalten. |
| Anwendungs-Firewall | Wenn an, kann sie das Gateway am Erreichen des Modell-Ports hindern. | Unter Systemeinstellungen, Netzwerk, Firewall eingehende Verbindungen für `faden-agent` erlauben. |
| FileVault | Wenn an, wartet der Mac nach einem Stromausfall auf eine Anmeldung. | Mit `sudo fdesetup authrestart` neu starten, damit er unbeaufsichtigt zurückkommt, oder FileVault ausgeschaltet lassen. |

## Speicher {#memory-share}

Wählen Sie den Mac im Bereitstellungsdialog, zeigt er, was die GPU nutzen kann, was dem System bleibt, die Gewichte
des Modells, den Platz für Unterhaltungen und den Speicheranteil des Modells. Eine als *geschätzt* markierte Zahl
stammt aus dem Gesamtspeicher des Macs, bis die Laufzeit den echten Wert gemeldet hat.

Ein Modell, das mehr braucht, als der Mac geben kann, wird abgelehnt, mit dem nötigen und dem verfügbaren Speicher.
Ein kleinerer Kontext oder weniger parallele Unterhaltungen können es passend machen; der Dialog schlägt beides vor.

## Ein Mac mini als dedizierter Knoten {#a-mac-mini-as-a-dedicated-node}

Der Fadenstack-Server (Konsole, Gateway, Überwachung) läuft auf einer anderen Maschine. Der Mac tritt ihm über das
Netzwerk als Knoten bei, und das Gateway erreicht das Modell des Macs über dessen Adresse. Ein Mac mini oder ein Mac
Studio ist der typische Knoten: Er hat weder Akku noch Deckel und läuft nach der Einrichtung ohne Bildschirm.

Richten Sie den Mac einmal mit Bildschirm und Tastatur ein, verbinden Sie ihn mit dem Server, schalten Sie
„Entfernte Anmeldung“ ein (siehe unten), und danach kann er ohne Bildschirm laufen.

### Speicher

Ein Mac braucht mindestens 24 GB vereinheitlichten Speicher, um ein Modell bereitzustellen. Der Basis-Mac mini hat
16 GB und kann das nicht; die Konsole sagt dann, dass er mindestens 24 GB Speicher braucht. Wählen Sie beim Kauf 24 GB
oder mehr. Wie viel davon das Modell nutzen darf, steht oben unter [Speicher](#memory-share).

### FileVault und unbeaufsichtigte Neustarts {#filevault-and-unattended-restarts}

Ist FileVault an, bleibt ein Mac, der nach einem Stromausfall oder einem automatischen macOS-Update neu startet, am
Entsperrbildschirm stehen. Das Volume ist gesperrt, der Agent startet nicht, und die Maschine bleibt offline, bis
jemand sie entsperrt. Sie haben drei Möglichkeiten:

| Möglichkeit | Vorgehen | Nachteil |
|---|---|---|
| Per SSH entsperren | **Entfernte Anmeldung** einschalten (Systemeinstellungen, Allgemein, Teilen). Nach einem Neustart verbinden Sie sich über das Netzwerk und geben das Passwort ein; danach startet der Mac fertig. Macs mit Apple Silicon bieten dieses Entsperren ab macOS 26. Es setzt eine Netzwerkverbindung voraus. | Jemand muss das Passwort haben und erreichbar sein. Entsperrt wird mit Passwort: Schlüssel funktionieren in dieser Phase nicht. Tastatur und Bildschirm sind nicht nötig. |
| `sudo fdesetup authrestart` | Für Neustarts, die Sie selbst auslösen. Der Mac startet neu und überspringt die Entsperrung einmal. | Gilt nur für geplante Neustarts, nicht für Stromausfall oder Absturz. Der Schutz durch FileVault ist für diesen einen Neustart verringert. Es funktioniert nicht auf jedem Mac. |
| FileVault aus | Der Mac startet nach jedem Neustart direkt in den Agenten. | Das Volume ist nicht mit Ihrem Passwort verschlüsselt. Wer den Mac mitnimmt, kann es lesen, auch die Zugangsdaten des Agenten und die geladenen Modelle. Wählen Sie das nur, wenn der Diebstahl des Macs nicht zu Ihrem Bedrohungsmodell gehört. |

Fadenstack schaltet FileVault nie für Sie aus. `faden-agent status` gibt eine Zeile aus, wenn FileVault an und die
Entfernte Anmeldung aus ist, denn dann braucht ein Stromausfall jemanden am Mac. Eine kleine USV verkürzt die
Zeit, in der ein Stromausfall wirkt.

!!! note
    Eine automatische macOS-Installation kann den Mac neu starten. Ist FileVault an und können Sie nicht entsperren,
    schalten Sie **macOS-Updates installieren** unter Systemeinstellungen, Allgemein, Softwareupdate aus, oder
    installieren Sie Updates, wenn Sie den Mac entsperren können.

### Energieeinstellungen

Prüfen Sie diese Einstellungen in den Systemeinstellungen, bevor der Mac ohne Bildschirm läuft:

- **Energie, Hochfahren, wenn Strom angeschlossen wird: Immer.** In älteren macOS-Versionen heißt die Option
  **Nach einem Stromausfall automatisch neu starten**. Ohne sie bleibt ein Desktop-Mac nach einem Stromausfall aus.
- **Ruhezustand für Netzwerkzugriff beenden: an.**
- **Allgemein, Teilen, Entfernte Anmeldung: an**, solange Sie noch am Mac sind.
- **Softwareupdate, macOS-Updates installieren:** Entscheiden Sie das bewusst (siehe Hinweis oben).
- Ruhezustand bei Inaktivität: nichts zu tun. Solange er läuft, hält der Agent den Mac wach, und `faden-agent
  status` zeigt es an. Der Bildschirm darf weiterhin ausgehen.
- Der **Modus „Hohe Leistung“** (Energie, Energiemodus, am Netzteil) gibt es nur bei manchen Modellen, etwa einem
  Mac mini mit Pro-Chip. Die Lüfter laufen dann bei langer, hoher Last schneller und werden lauter. Fadenstack
  ändert ihn nicht; die Entscheidung liegt bei Ihnen.

### Der Modellspeicher

Modelle liegen auf der internen SSD des Macs, in `/var/db/fadenstack/agent/models`. Prüfen Sie zuerst den freien
Platz: Ein Basis-Mac mini hat eine SSD mit 256 GB, und ein großes Modell kann mehrere zehn GB belegen.

Ein Modell bleibt im Speicher, wenn seine Bereitstellung stoppt oder gelöscht wird. Um den Platz freizugeben, öffnen
Sie den Mac unter **KI-Infrastruktur → Maschinen**. **Modelle auf diesem Mac** listet die Modelle in seinem Speicher
mit ihrer Größe auf. Wählen Sie das Papierkorbsymbol neben einem Modell und dann **Löschen**. Der Mac löscht die
Dateien des Modells und jede gemeinsame Datei, die kein anderes Modell auf ihm nutzt. Braucht eine Bereitstellung das
Modell später, wird es erneut kopiert oder heruntergeladen.

Ein Modell, dessen Dateien eine Bereitstellung auf dem Mac nutzt, lässt sich nicht löschen: Stoppen Sie zuerst die
Bereitstellung. Lehnt der Mac ab, steht der Grund unter dem Modell. Zum Löschen brauchen Sie die Berechtigung
`system.node_commands` mit `manage`; die eingebaute Rolle `admin` hat sie. Ein Mac, dessen Agent älter als Fadenstack
0.7.5 ist, zeigt kein Papierkorbsymbol: Aktualisieren Sie zuerst seinen Agent.

Der Agent nutzt einen anderen Ordner, gesetzt mit `FADEN_NODE_AGENT_MODEL_STORE` in `/Library/Fadenstack/agent.env`,
nur, wenn es ein absoluter Pfad zu einem vorhandenen Ordner ist, der `_fadenagent` gehört und den Modus 0700 hat.
Ordner im Home-Ordner, auf geschützten Systempfaden, in den eigenen Ordnern des Agenten sowie symbolische Links
werden abgelehnt. Besteht ein Speicher die Prüfung nicht, wird er nicht benutzt: Der Start gibt eine Warnung aus, der
Agent nimmt die interne SSD, und Modelle im alten Speicher werden dort nicht gefunden.

macOS kann bei einem externen Laufwerk die Besitzer ignorieren, sodass jede Datei dem aktuellen Benutzer zu gehören
scheint. Dann wird der Speicher abgelehnt. Für eine externe SSD kann ein Administrator Folgendes tun, mit Sorgfalt,
denn es ändert, wie das ganze Laufwerk behandelt wird:

1. Formatieren Sie das Laufwerk als APFS, falls es das nicht ist. Das löscht es.
2. Wählen Sie das Laufwerk im Finder, dann **Ablage, Informationen**, öffnen Sie **Teilen & Zugriffsrechte** und
   achten Sie darauf, dass **Eigentümer auf diesem Volume ignorieren** nicht aktiviert ist.
3. Legen Sie im Terminal den Ordner an und übergeben Sie ihn dem Agenten:
   `sudo mkdir /Volumes/Models/faden && sudo chown _fadenagent /Volumes/Models/faden && sudo chmod 700 /Volumes/Models/faden`
   (mit dem Namen Ihres Volumes).
4. Tragen Sie den Pfad in `agent.env` als `FADEN_NODE_AGENT_MODEL_STORE` ein, starten Sie den Agenten mit `sudo
   faden-agent start` neu und lesen Sie, was er ausgibt.

Das ist nicht in jeder Konfiguration getestet. Prüfen Sie insbesondere nach einem Neustart, ob das Laufwerk
eingehängt ist, wenn der Agent startet; fehlt der Ordner, nimmt der Agent die interne SSD. Im Zweifel nutzen Sie
die interne SSD.

### Das Netzwerk

- Bevorzugen Sie **Ethernet**. Ein Mac im WLAN kann starten, bevor das Netzwerk bereit ist.
- Der Mac meldet dem Server seine Adresse, wenn der Agent startet, und die Adresse eines Modells steht fest, wenn es
  bereitgestellt wird. Richten Sie für den Mac eine **DHCP-Reservierung** im Router ein, damit sich die Adresse nicht
  ändert, oder legen Sie die Adresse mit `FADEN_NODE_AGENT_ADVERTISE_HOST` in `agent.env` selbst fest. Tun Sie das
  auch, wenn der Mac mehrere Netzwerke hat und der Server ihn über ein bestimmtes erreicht.
- Die **Firewall** von macOS kann den Server am Erreichen des Macs hindern. `faden-agent status` sagt es, wenn der
  Agent nicht erlaubt ist, und gibt den genauen Befehl aus, den ein Administrator einmal ausführt. Ein neuer Build des
  Agenten hat einen neuen Pfad und braucht den Befehl womöglich erneut.
- **Ports:** Erlauben Sie die Modell-Ports **8100-8999** vom Server aus und **9468** für Metriken. Metriken sind
  unverschlüsseltes HTTP; machen Sie 9468 daher nur aus dem Netz des Servers erreichbar. Ab Agent-Version 0.3.3 verlangt
  der Port das Token des Servers; davor antwortet er ohne Anmeldung, wie unter Linux.

Beispiel für einen Mac, den der Server unter `192.0.2.10` erreicht:

```
FADEN_NODE_AGENT_ADVERTISE_HOST=192.0.2.10
```

### Mehrere Macs

Ein Modell kann noch nicht mehrere Macs umfassen. Ein Modell läuft auf einem Mac. Für mehr Macs stellen Sie auf
jedem ein Modell bereit.

## Was ein Mac beantwortet

In der [Preview](../operate/preview.md) beantwortet ein Mac mit Apple Silicon nur Text und Bilder.

| Anfrage | Ergebnis |
|---|---|
| Text | Beantwortet |
| Bilder in einem der Formate unten, an ein Modell, das Bilder liest | Beantwortet |
| Bilder an ein Modell, das Bilder und Video als eine gemeinsame Eingabe nimmt | HTTP 400: „This model takes images and video as one combined input, which this engine does not accept. Send text only.“ Textanfragen funktionieren weiter. |
| JPEG 2000 (auch als PNG oder JPEG gekennzeichnet), Audio, Video sowie Embeddings von Audio, Video oder Bildern | HTTP 400: „This engine accepts text and images only.“ |
| Ein Speech-to-Text-Modell, etwa whisper | Es startet nicht: „This engine accepts text and images only; speech-to-text models are not served.“ |

Bildformate: AVIF, BLP, BMP, CUR, DCX, DDS, DIB, FITS, FLI, FTEX, GBR, GIF, ICO, IM, IMT, IPTC, JPEG, MCIDAS, MSP, PCD, PCX, PIXAR, PNG, PPM, PSD, QOI, SGI, SPIDER, SUN, TGA, TIFF, WEBP, XBM, XPM, XVTHUMB.

Die Mac-Engine der Preview wird auf einer Workstation gebaut, nicht in der CI, und hat keine Build-Provenienz.

Auf einem Mac kann ein Superuser das [Wasserzeichen](content-marking.md#the-runtime-decides) nicht für
eine einzelne Bereitstellung ausschalten. Ein Administrator kann für einen Provider weiterhin
[Antworten ohne Kennzeichnung erlauben](content-marking.md#models-that-cannot-mark-their-answers).

## Was ein Mac nicht kann

- Ein Modell zur Zeit, auf einem Mac. Löschen Sie die laufende Bereitstellung, bevor Sie ein anderes bereitstellen.
- Keine Skalierung, keine Kopien auf anderen Maschinen, kein Entleeren und kein Netzwerkplan: das sind Funktionen von Clustern.
- GPTQ-Modelle werden abgelehnt; AWQ- und MLX-Modelle funktionieren. Ein quantisierter KV-Cache, ein Limit für
  Denk-Tokens, Prefix-Caching und spekulatives Dekodieren werden nicht angeboten.
- Ein Mac führt keinen eigenen Code aus dem Repository eines Modells aus: **Eigenen Code des Modells ausführen**
  ist ausgeschaltet und gesperrt. Ein Modell, dessen Dateien Code mitbringen, wird beim Start abgelehnt und nicht erneut gestartet.
- Angeboten werden nur der Tool-Call-Parser `hermes` und der Reasoning-Parser `qwen3`. Weitere folgen nach ihrer Prüfung.
- Ein Mac kann nicht gleichzeitig Mitglied eines Clusters sein und allein bereitstellen.

??? info "Mehr zu Modellen, die Code mitbringen"
    Beim Start prüft der Agent den Modellordner und alle Unterordner. Er lehnt das Modell ab, wenn einer dieser
    Punkte zutrifft:

    - Eine Datei oder ein Link hat einen Namen, der auf `.py` oder `.pyc` endet.
    - Eine `*config.json` enthält irgendwo den Schlüssel `auto_map`.
    - Die `config.json` im Modellordner selbst hat auf ihrer obersten Ebene den Schlüssel `model_file`.
    - Eine `*config.json` enthält irgendwo einen der Schlüssel `model_type`, `speculators_model_type`,
      `chat_template_type` oder `tool_parser_type`, und sein Wert ist kein einfacher Name: nur Buchstaben,
      Ziffern, `_` und `-`.
    - Ein Link führt aus dem Modellspeicher des Agenten hinaus oder zu einem Ordner, oder sein Ziel lässt sich
      nicht finden.
    - Eine `*config.json` ist größer als 4 MiB, nicht lesbar oder kein gültiges JSON.

    Die Meldung nennt eine solche Datei. Sie beginnt mit „model files bring code“ oder „model files cannot be
    checked for code“.

## Wenn der Agent eine Bereitstellung stoppt {#when-the-agent-stops-a-deployment}

Der Agent stoppt die Bereitstellung, wenn seine Paketfilter-Regel nicht aktiv ist. Er stoppt sie auch, wenn ein
Programm unter seinem Konto auf einem Port lauscht oder sich nach außerhalb verbindet. Ebenso, wenn er die
Sockets eines Programms unter seinem Konto nicht lesen kann. Die Bereitstellung zeigt dann **Fehlgeschlagen**
und eine Meldung mit dem Grund. Bis Sie sie wieder starten, ist sie nicht veröffentlicht und erhält keinen
Verkehr. Bereitstellungen anderer Maschinen sind nicht betroffen.

| Sie sehen | Was Sie tun |
|---|---|
| Eine Meldung mit der PID eines Prozesses und dem Satz: „End that process before you start the deployment again.“ | Beenden Sie ihn, etwa mit `sudo kill <PID>`. Starten Sie dann die Bereitstellung wieder. |
| Dieselbe Meldung mit `faden-agent`, direkt nach erneutem Ausführen der Installationszeile | Der Agent hat den Beitrittsschritt beendet, also ist auch die Installation fehlgeschlagen. Stoppen Sie die Bereitstellungen, führen Sie die Installationszeile erneut aus und starten Sie sie dann wieder. |
| „The packet-filter rule for the Fadenstack service account on `<machine>` is not active: `<reason>`. The deployment stays stopped. Run `sudo faden-agent status` on that Mac. When it shows "Packet filter: active", start the deployment again.“ | Sie wird nicht automatisch neu gestartet. Siehe [Die Paketfilter-Regel](../operate/machines.md#the-packet-filter-rule). |
