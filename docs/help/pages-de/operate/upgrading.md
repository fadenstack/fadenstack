# Upgrade {#upgrading}

So bringen Sie den Server auf ein neues Release, danach die Agenten auf den GPU-Maschinen, und so stellen Sie
einen Cluster auf eine neuere Runtime um. Jeder dieser Schritte ist eigenständig und wird von Ihnen gestartet;
nichts aktualisiert sich von selbst.

| Was | Wie | Was es unterbricht |
|---|---|---|
| Der Server | `faden upgrade` | Die Konsole und das Gateway, für die Minuten, in denen die Dienste neu starten. Die Modelle laufen weiter |
| Der Agent einer Maschine | Die Installationszeile auf der Maschine erneut ausführen | Nichts: Der Agent startet neu, die Modelle laufen weiter |
| Die Runtime eines Clusters | **Laufzeit** auf der Seite des Clusters | Jedes Modell auf diesem Cluster, solange es neu lädt |

## Wie Sie von einem neuen Release erfahren {#how-you-hear-about-a-new-release}

Einmal am Tag liest der Server die öffentliche Liste der Fadenstack-Releases,
`https://fadenstack.com/updates/v1/index.json`. Über Ihren Server wird dabei nichts gesendet: Die Liste wird wie
jede Datei abgerufen und auf dem Server verglichen. Ist ein neueres Release erschienen, sehen es die
Administratoren:

| Wo | Was |
|---|---|
| **Updates** in der Konsole | Das Release, mit dem dieser Server läuft, das neueste und was es behebt, die Befehle für diese Installation und was jeder Teil ausführt: die Dienste, der Agent jeder Maschine, die Runtime jedes Clusters |
| **Handlungsbedarf** im Dashboard | Ein Eintrag für jedes neuere Release; ein Release, das Sicherheitsprobleme behebt, als Warnung |
| Ein Hinweisbalken auf den Seiten der Konsole | Für ein Release, das Sicherheitsprobleme behebt, und wenn das Release dieses Servers keine Korrekturen mehr bekommt |
| E-Mail | Eine Nachricht an die Administratoren für ein Release, das Sicherheitsprobleme behebt, wenn E-Mail eingerichtet ist |
| Der Befehl `faden` | Eine Zeile nach einem Befehl, höchstens einmal am Tag: `Fadenstack <new> is available` |

Nichts wird von selbst installiert: Sie führen die Befehle aus, wie unten beschrieben.

Dieselbe tägliche Prüfung liest auf dieselbe Weise auch die Liste der Fadenstack-Apps (Desktop-Agent,
Office-Add-ins, Nextcloud-App und Chrome-Erweiterung): siehe [Fadenstack-Apps](apps.md).

![Der Hinweisbalken auf den Seiten der Konsole: Eine neuere Version behebt Sicherheitsprobleme, mit Zu den Updates](../images/operate/update-banner.png)

### Wenn ein Release erschienen ist {#when-a-release-is-out}

1. Ein Hinweisbalken auf den Seiten der Konsole oder ein Eintrag unter **Handlungsbedarf** im Dashboard meldet,
   dass ein Release erschienen ist. Wählen Sie **Zu den Updates** oder den Eintrag.

    ![Handlungsbedarf im Dashboard mit dem Eintrag Sicherheitsupdate: Fadenstack 0.4.2](../images/operate/update-attention.png)

2. **Updates** zeigt das Release, mit dem dieser Server läuft, das neueste, wie dringend es ist (**Update
   verfügbar**, **Sicherheitsupdate**, **Kritisches Update**) und was es behebt. **Versionshinweise** öffnet das
   Release auf [fadenstack.com/releases](https://fadenstack.com/releases/).

    ![Die Seite Updates: Dieser Server läuft mit 0.4.1, 0.4.2 ist ein Sicherheitsupdate, die Befehle zum Aktualisieren und die neueren Versionen](../images/operate/updates.png)

3. Kopieren Sie unter **So aktualisieren Sie** die Befehle und führen Sie sie auf dem Server aus, wie unter
   [Den Server aktualisieren](#upgrade-the-server) beschrieben. Sie passen dazu, wie `faden` auf diesem Server
   installiert wurde, und nennen das genaue Release, wenn sich eines nicht überspringen lässt.

    ![So aktualisieren Sie: pipx upgrade fadenstack, faden upgrade --dry-run, faden upgrade -y](../images/operate/updates-commands.png)

4. Ist das Upgrade fertig, zeigt **Updates** **Aktuell**. Bringt das Release einen neueren Agenten für die
   GPU-Maschinen, sagt **Updates** das, und die Maschinen zeigen **Agent *Version* verfügbar**: siehe
   [Die Agenten der Maschinen aktualisieren](#update-the-machines-agents).

Einen Hinweisbalken für ein Sicherheitsupdate können Sie bis zum nächsten Release ausblenden (**Bis zur nächsten
Version ausblenden**, in diesem Browser). Einen Hinweisbalken für ein kritisches Update oder für ein Release, das
keine Korrekturen mehr bekommt, nicht.

In der Kommandozeile meldet `faden` dasselbe nach einem Befehl, höchstens einmal am Tag:

```text
$ faden status
...
Fadenstack 0.4.2 is available (you have 0.4.1) -- it fixes security problems.
Upgrade: pipx upgrade fadenstack, then faden upgrade
```

??? info "Bestandteile dieser Installation"
    Unter den Releases listet **Updates** auf, was jeder Bestandteil ausführt und was dieses Release erwartet: jeder
    Dienst, der Agent jeder Maschine, die Runtime jedes Clusters und das Release, das das Kommandozeilenwerkzeug
    zuletzt installiert hat.

    | Status | Bedeutung |
    |---|---|
    | **Aktuell** | Er führt aus, was dieses Release erwartet |
    | **Update verfügbar** | Ein neuerer liegt bereit: der Agent einer Maschine oder die Runtime eines Clusters (siehe unten) |
    | **Andere Version** | Ein Dienst läuft mit einem anderen Release als die übrigen. Führen Sie `faden upgrade` erneut aus |
    | **Unbekannt** | Er sagt nicht, mit welchem Release er läuft: ein Dienst, der auf diesem Server aus dem Quellcode gebaut wurde, oder eine Maschine, die sich nie gemeldet hat |
    | **Gestoppt** | Der Dienst läuft nicht |

??? info "Mehr zur Update-Prüfung"
    - **Jetzt prüfen** auf **Updates** liest die Liste sofort; die tägliche Prüfung braucht niemanden.
    - `faden deploy` fragt, ob geprüft werden soll; `--update-check` oder `--no-update-check` beantwortet die
      Frage ohne Rückfrage. Später ändern Sie das in der Konsole unter **Einstellungen**, **Updates** (**Check for
      new releases**) und für die Kommandozeile mit `update_check: false` in `faden.yaml` oder
      `FADEN_NO_UPDATE_CHECK=1`.
    - **Release channel** `preview` meldet auch Release-Kandidaten, um ein Release vor seinem Erscheinen zu
      testen.
    - Die Liste ist signiert. Der Server und `faden` nehmen nur eine vom Fadenstack-Projekt signierte Liste an und
      nie eine ältere als die, die sie schon haben. Eine veränderte Liste kann also weder ein Release verbergen
      noch eines erfinden.
    - `faden version` und `faden doctor` prüfen sofort und sagen, wie Sie aktualisieren.
    - Manche Releases lassen sich nicht überspringen. **Updates** und `faden version` nennen dann die Releases,
      die nacheinander zu installieren sind, und `faden upgrade` lehnt es ab, eines zu überspringen.
    - In einer Kommandozeile, die kein Terminal ist (Skripte, der Zeitgeber der Sicherung), sagt `faden` nichts.

### Ein Server ohne Internetzugang {#a-server-without-internet-access}

- **Hinter einem Proxy:** Tragen Sie unter **Einstellungen**, **Updates** den **Proxy for the release list** ein.
- **Mit einem eigenen Webserver:** Kopieren Sie `index.json` und `index.json.sig` von
  `https://fadenstack.com/updates/v1/` unverändert dorthin und tragen Sie die Adresse der Kopie als **Release list
  address** ein.
- **Mit keinem von beiden:** Laden Sie die beiden Dateien auf einem anderen Rechner herunter und laden Sie sie
  unter **Updates** bei **Kein Internet auf diesem Server?** hoch.

Oder schalten Sie die Prüfung aus: **Updates** zeigt weiterhin, was jeder Teil der Installation ausführt.

## Bevor Sie beginnen {#before-you-start}

- **Freier Speicherplatz.** Die neuen Images brauchen einige GB, ein neues Runtime-Image bis zu etwa 15 GB pro
  Maschinenart, und die Sicherung, die das Upgrade anlegt, braucht Platz für die Datenbanken. Prüfen Sie das mit
  `df -h`.
- **Wissen, für welche Installation das Werkzeug eingerichtet ist:** `faden config show` nennt sie
  (`install_dir`).
- **Einen Zeitpunkt wählen.** Während die Dienste neu starten, sehen die Benutzer eine Wartungsseite.

## Den Server aktualisieren {#upgrade-the-server}

1. Aktualisieren Sie das Kommandozeilenwerkzeug. Es bringt das Release mit:

    ```bash
    pipx upgrade fadenstack        # oder: uv tool upgrade fadenstack
    ```

    **Updates** in der Konsole zeigt diesen Befehl passend dazu, wie das Werkzeug auf diesem Server installiert
    wurde, und die genaue Version, wenn sich ein Release nicht überspringen lässt.

2. Sehen Sie sich an, was das Upgrade tun würde:

    ```bash
    faden upgrade --dry-run
    ```

    Es nennt das Release, auf das es wechselt (`Release: <current> -> <new> (pull published images)`), und führt die
    Schlüsselprüfung aus, mit der das Upgrade beginnt (unten): Dafür holt es die Images von Backend, Gateway und MCP
    des neuen Release und ändert sonst nichts. Öffnet ein Schlüssel nicht, was er versiegelt hat, endet es mit
    Exit-Code 1.

3. Führen Sie es aus:

    ```bash
    faden upgrade -y
    ```

4. Prüfen Sie das Ergebnis (siehe unten).

??? info "Was das Upgrade tut, der Reihe nach"
    1. prüft Docker und stellt sicher, dass kein Container, den es gleich ersetzt, von etwas anderem angelegt
       wurde;
    2. prüft die Schlüssel, bevor sich etwas ändert (`--skip-doctor` überspringt das nicht): Die Images von Backend,
       Gateway und MCP des neuen Release (heruntergeladen, wenn sie nicht auf dem Server liegen; ein
       fehlgeschlagener Download hält das Upgrade an) öffnen die gespeicherten Daten mit den Schlüsseln der `.env`,
       jedes in einem eigenen Container, der nur liest: Keine Migration läuft, kein Dienst startet. Eine Tabelle,
       die die Datenbank noch nicht hat, gilt als nicht geprüft. Öffnet ein Schlüssel nicht, was er versiegelt hat,
       hält das Upgrade hier an, mit Dienst, Schlüssel, Spalte und Anzahl der Werte, und nichts hat sich geändert
       (siehe die Tabelle am Ende). Eine Prüfung, die nicht laufen kann, hält es ebenso an: PostgreSQL startet
       nicht, ein Dienst gibt keine Antwort oder braucht zu lange, oder seine Einstellungen lassen sich nicht
       lesen. Einen Schalter, der das überspringt, gibt es nicht. Eine Installation aus einem Quellcode-Checkout nimmt die zuletzt gebauten
       Images, die die Prüfung vielleicht noch nicht haben;
    3. legt den Sicherungsschlüssel an, wenn die Installation keinen hat, damit die Sicherung verschlüsselt ist
       (siehe [Verschlüsselte Sicherungen](backups.md#encrypted-backups));
    4. sichert jede Datenbank, die `.env` und das Zertifikatsmaterial nach `~/fadenstack/backups/<time>/` und
       bricht ab, bevor es etwas ändert, wenn sich nichts sichern ließ oder eine Datenbank sich nicht dumpen ließ;
    5. ersetzt die Dateien der Installation durch die des neuen Release. In der `.env` ergänzt es nur die
       Einstellungen, die das Release neu einführt. Jeder Wert, den Sie gesetzt haben, bleibt erhalten, außer der
       Bemessung der Dienste: Sie wird wie bei `faden tune` neu für den Host berechnet. Fehlt ein Schlüssel, der
       gespeicherte Daten versiegelt, hält das Upgrade vor Schritt 1 an und ändert nichts (siehe
       [Wenn es nicht funktioniert](#when-it-does-not-work)). Es gibt zwei Ausnahmen, beide nur, solange das
       [Schlüsselverzeichnis](backups.md#the-key-record) den Schlüssel nicht führt. Mit
       `FADEN_ALLOW_PUBLISHED_KEYS=true` trägt es den veröffentlichten Wert ein, außer beim Chat-Schlüssel. Ist MCP
       ausgeschaltet, erhält ein fehlender `FADEN_MCP_ENCRYPTION_KEY` einen neuen Zufallswert. Haben Sie MCP früher
       genutzt, tragen Sie vorher den alten Wert wieder ein. Führt das Schlüsselverzeichnis den Schlüssel, hält das
       Upgrade stattdessen nach Schritt 2 an, und nichts hat sich geändert;
    6. lädt die Images des neuen Release herunter;
    7. kopiert hinter der Wartungsseite zuerst die Chat-Anhänge, die eine Installation aus der Zeit vor Release
       0.4.4 im Gateway-Container hält, in ihr Volume und vergleicht jede Datei anhand ihres SHA-256-Hashs. Lässt
       sich eine Datei nicht kopieren oder stimmt sie nicht überein, hält das Upgrade hier an, bevor etwas ersetzt
       wird: Die alten Dienste laufen weiter, und die Dateien bleiben unberührt (siehe die Tabelle am Ende). Ist
       `FADEN_DATA_DIR` gesetzt, kopiert es ebenso die Dateien der Chat- und Wissens-Volumes in die Datenordner und
       prüft sie (siehe [Wo die Firmendaten liegen](installing.md#where-the-company-data-is-kept));
    8. startet die Dienste neu; hier laufen die Datenbankmigrationen, und die beiden
       Postgres-Anmeldungen mit festen Passwörtern, die frühere Releases angelegt haben (`llm_user`,
       `faden_backend`, von nichts genutzt), werden abgeschaltet. Vor Release 0.7.1 hat Langfuse seine Benutzer,
       Projekte, API-Schlüssel und Prompts in der eigenen Datenbank des Servers, `postgres`, abgelegt, die eine
       Sicherung auslässt: Das Upgrade verschiebt sie einmalig in eine eigene Datenbank `langfuse`, während
       Langfuse angehalten ist, und vergleicht die Zeilen jeder Tabelle, sodass Sicherungen sie von da an
       enthalten. Ihre alte Kopie bleibt für den Weg zurück in `postgres`. Lässt sich die Verschiebung nicht
       ausführen, bleibt Langfuse, wo es war, und das Upgrade meldet das;
    9. wartet, bis die Konsolen-API antwortet (bis zu 120 s), und führt die Schlüsselprüfung erneut aus: Backend, Gateway
       und MCP-Dienst (wenn eingeschaltet) lesen je einen gespeicherten Wert jeder Spalte, die mit ihren Schlüsseln
       versiegelt ist, und zeigen keinen. Dann schreibt es das Schlüsselverzeichnis (siehe
       [Das Schlüsselverzeichnis](backups.md#the-key-record)) und hebt die Wartungsseite auf. Startet ein Dienst
       nicht, ist das Backend nicht innerhalb von 120 s gesund oder öffnet ein Schlüssel nicht, was er versiegelt hat,
       schlägt das Upgrade mit Exit-Code 1 fehl und nennt die Schritte zurück (siehe [Zurückgehen](#going-back)). Die
       Wartungsseite wird trotzdem aufgehoben;
    10. holt die Runtime-Images, die das neue Release nennt. Nur was sich geändert hat, wird heruntergeladen. Ein
       fehlgeschlagener Download hält nichts auf: Wiederholen Sie ihn mit `faden runtime-images`.

| Option | Was sie tut |
|---|---|
| `--dry-run` | Zeigen, was passieren würde, und die Schlüsselprüfung ausführen, die die Images des neuen Release herunterlädt; sonst nichts ändern |
| `-y` | Vor dem Start nicht nachfragen |
| `--backup-dir PATH` | Die Sicherung vor dem Upgrade woanders ablegen |
| `--no-backup` | Die Sicherung überspringen. Nur, wenn Sie eine aktuelle haben. Der Sicherungsschlüssel wird trotzdem angelegt |
| `--runtime-images ARCHS` | Welche Runtime-Images geholt werden: `all`, `none`, `x86_64`, `aarch64`. Bleibt gespeichert |

Ergänzen Sie für ein Mac-Cluster `darwin-arm64` in der Auswahl des Servers, z. B. mit
`--runtime-images all,darwin-arm64`, denn `all` wählt nur die Linux-Images aus.

!!! note "Der Chat prüft seit Release 0.4.2 die Rollen"
    Bisher konnte jedes aktive Konto chatten. Jetzt chattet, wer `default_user` hat oder eine Rolle mit den
    Berechtigungen `chat.*`. Nach dem Upgrade chattet ein Konto, dem Sie nur andere Rollen gegeben haben, etwa
    `operator` oder `viewer`, nicht mehr: Kreuzen Sie dafür zusätzlich `default_user` an (siehe
    [Benutzer](../administer/users.md)).

!!! note "Logs werden ab 0.7.5 7 Tage aufbewahrt"
    Loki, das die Logs aufbewahrt, die Sie in Grafana lesen, löscht Logzeilen, die älter als 7 Tage sind. Vor 0.7.5
    hat es nichts gelöscht. Nach dem Upgrade auf 0.7.5 entfernt es die älteren Logs innerhalb weniger Stunden. Sie
    sind dann endgültig weg, denn weder eine normale Sicherung noch die Sicherung des Upgrades enthält Logs. Um sie
    länger aufzubewahren, tragen Sie vor dem Upgrade `FADEN_LOG_RETENTION_DAYS=90` (oder die Tage, die Sie brauchen)
    in die `.env` ein; `faden upgrade` behält den Wert. Exportieren Sie vorher, was Sie brauchen. Siehe
    [Aufbewahrung der Logs](installing.md#log-retention).

!!! warning
    Ein Upgrade geht nur vorwärts: Die Datenbanken werden auf das neue Release migriert. Das Werkzeug weigert
    sich, eine Installation auf ein älteres Release zu bringen, und zum vorherigen Release zurückzugehen ist noch
    nicht möglich (siehe [Zurückgehen](#going-back)).

Änderungen, die Sie an den Dateien der Installation selbst vorgenommen haben, z. B. an `nginx/nginx.conf`, werden
ersetzt. Halten Sie Ihre Änderungen in der `.env`.

### Was die Benutzer währenddessen sehen {#what-people-see-meanwhile}

![Die Wartungsseite: Fadenstack wird aktualisiert und lädt sich von selbst neu, sobald es wieder da ist](../images/operate/maintenance-page.png)

| Wer | Was er sieht, während die Dienste neu starten |
|---|---|
| Personen in der Konsole | Jede Seite der Konsole zeigt „Fadenstack wird aktualisiert“ und lädt sich selbst wieder in die Konsole, sobald sie zurück ist. |
| Skripte und SDKs | Die API (`/api`) und das Gateway (`/v1`) antworten mit `503` und `Retry-After: 30`, sodass Skripte und SDKs warten und es erneut versuchen können. |
| Eine offen gelassene Konsolenseite | Sie bemerkt die neue Version und bietet **Neu laden** an; eine Seite mit eingegebenem, aber nicht gesendetem Text wird nie von selbst neu geladen. |

Die Modelle auf den Clustern laufen die ganze Zeit weiter: Ein Cluster läuft auf seinen Maschinen, nicht auf dem
Server.

### Wartung von Hand {#maintenance-by-hand}

Dieselbe Wartungsseite können Sie für Ihre eigenen Arbeiten einschalten. Die Dienste laufen weiter; nur der
Eingang ändert sich.

```bash
faden maintenance on -m "Back at 15:00"   # der Hinweis erscheint auf der Seite
faden maintenance status
faden maintenance off
```

Ein Upgrade lässt eine Wartung, die Sie von Hand eingeschaltet haben, eingeschaltet.

### Prüfen {#check-it}

```bash
faden status                                           # alle Dienste laufen; gesund, wo es eine Prüfung gibt
curl --cacert ~/fadenstack/tls/ca.crt https://ai.example.internal/api/health   # 200
```

Melden Sie sich dann an der Konsole an. Maschinen und Cluster sind wie zuvor.

### Datenbank-Image seit dem 8. Dezember 2026 heruntergeladen {#servers-installed-since-8-december-2026}

Dieser Schritt betrifft einen Server, der das Datenbank-Image am 8. Dezember 2026 um 10:10 UTC oder später
heruntergeladen hat, mit 0.7.2 oder älter. Dieser Build ist neuer als der in 0.7.3. In 0.7.2 laden
`faden deploy`, `faden upgrade` und `faden up --pull` es herunter.

- Wurde der Server in dieser Zeit zum ersten Mal installiert, lassen sich Ihre Daten öffnen. PostgreSQL schreibt aber
  bei jeder Verbindung `collation version mismatch` in sein Log und legt keine weiteren Datenbanken an.
- Wurde er früher installiert, können Textindizes Einträge in der Sortierung des neueren Builds enthalten. Eine Warnung
  erscheint nicht.

Führen Sie das in beiden Fällen einmal nach dem Upgrade aus, wenn wenige Personen arbeiten:

```bash
docker exec faden-postgres sh -c '
for db in $(psql -U postgres -Atc "SELECT datname FROM pg_database WHERE datallowconn"); do
  psql -q -U postgres -d "$db" -c "REINDEX DATABASE \"$db\"" -c "ALTER DATABASE \"$db\" REFRESH COLLATION VERSION"
done'
```

Der Befehl baut die Indizes jeder Datenbank neu auf und vermerkt die Version der Bibliothek, mit der sie jetzt sortiert
sind. Im ersten Fall erscheint dabei dieselbe Warnung für jede Datenbank noch einmal. Das Speichern in eine Tabelle
wartet, solange ihre Indizes neu aufgebaut werden. Auf jedem anderen Server schadet der Befehl nicht.

Führen Sie nach dem Upgrade nicht `ALTER EXTENSION vector UPDATE` aus. Er scheitert mit
`no update path from version 1.0.0 to 0.8.7`. Daten und Vektorsuche funktionieren ohne ihn.

### Eigene Passwörter {#passwords-of-their-own}

Installationen, die zuerst mit Release 0.4.2 oder 0.4.3 eingerichtet wurden, haben drei weiteren Zugängen das
Passwort des Konsolen-Administrators gegeben: Grafana, der RabbitMQ-Verwaltung und dem ersten Benutzer von
Langfuse (`LANGFUSE_INIT_USER_EMAIL`). Teilen sich zwei oder mehr davon ein Passwort, gibt `faden upgrade` diesen je
ein neues, zufälliges. Das tut es nur, wo die `.env` `FADEN_BACKEND_ENVIRONMENT=production` setzt.

Die neuen Passwörter stehen nur in der `.env`, unter `GRAFANA_ADMIN_PASSWORD`, `RABBITMQ_ADMIN_PASS` und
`LANGFUSE_INIT_USER_PASSWORD`.

Das neue Passwort von Grafana ersetzt auch eines, das jemand in Grafana selbst geändert hat. Der erste Langfuse-Benutzer
bekommt das neue nur, wenn das gemeinsame Passwort ihn noch geöffnet hat. Wenn nicht, oder wenn es
diesen Benutzer noch nicht gibt, meldet das Upgrade das. Der neue Wert gilt dann nur für einen Benutzer, den
Langfuse anlegt.

Schlägt eine dieser Änderungen fehl, warnt das Upgrade, nennt den Dienst und läuft trotzdem zu Ende. Dieser Dienst
behält das gemeinsame Passwort, auch in der `.env`, und `FADEN_LOGINS_TO_SEPARATE` führt ihn auf. Führen Sie
`faden upgrade` für einen neuen Versuch aus.

Ist das gemeinsame Passwort noch das des Konsolen-Administrators, ändern Sie auch dieses (siehe
[Ihr Passwort ändern](../use/account.md#change-your-password)). Ältere unverschlüsselte Sicherungen enthalten es noch,
vielleicht auch `.bootstrap-credentials` im Installationsordner. Löschen Sie diese Datei (siehe
[Ohne Rückfragen](installing.md#without-questions)).

## Das PII-Modul aktualisieren {#upgrade-the-pii-module}

Aufgelöste Erkennung, feste Modellrevision und Sprachpaket bleiben bei Upgrades erhalten, auch mit `-y`.
Eine neue Empfehlung ersetzt das installierte Modell nicht. Mit `--pii-model auto` wählen Sie die aktuelle
Empfehlung ausdrücklich; `--pii-locale german-v1` beschränkt die Inhaltssprachen. `--pii-profile cpu`
behält eine im Katalog konfigurierte Erkennung bei. Bei älteren Installationen ohne gespeicherte
Erkennungs-ID bedeutet diese ausdrückliche CPU-Auswahl weiterhin den Wechsel zu Patronus ONNX.

Ein eingeschaltetes PII-Modul wird mit `faden upgrade` aktualisiert. Ein ausgeschaltetes bleibt aus.
Bestehende Geheimnisse, das Modellverzeichnis und Richtlinien bleiben erhalten.

1. Prüfen Sie mit `faden upgrade --dry-run` das geplante Upgrade. Dabei werden keine PII-Einstellungen geändert
   oder Modelle heruntergeladen.
2. Führen Sie `faden upgrade` aus. Der PII-Schritt prüft die GPU-Kompatibilität und bietet die Modusauswahl an.
   Vorgabe ist der bisherige Modus. Auf einem CPU-Server mit älterer Installation behält `legacy` die rein
   englische Erkennung bei; `cpu` übernimmt die mehrsprachige CPU-Erkennung.
3. Führen Sie `faden doctor` aus und prüfen Sie das installierte Profil in den
   [Einstellungen für personenbezogene Daten](../administer/policies.md#personal-data).

`faden upgrade -y` fragt nicht nach und behält einen kompatiblen Modus bei. Kann eine installierte GLiNER2-Erkennung
ihre GPU nicht mehr verwenden, läuft sie mit dem bisherigen Profil auf der CPU; die Verarbeitung ist langsamer.
Ein anderes Modell wird nicht stillschweigend eingesetzt. Für einen ausdrücklichen Wechsel:

```bash
faden upgrade --pii-model patronus-onnx-v1 --pii-profile cpu
faden upgrade --pii-model gliner2-multi-v1 --pii-profile gpu-shared
```

Nach einem Wechsel der Erkennung bleiben die gespeicherten Richtlinien erhalten. Übernehmen Sie das installierte
Profil ausdrücklich in der Konsole. Ohne passendes Profil gilt für geschützte Anfragen die eingestellte
Fehlerbehandlung. Schlägt ein notwendiger Download oder die Prüfung der Modelldateien fehl, stoppt das Upgrade
vor dem Ersetzen der Dienste. Verwenden Sie ohne Download ein geprüftes `--pii-model-dir`.

## Die Agenten der Maschinen aktualisieren {#update-the-machines-agents}

Ein neues Release kann einen neueren Node-Agenten erwarten, als auf den Maschinen läuft. Die Liste **Maschinen**
und die Seite jeder Maschine zeigen dann bei dieser Maschine **Agent *Version* verfügbar**, mit der Version, die
der Server erwartet. Agenten aktualisieren sich nie selbst, und der Server aktualisiert sie nie: Sie wählen das
Zeitfenster.

![Der Bereich „Maschine hinzufügen“ mit der Installationszeile zum Kopieren](../images/operate/add-machine-panel.png){ width="360" }

1. Öffnen Sie in der Konsole **Maschinen**, wählen Sie **Maschine hinzufügen** und kopieren Sie die
   Installationszeile.
2. Führen Sie die Zeile auf jeder Maschine erneut aus, genauso wie beim ersten Mal: mit `sudo` bei einem Agenten,
   der als Systemdienst läuft, ohne `sudo` bei einem, der als Benutzerdienst läuft.

Das Installationsprogramm lädt den Agenten herunter, den der Server jetzt erwartet, erkennt, dass die Maschine
bereits Mitglied ist, und startet den Agenten mit dem neuen Build neu. Es gibt nichts zu genehmigen. Die Modelle
auf der Maschine laufen weiter.

??? info "Warum die Modelle weiterlaufen"
    Der Agent ist die Verbindung der Maschine zum Server, und die Container des Clusters hängen nicht davon ab, dass
    er läuft.

Aktualisieren Sie die Agenten bald nach einem Upgrade. Manche Funktionen brauchen einen aktuellen Agenten auf
jeder Maschine eines Clusters, und die Konsole nennt die Maschinen, die aktualisiert werden müssen, wenn einer
fehlt (z. B. auf der Karte **Verkehr zwischen den Maschinen** des Clusters oder im Plan zum Leeren einer
Maschine).

### Maschinen ohne Internetzugang {#machines-without-internet-access}

Maschinen ohne Internetzugang installieren den Agenten aus der eigenen Kopie des Servers in
`~/fadenstack/agent-binaries/`. Ersetzen Sie diese Dateien nach jedem Server-Upgrade durch die Builds des neuen
Release (`faden-agent-linux-x86_64`, `faden-agent-linux-aarch64`, mit ihren `.sha256`-Dateien) von der
Release-Seite des Projekts. Nichts ersetzt sie für Sie, und eine alte Kopie hält die Maschinen zurück, die darauf
angewiesen sind.

## Einen Cluster auf eine andere Runtime umstellen {#move-a-cluster-to-another-runtime}

Eine Runtime ist das Image, das die Maschinen eines Clusters ausführen: Ray und vLLM zusammen, gebaut für
diese Maschinenart. Ist eine neuere zertifizierte Runtime verfügbar, zeigt die Karte **Laufzeit** des Clusters das
an. Nichts ändert sich, bis Sie umschalten.

![Die Karte „Laufzeit“ auf der Seite eines Clusters: die Runtime, mit der er läuft, sowie „Umschalten auf“ mit „Umschalten“](../images/operate/cluster-runtime-card.png)

1. Öffnen Sie **Cluster** und dann den Cluster.
2. Wählen Sie auf der Karte **Laufzeit** unter **Umschalten auf** die Runtime aus und wählen Sie **Umschalten**.
3. Lesen Sie die Warnung und wählen Sie **Mit dieser Laufzeit neu starten**.

Der Container jeder Maschine wird aus dem neuen Image neu erstellt (eine Maschine, die es noch nicht hat, holt es
zuerst), und jedes Modell auf dem Cluster lädt neu. Planen Sie ein Zeitfenster dafür ein.

??? info "Mehr zu Runtimes"
    Die Karte **Laufzeit** des Clusters zeigt, ob die Runtime zertifiziert ist: **Zertifiziert**, **Teilweise
    zertifiziert** oder **Nicht zertifiziert**. Ein Release liefert für jede Maschinenart eine als **Empfohlen**
    markierte Runtime, kann eine neuere **Vorschau** mitliefern und behält eine ältere, zu der Sie zurückkehren
    können. Ein neuer Cluster bekommt die empfohlene.

    Ein Cluster behält die Runtime, mit der er gestartet wurde: über Neustarts hinweg, beim Wiederanlaufen nach
    einer Störung und bei Server-Upgrades, die eine neuere mitbringen. Er behält auch die Einstellungen, mit denen
    er gestartet wurde, etwa wo Modelle und Caches eingebunden sind. Ändert ein Release sie, sagt die Karte
    **Laufzeit** das, und die Modelle laufen weiter; **Übernehmen und neu starten** übernimmt die neuen
    Einstellungen, und nichts startet von selbst neu.

    Eine **Vorschau** führt Modelle aus, die die empfohlene Runtime nicht ausführen kann; wählen Sie sie für einen
    Cluster, der diese Modelle braucht. Der Modell-Marktplatz zeigt **Läuft hier nicht** bei einem Modell, das eine
    neuere Runtime braucht, als der Cluster ausführt (siehe [Modelle](../administer/models.md)).

## Zurückgehen {#going-back}

!!! warning "Wird noch getestet"
    Das Zurückgehen auf das Release vor einem Upgrade wird noch getestet. Der sichere Weg zurück ist weiterhin ein
    Snapshot des ganzen Servers, aufgenommen vor dem Upgrade: ein Snapshot der virtuellen Maschine oder ein
    Festplatten-Image.

Jedes Upgrade hinterlässt eine Sicherung in `~/fadenstack/backups/<time>/` und nennt sie. Um auf das Release vor
diesem (0.7.4.1) zurückzugehen, stellen Sie diese Sicherung mit dem `faden` wieder her, das Sie jetzt haben.
Installieren Sie dann das `faden` jenes Releases und führen Sie damit `faden deploy` aus: drei Schritte insgesamt.
Alles, was nach der Sicherung geschehen ist, geht verloren: Chats, Nutzung, seitdem erteilte Freigaben.

Die Sicherung des Upgrades ist verschlüsselt: Das Upgrade legt zuerst den Sicherungsschlüssel an, wenn die
Installation keinen hat. `faden restore` öffnet sie mit dem Wiederherstellungsschlüssel, wenn er noch auf dem
Server liegt (in `~/fadenstack/backup-recovery-key.txt`), und fragt sonst danach. `--key-file PATH` liest ihn
aus einer Datei (siehe [Verschlüsselte Sicherungen](backups.md#encrypted-backups)). Ein fehlgeschlagenes
Upgrade nennt die Schritte zurück.

!!! warning "Frühere Releases haben die Sicherheitskorrekturen von 0.7.5 nicht"
    Führen Sie das Upgrade so bald wie möglich erneut aus. Schlüssel und Passwörter, die Sie nach der Sicherung
    ersetzt haben, sind wieder die alten. Ersetzen Sie sie noch einmal (siehe
    [Schlüssel erneuern](rotating-keys.md)).

!!! warning "Releases vor 0.7.1 sind zurückgezogen"
    Releases vor 0.7.1 erzeugen Bilder ohne die Schutzmaßnahmen, die die EU-KI-Verordnung (Artikel 5) ab dem
    2. Dezember 2026 verlangt (siehe
    [Die Bilderzeugung ist ausgeschaltet](../administer/models.md#image-generation-is-off)), und sind
    zurückgezogen: Ihre Gateway- und Backend-Images werden nicht mehr veröffentlicht. Eine Sicherung, die ein
    Upgrade von einem dieser Releases angelegt hat, lässt sich nur wiederherstellen, solange die Images jenes Releases noch auf dem Server
    liegen. Die Wiederherstellung bringt die Bildmodelle zurück, wie sie liefen: Stoppen Sie jedes sofort auf
    seiner Bereitstellungsseite, und führen Sie das Upgrade so bald wie möglich erneut aus.

1. **Stellen Sie die Sicherung des Upgrades** mit dem `faden` wieder her, das Sie jetzt haben:

    ```bash
    faden restore ~/fadenstack/backups/<time>
    ```

    Die Wiederherstellung startet das frühere Release, das die `.env` der Sicherung nennt (`VERSION`). Seine Images
    müssen auf dem Server liegen oder in der Registry, die die `.env` nennt. Außerdem vermerkt die Wiederherstellung
    dieses Release als das, mit dem die Installation läuft. Das `faden` des früheren Releases nimmt die Installation
    dann als seine eigene an. Die Zusammenfassung am Ende nennt das Release (**.env: restored (release 0.7.4.1)**) und was noch zu
    tun ist.
    Die Dienste des früheren Releases können ihre Schlüssel noch nicht prüfen, und die Wiederherstellung sagt das.

    Ein `faden` weist die Sicherung eines Releases ab, das neuer ist als es selbst (siehe
    [Wiederherstellen](backups.md#restore)). Zurückgehen heißt: Sie stellen die Sicherung wieder her, die das
    Upgrade angelegt hat. Sie enthält das frühere Release.

2. **Installieren Sie das `faden` des früheren Releases**, so wie `faden` auf dem Server installiert ist
   (`FADEN_CLI_INSTALLER` in der `.env` sagt, wie). Nennt die Zusammenfassung ein anderes Release, verwenden Sie
   dieses im Befehl:

    ```bash
    pipx install --force fadenstack==0.7.4.1    # mit pipx installiert
    uv tool install --force fadenstack==0.7.4.1 # mit uv installiert
    faden --version
    ```

3. **Führen Sie damit `faden deploy` aus.** Das bringt die Dateien der Installation zurück, die zum früheren
   Release gehören:

    ```bash
    faden deploy
    ```

    Von da an betreut das frühere `faden` die Installation. Um wieder vorwärtszugehen, installieren Sie das neuere
    `faden` und führen Sie `faden upgrade` aus.

| Die Wiederherstellung ersetzt | Sie behält |
|---|---|
| Jede Datenbank, die die Sicherung enthält, genau als die der Sicherung: Die Tabellen, die dieses Release angelegt hat, gehen | Die Dateien der Installation, wie das Upgrade sie geschrieben hat; das frühere Release startet mit ihnen, bis `faden deploy` (Schritt 3) seine eigenen schreibt |
| Die `.env` und das Zertifikatsmaterial | Datenbanken und Volumes, die die Sicherung nicht enthält |
| Die Volumes, die die Sicherung enthält (eine Sicherung mit `--include-volumes`) | Modelle, Runtime-Images, die Maschinen |

Ein Cluster, der nach der Sicherung erstellt wurde, läuft auf seinen Maschinen weiter; übernehmen Sie ihn, statt
ihn neu zu erstellen (siehe [Cluster übernehmen](taking-over.md)).

**Modelle, die nach der Sicherung heruntergeladen wurden,** behalten ihre Dateien im Modellspeicher, aber die Seite
Modelle führt sie nicht mehr. Sie belegen weiter Speicherplatz. Um sie zu entfernen, wählen Sie auf dem Reiter
[**Auf diesem Server**](../administer/models.md#on-this-server)
**Nach Modellen suchen, die schon auf diesem Server liegen**. Das legt für jedes heruntergeladene Modell, dessen
Dateien keinen Eintrag haben, einen an. **Löschen** Sie dann die Modelle, die Sie nicht brauchen, mit
**Auch seine Dateien auf diesem Server löschen**. Tun Sie das, während dieses Modell weder heruntergeladen noch an
Maschinen übertragen noch bereitgestellt wird. Löschen Sie Modellordner nicht von Hand: Die Ordner enthalten nur
Verweise, und die Dateien bleiben liegen. Ein Modell, das nach der Sicherung gelöscht wurde, kann als Eintrag ohne
Dateien zurückkommen. Löschen Sie diesen Eintrag, und laden Sie das Modell erneut herunter, bevor Sie es
bereitstellen.

## Wenn es nicht funktioniert {#when-it-does-not-work}

| Sie sehen | Was Sie tun |
|---|---|
| **`These containers have names this installation uses, but it did not create them`** | Ein Container mit einem der Namen von Fadenstack wurde auf andere Weise angelegt, von Hand oder von einem anderen Compose-Projekt. Die Meldung listet diese Container auf, zusammen mit dem Befehl, um sie zu entfernen (`docker rm -f <name>`). Beim Entfernen eines Containers bleiben seine Daten-Volumes erhalten. Führen Sie das Upgrade danach erneut aus. |
| **`This CLI (<version>) is older than the install (<version>).`** | Das Werkzeug ist älter als das Release, mit dem die Installation läuft. Aktualisieren Sie zuerst das Werkzeug. |
| **`<version> cannot upgrade straight to <version>: <version> has to come first.`** | Ein Release dazwischen lässt sich nicht überspringen. Installieren Sie das Werkzeug des genannten Releases, führen Sie `faden upgrade` aus, installieren Sie dann das neuere Werkzeug und führen Sie `faden upgrade` erneut aus. Die Meldung nennt die Befehle. |
| **Updates** meldet, dass die Liste der Releases nicht gelesen werden konnte | Der Server hat kein Internet oder braucht einen Proxy. Siehe [Ein Server ohne Internetzugang](#a-server-without-internet-access). |
| **`Backup failed — aborting upgrade.`** | Die Zeilen darüber nennen jede Datenbank, die sich nicht sichern ließ, mit dem Grund. Meist ist es eine volle Festplatte oder ein Postgres, das nicht läuft. Schaffen Sie Platz, prüfen Sie `faden status` und führen Sie das Upgrade erneut aus. Verwenden Sie `--no-backup` nur, wenn Sie eine aktuelle Sicherung haben. |
| **`... has no value for FADEN_...`** oder **`... for LANGFUSE_...`** | Der `.env` fehlt ein Schlüssel, der gespeicherte Daten versiegelt, oder seine Zeile beginnt mit `export`. Es wurde nichts geändert. Mit einem neuen Schlüssel ließen sich die gespeicherten Daten nicht öffnen. Beginnt die Zeile mit `export`, entfernen Sie dieses Wort. Sonst tragen Sie die Zeile mit dem richtigen Wert wieder ein. Sehen Sie zuerst in `secrets/<KEY>` im Installationsordner nach: Dort steht der Wert, mit dem die Dienste zuletzt gestartet sind. Ist die Datei leer oder fehlt sie, nehmen Sie die Zeile aus der `.env.bak` der neuesten Sicherung. Eine Sicherung von vor der letzten Erneuerung enthält einen älteren Schlüssel: Der nächste Befehl hält dann an und nennt die Datei in `secrets/`, die den aktuellen Schlüssel behält. Bei einer verschlüsselten Sicherung siehe [Die .env aus einer verschlüsselten Sicherung lesen](backups.md#env-from-an-encrypted-backup). Die beiden Schlüssel `LANGFUSE_` haben keine Datei in `secrets/`; nehmen Sie sie aus einer Sicherung. Führen Sie den Befehl danach erneut aus. Für eine Installation, die vor Release 0.4.2 von Hand gestartet wurde, siehe [Geheimnisse in der .env](installing.md#an-install-started-by-hand-before-release-042). |
| **`Chat attachments could not be copied ...`** oder **`... exist in the data volume with other content ...`** | Eine Installation aus der Zeit vor Release 0.4.4 hält Chat-Anhänge im Gateway-Container, und das Upgrade muss sie in das Volume kopieren, bevor es den Container ersetzt. Das ging nicht, oder das Volume enthält schon eine Datei gleichen Namens mit anderem Inhalt. Es wurde nichts ersetzt und keine Datei überschrieben; die alten Dienste laufen weiter. Schaffen Sie Platz oder beheben Sie die Ursache, die die Meldung nennt (bei einer abweichenden Datei: verschieben Sie die unerwünschte aus dem Volume), und führen Sie `faden upgrade` erneut aus. |
| **`The backend did not become healthy within 120 s.`** | Das Upgrade ist nicht fertig geworden: Die Dienste wurden neu gestartet, aber die Konsolen-API antwortet nicht. Prüfen Sie `faden logs backend`. Das Upgrade endet mit Exit-Code 1 und nennt die Schritte zurück (`faden restore ~/fadenstack/backups/<time>`, dann `pipx install --force fadenstack==<release>`). Beheben Sie die Ursache und führen Sie `faden upgrade` erneut aus, oder gehen Sie zurück (siehe [Zurückgehen](#going-back)). Die Wartungsseite wird trotzdem aufgehoben, damit erreichbar ist, was läuft. |
| **`The keys in .env do not open data this install has stored. That was so already before this upgrade, which has changed nothing`** | Die Schlüsselprüfung vor dem Upgrade hat gespeicherte Werte gefunden, die kein Schlüssel der `.env` öffnet, und nennt Dienst, Schlüssel, Spalte und Anzahl. Nichts wurde geändert. Suchen Sie die `.env`, mit der sie versiegelt wurden, in der `.env.bak` einer älteren Sicherung, setzen Sie sie wieder ein und führen Sie `faden upgrade` erneut aus. Hat keine Sicherung sie, kann diese Werte niemand mehr öffnen: `faden secrets clear-unreadable` löscht sie endgültig, nach einer Sicherung (siehe [Wenn keine Sicherung die richtige .env hat](backups.md#when-no-backup-holds-the-right-env)), und dann geht das Upgrade weiter. |
| **`The keys could not be checked, so the upgrade does not start. Nothing was changed`** oder **`PostgreSQL did not start, so the keys could not be checked.`** | Die Prüfung stieß auf etwas anderes als einen Schlüssel: PostgreSQL läuft nicht oder ist nicht gesund, die Prüfung eines Dienstes gab keine Antwort oder brauchte zu lange, oder eine Einstellung in der `.env` erstreckt sich über mehr als eine Zeile (die Meldung nennt sie). Nichts wurde geändert. Prüfen Sie `faden status` und `faden logs postgres`, beheben Sie, was die Meldung nennt, führen Sie `faden upgrade --dry-run` erneut aus und dann das Upgrade. |
| **`<image> could not be pulled: ...`**, dann **`Nothing was changed: the images are needed for the key check and the upgrade.`** | Die Schlüsselprüfung braucht die Images des neuen Release und konnte sie nicht holen: kein Internet, ein Proxy oder eine fehlende Anmeldung an der Registry. Beheben Sie das und führen Sie es erneut aus. Auf einem Server ohne Internet laden Sie die Images vorher (`docker load`); Images, die schon auf dem Server liegen, werden nicht erneut geholt. |
| **`The keys in .env do not open the data they sealed ...`**, am Ende des Upgrades | Das Upgrade ist nicht fertig geworden. Sagt die Meldung **The same keys opened this data before the upgrade**, hat seine erste Prüfung bestanden: Zurückgehen bringt die Daten zurück, wie sie waren (siehe [Zurückgehen](#going-back)), oder setzen Sie die `.env` wieder ein, mit der die Daten versiegelt wurden, und führen Sie `faden upgrade` erneut aus. Sagt sie, die Schlüssel konnten vor dem Upgrade nicht geprüft werden (ein Quellcode-Checkout oder ein Image ohne die Prüfung), hilft Zurückgehen nur, wenn sie die Daten vorher öffneten: siehe [Das Schlüsselverzeichnis](backups.md#the-key-record). |
| **`Stopped before writing .env: it would create <KEY> ...`** (oder **`replace`**, **`remove`**) | Das Schlüsselverzeichnis nennt einen Schlüssel, der in der `.env` fehlt oder geändert ist, und `faden` überschreibt ihn nicht. Nichts wurde geändert. Die Meldung nennt die neueste Sicherung: Tragen Sie den Wert aus ihrer `.env.bak` wieder in die `.env` ein und führen Sie `faden upgrade` erneut aus. Siehe [Das Schlüsselverzeichnis](backups.md#the-key-record). |
| **`... this release names a build that is on no registry.`** | Ein Runtime-Image für eine Maschinenart ist nicht veröffentlicht. Das Upgrade ist davon nicht betroffen, und laufende Cluster behalten ihre Images. Eine Maschine dieser Art kann das Image weiterhin von einer anderen Maschine ihres Clusters bekommen, die es hat. |
| Die Festplatte ist voll: Postgres, der Log-Speicher und die anderen Speicher starten immer wieder neu | Nichts funktioniert, bis wieder Platz da ist: Entfernen Sie Images, die kein Container verwendet (`docker image prune`), verschieben Sie alte Sicherungen vom Server und führen Sie das Upgrade dann erneut aus. Das Dashboard warnt früher: **Wenig Speicherplatz**. |
| **Langfuse startet immer wieder neu, und `faden logs langfuse-web` zeigt `Error: P3009`** | Ein früherer Start von Langfuse brach während einer Datenbankmigration ab. Langfuse führt keine weitere Migration aus, bis diese markiert ist. Siehe [Langfuse stoppt mit P3009](#langfuse-stops-with-p3009). |

### Langfuse stoppt mit P3009 {#langfuse-stops-with-p3009}

Der Langfuse-Webdienst startet immer wieder neu. `faden logs langfuse-web` zeigt Zeilen wie diese:

```text
Error: P3009

migrate found failed migrations in the target database, new migrations will not be applied. [...]
The `20260707170000_add_project_home_dashboard` migration started at 2026-12-22 23:41:27.066499 UTC failed
```

Ein früherer Langfuse-Start brach während einer Datenbankmigration ab. Gesehen wurde das bei einer
Erstinstallation: Worker und Webdienst von Langfuse blockierten sich gegenseitig (Deadlock). Ein Deadlock macht die
ganze Migration rückgängig, daher kann sie erneut laufen.

1. Prüfen Sie, warum die Migration fehlschlug. Dieser Befehl liest nur:

   ```bash
   docker exec -i faden-postgres psql -U postgres -d langfuse -c "SELECT migration_name, logs FROM _prisma_migrations WHERE finished_at IS NULL AND rolled_back_at IS NULL;"
   ```

   Er zeigt eine Zeile: den Namen der Migration und ihr Log. Machen Sie nur weiter, wenn im Log `deadlock detected`
   steht. Bei jedem anderen Grund wenden Sie sich an den [Support](https://fadenstack.com/de/support/).

2. Erstellen Sie eine Sicherung: `faden backup`.
3. Stoppen Sie beide Langfuse-Container, damit sie nicht mehr neu starten:

   ```bash
   docker stop faden-web faden-worker
   ```

4. Markieren Sie die fehlgeschlagene Migration als rückgängig gemacht:

   ```bash
   docker exec -i faden-postgres psql -U postgres -d langfuse -c "UPDATE _prisma_migrations SET rolled_back_at = now() WHERE finished_at IS NULL AND rolled_back_at IS NULL;"
   ```

   Die Ausgabe lautet `UPDATE 1`.

5. Starten Sie nur den Webdienst, damit er die Migration vor dem Worker ausführt:

   ```bash
   docker start faden-web
   ```

6. Warten Sie, bis `faden logs langfuse-web` unter den P3009-Zeilen `All migrations have been successfully applied`
   zeigt.
7. Führen Sie `faden up` aus. Es startet den Worker und alles Übrige.

Die Befehle setzen die Datenbank `langfuse` und den Benutzer `postgres` voraus, wie `faden deploy` sie einrichtet.
Endet `LANGFUSE_DATABASE_URL` in `.env` auf einen anderen Datenbanknamen oder nennt `POSTGRES_USER` einen anderen
Benutzer, wenden Sie sich an den Support.
