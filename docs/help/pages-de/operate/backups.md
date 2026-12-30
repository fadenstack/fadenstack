# Sicherungen {#backups}

`faden backup` sichert alles, was der Server braucht, um wieder in Betrieb zu gehen: jede Datenbank, die `.env`
mit ihren Schlüsseln und das Zertifikatsmaterial, dem die Maschinen vertrauen. `faden restore` stellt es wieder
her; die Wiederherstellung wird noch getestet (siehe [Wiederherstellen](#restore)). Bei der Installation wird eine nächtliche Sicherung eingerichtet.

## Was eine Sicherung enthält {#what-a-backup-holds}

| Teil | In der Sicherung | Warum es wichtig ist |
|---|---|---|
| Jede Datenbank im Postgres des Servers | Ja | Benutzer, Einstellungen, Provider, Maschinen, Cluster, Bereitstellungen, Chats, das Anfrageprotokoll |
| Benutzer, Projekte, API-Schlüssel und Prompts von Langfuse | Ja, ab Release 0.7.1 | Vorher hat Langfuse sie in der eigenen Datenbank des Servers, `postgres`, abgelegt, die eine Sicherung auslässt. `faden upgrade` auf 0.7.1 verschiebt sie in eine eigene Datenbank; bis dahin meldet `faden backup`, dass es sie auslässt. Die Traces von Langfuse liegen in ClickHouse (siehe **Logs, Metriken, Traces** weiter unten) |
| `.env` | Ja, außer mit `--db-only` | Sie enthält den Schlüssel, mit dem die Chats verschlüsselt sind, und die Schlüssel, die gespeicherte Geheimnisse verschlüsseln (das Hugging-Face-Token, geheime Einstellungen, die Zugangsdaten der MCP-Server). Eine Datenbank, die ohne ihre `.env` wiederhergestellt wird, enthält Chats und Geheimnisse, die niemand lesen kann |
| Das Schlüsselverzeichnis (`.faden-keys.json`) | Ja, außer mit `--db-only` | Die Namen und Fingerabdrücke der Schlüssel, die gespeicherte Daten verschlüsseln, nie die Schlüssel selbst. Eine Wiederherstellung legt es mit der `.env` zurück (siehe [Das Schlüsselverzeichnis](#the-key-record)) |
| Zertifikatsmaterial (`tls/`, `tls-ca/`) | Ja, außer mit `--db-only` | Das ausgelieferte Zertifikat und die eigene Zertifizierungsstelle des Servers mit ihrem privaten Schlüssel. Damit ist ein neu aufgesetzter Server einer, dem die Maschinen weiterhin vertrauen |
| Das Release, Migrationsversionen und Prüfsummen | Ja | Das Release, das die Installation ausführte, und die `faden`-Version, mit der die Sicherung angelegt wurde; `faden restore` zeigt beide. Es prüft die Datenbank-Dumps, die Volume-Archive, die Zertifikatsdateien, `.env.bak` (ab Release 0.5.0) und das Schlüsselverzeichnis (ab 0.7.5), bevor es etwas ändert |
| Dateien, die in die Wissensdatenbank hochgeladen wurden | Mit `--include-volumes` | Ohne diese Option enthält die Sicherung nur den daraus gelesenen Text, nicht die Dateien selbst. Ist `FADEN_DATA_DIR` gesetzt, liest die Sicherung den Ordner `knowledge` (und eine Wiederherstellung schreibt ihn) |
| Dateien, die an Chats angehängt wurden | Mit `--include-volumes` | Ohne diese Option liegt nur der daraus gelesene Text in der Datenbank, nicht die Dateien selbst. Ist `FADEN_DATA_DIR` gesetzt, liest die Sicherung den Ordner `chat-files` (und eine Wiederherstellung schreibt ihn) |
| Modelle | Nein | Sie lassen sich erneut herunterladen. Bewahren Sie eine Kopie der Modelle auf, die Sie importiert statt heruntergeladen haben |
| Logs, Metriken, Traces | Mit `--include-volumes`, außer Metriken | Sie werden zum Ansehen auf dem Server aufbewahrt (die Logs `FADEN_LOG_RETENTION_DAYS` Tage, ohne Angabe 7, danach endgültig gelöscht); eine Sicherung ohne sie verliert nichts, was der Server braucht |
| Runtime-Images | Nein | `faden runtime-images` holt sie erneut |
| Die GPU-Maschinen | Nichts zu sichern | Sie halten keinen Zustand, den der Server braucht; ihre Cluster laufen weiter, wenn der Server verloren geht |

!!! warning
    Eine Sicherung enthält private Schlüssel und alle Geheimnisse der Installation. Verschlüsseln Sie sie (siehe
    [Verschlüsselte Sicherungen](#encrypted-backups)), behandeln Sie sie so vertraulich wie die `.env`, und bewahren
    Sie Kopien außerhalb des Servers auf: Eine Sicherung auf derselben Festplatte übersteht den Verlust dieser
    Festplatte nicht.

Auf dem Server kann eine Sicherung nur der Benutzer lesen, der `faden` ausführt, wie die `.env`; `faden deploy` und
`faden upgrade` tun dasselbe für Sicherungen von früher.

## Jetzt sichern {#back-up-now}

```bash
faden backup
```

Der Befehl fragt nach einer Bestätigung (`-y` überspringt sie), schreibt dann `~/fadenstack/backups/<time>/` und
listet auf, was er gesichert hat.

Eine Sicherung entsteht nur, wenn sich jede Datenbank sichern ließ. Schlägt eine fehl, bleibt von diesem Lauf
nichts zurück, und keine ältere Sicherung wird gelöscht:

| Sie sehen | Was Sie tun |
|---|---|
| **`pg_dump failed for <database>: ...`**, danach **`Not every database could be dumped, so no backup was made.`** | Die erste Zeile nennt den Grund, z. B. eine volle Festplatte. Beheben Sie ihn und starten Sie die Sicherung erneut. Die früheren Sicherungen sind noch da. |
| **`The databases could not be listed: ...`**, danach dieselbe zweite Zeile | Postgres hat nicht geantwortet, als es nach seinen Datenbanken gefragt wurde. Prüfen Sie `faden status` und starten Sie die Sicherung erneut. |

| Option | Was sie tut |
|---|---|
| `--output-dir PATH` | Die Sicherung woanders hinschreiben, z. B. auf eine eingehängte Sicherungsplatte. Ein relativer Pfad gilt innerhalb des Installationsverzeichnisses |
| `--retain N` | Nur die N neuesten Sicherungen dieser Art in diesem Verzeichnis behalten (Standard 5). Ältere derselben Art werden gelöscht |
| `--db-only` | Nur die Datenbanken, ohne `.env` und Zertifikatsmaterial. Bewahren Sie eine Kopie der `.env` getrennt auf, so vertraulich wie die Sicherungen |
| `--include-volumes` | Auch die Dateien, die in die Wissensdatenbank hochgeladen wurden, die an Chats angehängten Dateien, die Logs, die Traces und Grafanas eigene Daten. Nicht die Modelle |
| `-y` | Nicht nachfragen |

Eine Sicherung entsteht nur, wenn sich jede Datenbank dumpen ließ. Lässt sich eine nicht dumpen, schlägt die Sicherung fehl, und nichts von ihr bleibt:

| Sie sehen | Was Sie tun |
|---|---|
| **`pg_dump failed for <database>: <reason>`**, dann **`The backup failed: not every database could be dumped. The incomplete backup was removed (<time>).`** | Der Grund sagt, warum: meist eine volle Festplatte oder ein Postgres, das nicht erreichbar ist. Beheben Sie ihn und sichern Sie erneut. Die früheren Sicherungen bleiben unberührt. Bei `faden upgrade` hält derselbe Fehler das Upgrade an, bevor etwas geändert wird. |

??? info "Wie `--retain` zählt"
    Jede Sicherung vermerkt, wer sie angelegt hat: der nächtliche Timer, Sie mit `faden backup` oder
    `faden upgrade`. `--retain` zählt und löscht nur Sicherungen der eigenen Art. Ein von Hand gestartetes
    `faden backup --retain 3` lässt die nächtlichen Sicherungen also in Ruhe, und ein Upgrade verdrängt sie nicht.
    Eine Sicherung von Hand behält 5, sofern Sie keine andere Zahl angeben, die nächtliche behält 7 (siehe
    unten), und jedes `faden upgrade` behält 5 eigene. Sicherungen aus früheren Versionen haben keine Art und
    zählen als von Hand; ein vor dieser Version eingerichteter nächtlicher Timer zählt weiter als von Hand, bis
    Sie `faden backup schedule` erneut ausführen.

## Die nächtliche Sicherung {#the-nightly-backup}

`faden deploy` bietet eine nächtliche Sicherung um 03:00 Uhr an, die die letzten 7 behält, und schaltet sie mit
`-y` ein. So ändern oder beenden Sie sie:

```bash
faden backup schedule --at 01:30 --retain 14
faden backup schedule --off
```

Ihre Ausgabe geht nach `~/fadenstack/backups/backup.log`. Solange die Installation keinen Sicherungsschlüssel
hat, steht bei jedem Lauf **`This nightly backup is NOT encrypted`** im Log.

Jeder Lauf wird im Audit-Protokoll vermerkt. Die Konsole zeigt Administratoren oben auf jeder Admin-Seite einen
Hinweis, solange:

- die letzte nächtliche Sicherung fehlgeschlagen ist. Dieser Hinweis erscheint als Fehler und bleibt, bis eine
  nächtliche Sicherung angelegt und vermerkt ist;
- die letzte nicht verschlüsselt ist, weil die Installation keinen Sicherungsschlüssel hat;
- die letzte zwar angelegt wurde, aber keine ältere entfernt hat, weil die `.env` vom Schlüsselverzeichnis abweicht
  (siehe [Das Schlüsselverzeichnis](#the-key-record));
- zwei Tage lang keine nächtliche Sicherung vermerkt wurde. Vielleicht ist der Zeitplan stehen geblieben, oder der
  Server war aus. Oder das Backend lief zu der Zeit nicht, sodass die Sicherung nicht vermerkt werden konnte.

Den Grund für eine fehlgeschlagene Sicherung nennen das Log und das Audit-Protokoll. Nach
`faden backup schedule --off` erwartet die Konsole keine nächtliche Sicherung mehr. Haben Sie sie mit einem Release
vor 0.7.5 abgeschaltet, führen Sie `faden backup schedule --off` noch einmal aus.

??? info "Wie die nächtliche Sicherung gestartet wird"
    Sie läuft als systemd-Timer Ihres Benutzers (`systemctl --user list-timers`) oder, wo es kein systemd gibt, aus
    Ihrer crontab.

Die nächtliche Sicherung schreibt nach `~/fadenstack/backups/`, auf dieselbe Festplatte wie die Daten. Kopieren
Sie die Sicherungen mit Ihren eigenen Werkzeugen woanders hin, oder planen Sie stattdessen
`faden backup -y --output-dir <your backup disk>` mit Ihrem eigenen Scheduler ein.

Jedes `faden upgrade` legt außerdem eine Sicherung an, bevor es etwas ändert.

## Verschlüsselte Sicherungen {#encrypted-backups}

Sobald die Installation einen Sicherungsschlüssel hat, wird jede Sicherung verschlüsselt. Jede Datei darin wird
für den öffentlichen Teil des Schlüssels verschlüsselt, der auf dem Server bleibt; die nächtliche Sicherung läuft
also von allein. Nur der **Wiederherstellungsschlüssel** öffnet eine Sicherung: Ohne ihn liest sie niemand, weder
wer die Sicherungsplatte hat noch wer diesen Server verwaltet. Fadenstack bewahrt keine Kopie davon auf.

`faden deploy` legt den Schlüssel an. `faden upgrade` legt ihn auch an, wenn die Installation keinen hat, vor seiner
Sicherung, sodass die Sicherung eines Upgrades verschlüsselt ist. Mit `--no-backup` wird der Schlüssel trotzdem
angelegt. Es gibt eine Ausnahme, nur bei einer beschädigten Installation. Fehlt der Sicherungsschlüssel, liegt
der Wiederherstellungsschlüssel aber noch auf dem Server, legt `faden upgrade` keinen Schlüssel an. Seine Sicherung
ist dann nicht verschlüsselt. Wer am Terminal sitzt, wird gefragt: **Show the recovery key now, to keep it off this
server?**

- **Ja** zeigt den Wiederherstellungsschlüssel einmal und prüft zwei Gruppen davon, wie es `faden backup key create`
  tut (siehe unten).
- **Nein**, oder `-y`, lässt den Wiederherstellungsschlüssel auf dem Server, in
  `~/fadenstack/backup-recovery-key.txt`, lesbar nur für den Benutzer, der `faden` ausführt. Das Upgrade warnt und
  läuft weiter.

So legen Sie den Schlüssel selbst an:

```bash
faden backup key create
```

1. Der Wiederherstellungsschlüssel wird einmal angezeigt: `FADEN-BACKUP-KEY1` und zwölf Zeichengruppen.
2. Bewahren Sie eine Kopie außerhalb des Servers auf, in einem Passwort-Manager oder auf Papier an einem sicheren
   Ort, und bestätigen Sie das.
3. Der Bildschirm wird geleert, und Sie werden nach zwei Gruppen des Schlüssels an zufälligen Stellen gefragt,
   aus Ihrer Kopie. Nach drei falschen Antworten wird der Schlüssel noch einmal von vorn gezeigt.

Mit `--write-to PATH` landet der Schlüssel stattdessen in einer Datei, etwa auf einem USB-Stick (nie im
Installationsordner), und wird zur Prüfung zurückgelesen.

??? info "Nach einer unbeaufsichtigten Installation (`faden deploy -y`) oder einem Upgrade, das den Schlüssel liegen ließ"
    Niemand ist da, der den Schlüssel sehen könnte. Er bleibt deshalb in `~/fadenstack/backup-recovery-key.txt`,
    lesbar nur für den Benutzer, der `faden` ausführt. Solange er dort liegt, liegt der Schlüssel auf demselben
    Server wie die Sicherungen: `faden backup`, `faden upgrade` und `faden backup key status` erinnern Sie daran,
    bis Sie ihn vom Server kopiert und `faden backup key confirm` ausgeführt haben. Der Befehl fragt nach zwei
    Gruppen aus Ihrer Kopie und löscht dann die Datei. `faden restore` verwendet einen Wiederherstellungsschlüssel, der
    noch auf dem Server liegt, von selbst; sonst fragt es danach.

| Befehl | Was er tut |
|---|---|
| `faden backup key status` | Ob Sicherungen verschlüsselt werden, für welchen Schlüssel, und was noch zu tun ist |
| `faden backup key check` | Prüft, ob Ihre Kopie des Wiederherstellungsschlüssels noch die dieser Installation ist; nichts wird gespeichert. Einmal im Jahr und bei jedem Wiederherstellungstest |
| `faden backup key create --replace` | Ein neuer Schlüssel. Die bisherigen Sicherungen brauchen weiterhin den alten Wiederherstellungsschlüssel |

In einer verschlüsselten Sicherung bleibt nur eine kleine `backup.json` lesbar: wann sie angelegt wurde, von wem,
welches Release sie enthält und welcher Schlüssel sie öffnet. Sicherungen aus der Zeit, bevor die Installation einen Schlüssel hatte, bleiben,
wie sie sind, und werden wie bisher wiederhergestellt; löschen Sie sie, sobald es verschlüsselte gibt.

!!! warning
    Ohne den Wiederherstellungsschlüssel lassen sich die damit angelegten Sicherungen nicht wiederherstellen, von
    niemandem.

### Die .env aus einer verschlüsselten Sicherung lesen {#env-from-an-encrypted-backup}

`faden backup env` zeigt die `.env` einer Sicherung und stellt nichts wieder her. Bei einer verschlüsselten
Sicherung fragt der Befehl nach dem Wiederherstellungsschlüssel. Er nimmt auch den Schlüssel, der noch auf dem
Server liegt, oder die Datei, die `--key-file` nennt. Er entschlüsselt nur die `.env`, im Arbeitsspeicher, und
schreibt nur dann etwas auf die Festplatte, wenn `--output` eine Datei nennt.

```bash
faden backup env <backup folder> --only FADEN_BACKEND_SETTINGS_MASTER_KEY
```

| Option | Was sie tut |
|---|---|
| `--only NAME` | Zeigt nur die Zeile von `NAME`. Für mehr Zeilen wiederholen Sie die Option |
| `--output FILE` | Speichert in eine neue Datei, die nur Sie lesen können, statt sie anzuzeigen. Eine vorhandene Datei ersetzt der Befehl nie |
| `--key-file FILE` | Liest den Wiederherstellungsschlüssel aus dieser Datei |

Die `.env` enthält Schlüssel, und was der Befehl zeigt, bleibt im Verlauf des Terminals. Nehmen Sie deshalb lieber
`--only`, und löschen Sie eine gespeicherte Datei, sobald Sie fertig sind. Das Audit-Protokoll vermerkt, wer die
`.env` welcher Sicherung gelesen hat und ob sie gespeichert wurde, nie einen Wert. Läuft das Backend nicht, sagt der
Befehl, dass er das nicht vermerken konnte.

Ohne den Wiederherstellungsschlüssel lässt sich die Sicherung nicht öffnen. Was dann bei Langfuse hilft, steht unter [Schlüssel von Langfuse](rotating-keys.md#langfuse-keys).

## Das Schlüsselverzeichnis {#the-key-record}

Manche Schlüssel in der `.env` verschlüsseln Daten, die in den Datenbanken liegen:
`FADEN_BACKEND_SETTINGS_MASTER_KEY`, `FADEN_GATEWAY_ENCRYPTION_KEY`, `FADEN_MCP_ENCRYPTION_KEY`, das Pepper
`FADEN_BACKEND_CREDENTIAL_PEPPER` und jede Version der Provenance-Schlüssel für Hash und Wasserzeichen
(`FADEN_PROVENANCE_HASH_KEYS`, `FADEN_PROVENANCE_WATERMARK_KEYS`). Ein Schlüssel, der verloren geht oder durch einen
neuen ersetzt wird, öffnet nicht mehr, was er versiegelt hat. Damit das nicht aus Versehen geschieht, führt `faden`
ein **Schlüsselverzeichnis**, `.faden-keys.json`, neben der `.env` im Installationsordner, nur für Sie lesbar.

Es listet jeden dieser Schlüssel mit Namen und Fingerabdruck (die ersten 16 Hexziffern seines SHA-256), nie den
Schlüssel selbst, und den SHA-256 der `.env`, für die es geschrieben wurde. `faden` schreibt es erst, wenn es geprüft
hat, dass die Schlüssel in der `.env` die gespeicherten Daten öffnen: am Ende von `faden upgrade` und `faden deploy`,
durch `faden up`, wenn es noch keines gibt oder die `.env` außerhalb von `faden` geändert wurde (von Hand oder durch
die Wiederherstellung eines älteren `faden`), und durch `faden restore`, bevor es die alten Datenbanken löscht. Eine
Installation, die von einem alten Release aus aktualisiert wurde, bekommt die Schlüssel, die ihr fehlen, wie bisher
und danach ihr Verzeichnis.

Von da an legt kein `faden`-Befehl einen dieser Schlüssel an, ersetzt oder entfernt ihn. Nur `faden secrets rotate`
(siehe [Schlüssel erneuern](rotating-keys.md)) und der Umgang von `faden` selbst mit den Provenance-Schlüsseln
ändern sie, und das Verzeichnis folgt.

Die Dienste lesen die Schlüssel, die nur einen Wert haben, aus eigenen Dateien in `secrets/` im Installationsordner.
Bevor `faden` die Dienste startet, schreibt es diese Dateien aus der `.env`. Eine Datei enthält den Schlüssel, mit
dem die Dienste zuletzt gestartet sind. Deshalb schreibt `faden` keinen anderen Wert darüber, außer die `.env`
behält den Wert der Datei ebenfalls (als `..._PREVIOUS` während einer Erneuerung). Das gilt mit und ohne
Schlüsselverzeichnis. Eine Wiederherstellung darf die Schlüssel der Sicherung in die Dateien schreiben. Geht sie
zurück, legt sie die eigenen Schlüssel des Servers zurück.

| Sie sehen | Was Sie tun |
|---|---|
| **`Stopped before writing .env: it would create <KEY>, which the key record lists but .env lacks`** (oder **`replace <KEY>`**, **`remove <KEY>`**, **`remove version N of <KEY>`**) | Nichts wurde geändert. Nennt die Meldung eine Datei in `secrets/`, enthält diese Datei den verzeichneten Wert: Kopieren Sie ihren Inhalt als Wert des Schlüssels in die `.env`. Sonst nennt die Meldung die neueste Sicherung: Ihre `.env.bak` enthält den Schlüssel. Tragen Sie den Wert wieder in die `.env` ein und führen Sie den Befehl erneut aus. |
| **`secrets/<KEY> holds another value than .env has for <KEY>, and .env keeps that value nowhere else`**, bei einem Befehl, der die Dienste startet | Nichts wurde geschrieben. Die Datei enthält den Schlüssel, mit dem die Dienste zuletzt gestartet sind, und seither gespeicherte Daten sind mit ihm versiegelt. Die Zeile in der `.env` kam aus einer Sicherung von vor einer Schlüsselerneuerung oder hat einen neuen Wert bekommen. Kopieren Sie den Inhalt der Datei als Wert des Schlüssels in die `.env`. Verschieben Sie die Datei nur dann aus `secrets/`, wenn die `.env` den richtigen Wert enthält und keine gespeicherten
Daten den Wert der Datei mehr brauchen. Führen Sie den Befehl danach erneut aus. |
| **`--force-env writes .env anew, with new keys ...`**, bei `faden deploy --force-env` oder `faden up --env-gen` | Bei einer Installation mit Schlüsselverzeichnis abgelehnt. Nur wenn die Daten endgültig verloren sind und Sie neue Schlüssel wollen, entfernen Sie zuerst `.faden-keys.json` und führen Sie den Befehl dann erneut aus. |
| **`The keys in .env do not open the data they sealed ...`**, bei `faden up` (Exit-Code 1) | Die `.env` ist nicht die, mit der die Daten versiegelt wurden. Legen Sie die `.env` zurück, mit der sie versiegelt wurden, etwa die `.env.bak` einer Sicherung, und führen Sie `faden up` erneut aus: Die Daten sind, wie sie waren. Hat keine Sicherung diese `.env`, siehe [Wenn keine Sicherung die richtige .env hat](#when-no-backup-holds-the-right-env). |

`faden doctor` zeigt den Stand des Verzeichnisses (für die vorhandene `.env` geschrieben, noch keines, für eine
andere `.env` geschrieben oder nicht lesbar), ob die Schlüssel die gespeicherten Daten öffnen, und den Stand des
Sicherungsschlüssels.

Jede Sicherung enthält das Verzeichnis neben der `.env.bak` (als `.faden-keys.json`, mit ihrer Prüfsumme im
Manifest), und eine Wiederherstellung legt es mit der `.env` zurück. Eine Sicherung aus der Zeit vor Release 0.7.5
hat keines: Die Wiederherstellung schreibt es dann aus der wiederhergestellten `.env`, sobald die Schlüssel die
wiederhergestellten Daten öffnen.

Solange der `.env` ein Schlüssel fehlt, den das Verzeichnis nennt, oder sie einen anderen Wert davon hat, wird eine
Sicherung (`faden backup`, die nächtliche, die des Upgrades) weiterhin angelegt und aufbewahrt, entfernt aber keine
ältere: Sie sind vielleicht die einzigen, deren `.env.bak` den verzeichneten Wert noch enthält. Sie sagt das, nennt
die Schlüssel und die neueste Sicherung, die sie enthält, und `faden backup` endet mit Exit-Code 1, sodass die
nächtliche Sicherung als fehlgeschlagen erscheint. Tragen Sie den verzeichneten Wert aus dieser Sicherung wieder in die
`.env` ein; dann rotieren die Sicherungen wieder. Eine verschlüsselte Sicherung nennt die Schlüssel, die sie enthält,
mit ihren Fingerabdrücken im Klartext.

### Wenn keine Sicherung die richtige .env hat {#when-no-backup-holds-the-right-env}

Ältere Releases konnten einen Schlüssel ersetzen (`faden deploy --force-env`, `faden up --env-gen`, eine ältere
`.env` zurückgelegt), und was vorher mit dem Schlüssel versiegelt war, blieb in der Datenbank, für niemanden lesbar.
Die Schlüsselprüfung hält dann `faden upgrade` an, bevor es beginnt, und `faden up` und `faden deploy`, nachdem sie die
Dienste gestartet haben. Suchen Sie zuerst die `.env`, mit der diese Werte versiegelt wurden: Jede Sicherung enthält
eine (`.env.bak`), auch ältere. Hat keine sie, kann diese Werte niemand mehr öffnen, und Sie können sie endgültig
löschen:

```bash
faden secrets clear-unreadable
```

1. Der Befehl listet je Dienst, Schlüssel und Spalte auf, wie viele gespeicherte Werte sich mit keinem Schlüssel der
   `.env` öffnen lassen, und was das Löschen mit ihnen tut. Werte, die sich öffnen lassen, stehen nicht in der
   Liste und bleiben, wie sie sind.
2. Sie tippen **`clear <Anzahl>`**, mit der angezeigten Zahl, in einem Terminal. Es gibt kein `-y`, und er liest
   die Antwort nicht aus einer Pipe oder einem Skript: Ohne Terminal hält er an, bevor etwas geschieht. Alles andere
   ändert nichts.
3. Er legt eine verschlüsselte Sicherung an, die keine Rotation entfernt (ihre Art ist `kept`), sodass die Werte aus
   ihr noch zurückkommen können, wenn die richtige `.env` später auftaucht. Er braucht den Sicherungsschlüssel
   (`faden backup key create`); eine Sicherung, die unverschlüsselt herauskam, wird wieder entfernt, und nichts
   wird gelöscht.
4. Jeder Dienst löscht genau die Werte, die er aufgelistet hat, Zeile für Zeile, hinter der Wartungsseite; haben
   sich die Zahlen seit der Liste geändert, löscht er nichts. Die Dienste starten neu.
5. Er vermerkt das Löschen im Audit-Protokoll mit Schweregrad hoch: wer, wie viele Werte welcher Spalten und die
   Sicherung. Dieselbe Zeile geht in das Log des Backends, das die Logs in Grafana aufbewahren. Hält er mittendrin
   an (ein Dienst scheitert, oder er wird unterbrochen), nennt der Eintrag, was bis dahin gelöscht wurde, und warum
   er anhielt.
6. Er prüft die Schlüssel erneut, mit denselben Images, und jeder Dienst muss bestehen: Dann schreibt er das
   Schlüsselverzeichnis. Alles andere endet mit Exit-Code 1, und das Schlüsselverzeichnis wird nicht geschrieben.

Er nimmt die Images des `faden`, das ihn ausführt (heruntergeladen, wenn sie nicht auf dem Server liegen), und
funktioniert deshalb auch auf einer Installation, die noch ein früheres Release ausführt, und während das Backend
nicht startet.

Was das Löschen tut, und was Sie wieder eingeben:

| Gespeichert wo | Was mit einem Wert geschieht, den kein Schlüssel öffnet | Was Sie tun |
|---|---|---|
| API-Schlüssel der Anbieter (die Anbieter des Backends und die Kopie im Gateway) und die TLS-Einstellungen eines Anbieters (CA-Bündel, Client-Zertifikat und -Schlüssel) | Entfernt | Geben Sie sie beim Anbieter in der Konsole erneut ein |
| Die gespeicherten Geheimnisse der Konsole | Die Einstellung ist wieder nicht gesetzt. Die Anmeldegeheimnisse werden beim nächsten Start des Backends neu erzeugt: Alle werden abgemeldet, und API-Tokens, die mit dem alten Geheimnis signiert wurden, enden. Ein in der Konsole gespeichertes Passwort oder Token eines Dienstes fällt auf seinen Wert in der `.env` oder seinen Standard zurück | Geben Sie das Hugging-Face-Token erneut ein und laden Sie ein hochgeladenes TLS-Zertifikat mit Schlüssel erneut hoch; geben Sie die Passwörter und Tokens der Dienste erneut ein, die Sie in der Konsole gesetzt hatten. Das Token eines Ray-Clusters entsteht beim nächsten Abgleich neu: Starten Sie den Cluster neu, damit er es übernimmt |
| Die Zertifizierungsstelle der Maschinen und das Client-Zertifikat des Gateways | Gelöscht; das Backend legt bei seinem nächsten Start eine neue Stelle an und stellt das Zertifikat des Gateways neu aus | Nichts: Die Maschinen holen innerhalb einer Minute neue Zertifikate. Bis dahin ist der Modellverkehr über TLS unterbrochen |
| Die Ray-Zertifizierungsstelle eines Clusters | Gelöscht; eine neue entsteht, wenn ein Knoten des Clusters das nächste Mal ein Zertifikat anfordert | Starten Sie einen laufenden Ray-Cluster neu, damit er der neuen beitritt |
| Chats: Nachrichten, Zusammenfassungen, Gedächtnis, Dateinamen von Anhängen, Projektnamen | Durch einen leeren Wert ersetzt, mit dem aktuellen Schlüssel versiegelt: Die Nachricht liest sich leer, der Chat bleibt | Den Text bringt nur die aufbewahrte Sicherung mit der richtigen `.env` zurück |
| Die übrigen versiegelten Felder: Chat-Titel, Tool-Aufrufe und ihre Ergebnisse, Text von Anhängen, Beschreibungen und Anweisungen von Projekten, die Nachweise von Freigaben, Fehlertexte von Tool-Aufrufen | Entfernt | Wie oben |
| Die Schlüssel der Inhalts-Hashes blockierter Nachrichten | Gelöscht; beim nächsten Bedarf neu angelegt. Hashes mit dem alten Schlüssel passen nicht mehr | Nichts |
| Header und Umgebung von MCP-Servern | Entfernt: Der Server wird ohne sie aufgerufen | Geben Sie sie beim Server in der Konsole erneut ein |
| Werte einer Erweiterung (Geheimnisse der Anmeldeanbieter) | Gezählt und belassen | Fragen Sie den Support der Erweiterung |

An Chats angehängte Dateien werden hier weder geprüft noch gelöscht; sie bleiben, wie sie sind, auf der Platte.

| Sie sehen | Was Sie tun |
|---|---|
| **`Not confirmed: nothing was changed.`** | Tippen Sie genau `clear <Anzahl>` mit der angezeigten Zahl, oder lassen Sie es. |
| **`... the install has no backup key ...`** | Legen Sie ihn zuerst an: `faden backup key create`. |
| **`These values open with no key in .env, and clearing them would break the install`** | Nichts wurde geändert. Suchen Sie erneut die `.env`, mit der sie versiegelt wurden: Diese Spalten löscht kein Werkzeug. |
| **`... needs a terminal, to type the confirmation: nothing was changed.`** | Führen Sie ihn in einem Terminal aus (auch über SSH), nicht aus einem Skript oder mit umgeleiteter Eingabe. |
| **`The backup was not encrypted, so it was removed ...`** | Prüfen Sie den Sicherungsschlüssel: `faden backup key status`. Nichts wurde gelöscht. |
| **`... value(s) were cleared, the clearing is in the audit trail ... but the services did not all come back after clearing`** (Exit-Code 1) | Das Löschen ist erledigt und vermerkt, und das Schlüsselverzeichnis ist geschrieben; die danach neu gestarteten Dienste laufen nicht. Sehen Sie in `faden status` und `faden logs <service>` nach, beheben Sie, was sie zeigen, und führen Sie dann `faden up` aus. |
| **`The keys do not pass the check after clearing, so the key record was not written`** | Die Zeilen darunter nennen den Dienst und den Grund: ein Schlüssel, der etwas nicht öffnet, das geschrieben wurde, während er lief, oder eine Prüfung, die nicht laufen konnte. Führen Sie ihn erneut aus; was gelöscht wurde, steht im Audit-Protokoll und in der aufbewahrten Sicherung. |

## Wiederherstellen {#restore}

!!! warning "Wird noch getestet"
    Die Wiederherstellung wird noch getestet. Probieren Sie eine Wiederherstellung an einer Kopie des Servers aus,
    bevor Sie sich auf eine verlassen.

```bash
faden restore ~/fadenstack/backups/<time>
```

Der Befehl fragt nach einer Bestätigung (`-y` überspringt sie). Eine verschlüsselte Sicherung fragt zuerst nach
dem Wiederherstellungsschlüssel, außer er liegt noch auf dem Server (siehe
[Verschlüsselte Sicherungen](#encrypted-backups)): Dann verwendet die Wiederherstellung ihn.

Die Wiederherstellung entschlüsselt eine verschlüsselte Sicherung in `.restore-opened`, einen Ordner im
Installationsordner auf dem eigenen Datenträger des Servers. In den Ordner der Sicherung kommt nichts
Entschlüsseltes. Eine Sicherung auf einem NAS oder USB-Laufwerk bleibt also verschlüsselt. Unter Linux und macOS kann
nur der Benutzer, der `faden` ausführt, den Ordner lesen. Unter Windows bekommt er mit Python 3.12.4 oder neuer eine
Zugriffsliste für seinen Besitzer. Mit einem älteren Python hat er die Rechte des Installationsordners, wie die
`.env`. Bevor die Wiederherstellung nach dem Wiederherstellungsschlüssel fragt, prüft sie, ob auf diesem Datenträger
Platz für die verschlüsselten Dateien der Sicherung ist. Wenn nicht, nennt sie beide Größen und ändert nichts.

Die Wiederherstellung löscht die entschlüsselte Kopie, bevor sie endet, auch nach Strg+C. Unter Linux und macOS gilt
das auch für `kill` und ein geschlossenes Terminal. Ein `kill -9`, ein Absturz oder ein Stromausfall lassen den
Ordner liegen, unter Windows auch ein geschlossenes Konsolenfenster oder Stop-Process. Der nächste `faden`-Befehl
löscht ihn dann zuerst und meldet das. Kann er es nicht, nennt er den Ordner, damit Sie ihn entfernen. Für Kopien,
die ein früheres Release im Ordner `.opened` einer Sicherung hinterlassen hat, nennen `faden backup` und
`faden secrets status` den Befehl, der sie löscht.

Die Sicherung eines neueren Releases als das des `faden`, das sie wiederherstellt, wird abgelehnt, bevor etwas
geändert wird. Maßgeblich ist das Release, das die Sicherung enthält (angezeigt als **Backup of release …**), nicht
das `faden`, das sie angelegt hat. Eine Sicherung, die ihr Release nicht vermerkt (aus der Zeit vor 0.7.0), wird
nicht abgelehnt.

**Jede Datenbank, die die Sicherung enthält, wird genau die der Sicherung.** Was nach der Sicherung hinzukam, ist
danach weg, auch Tabellen, die ein neueres Release angelegt hat. Die Datenbanken werden zuerst neben den laufenden
wiederhergestellt, während die Installation weiterläuft; erst wenn jede Kopie vollständig ist, werden die Dienste
gestoppt und die Kopien an ihre Stelle gesetzt. Schlägt vorher etwas fehl, hat sich nichts geändert. Werden die
Dienste danach nicht gesund, kommt alles so zurück, wie es vor der Wiederherstellung war.

??? info "Was die Wiederherstellung tut, der Reihe nach"
    1. liest das Release, das die Sicherung enthält, und bricht ab, wenn es neuer ist als dieses `faden`. Bei einer
       verschlüsselten Sicherung liest sie es aus der lesbaren `backup.json`, das geschieht also, bevor nach dem
       Wiederherstellungsschlüssel gefragt wird;
    2. prüft bei einer verschlüsselten Sicherung den freien Platz im Installationsordner und öffnet die Sicherung dann
       dort mit dem Wiederherstellungsschlüssel (siehe oben);
    3. zeigt das Datum der Sicherung, das Release, das sie enthält, die `faden`-Version, mit der sie angelegt wurde,
       und was sie enthält;
    4. prüft die Datenbank-Dumps, die Volume-Archive, die Zertifikatsdateien, `.env.bak` (ab Release 0.5.0) und das
       Schlüsselverzeichnis (ab 0.7.5) gegen die Prüfsummen der Sicherung. Passt eine nicht, bricht sie ab;
    5. fragt nach einer Bestätigung (`-y` überspringt sie);
    6. prüft, ob Platz für eine Kopie der Datenbanken und der Volumes ist, die sie ersetzt (siehe unten), und bricht
       sonst ab;
    7. stellt jede Datenbank der Sicherung in eine neue neben der laufenden wieder her (`<name>__restore`), während
       die Installation weiterläuft. Die ganze Ausgabe von pg_restore steht in
       `~/fadenstack/logs/restore-<time>.log`. Ein Fehler beendet die Wiederherstellung hier: Die Kopien werden
       gelöscht, die laufenden Datenbanken und die Dienste wurden nicht angetastet;
    8. schaltet die Wartungsseite ein, stoppt alle Dienste außer dem Eingangstor (nginx) und Postgres und tauscht die
       Namen in einem Schritt: Jede laufende Datenbank wird zu `<name>__old`, jede Kopie bekommt ihren Namen;
    9. bewahrt eine Kopie der `.env`, der Volumes, die die Sicherung enthält, und der Zertifikatsdateien auf und setzt
       dann die der Sicherung ein (sofern nicht anders angegeben), mit ihrem Schlüsselverzeichnis;
    10. startet alles und wartet bis zu zehn Minuten, bis jeder Dienst gesund ist. Dann prüft sie, ob die
        Schlüssel der wiederhergestellten `.env` die wiederhergestellten Daten öffnen. Dazu liest sie einen gespeicherten
        Wert jeder Spalte, die sie versiegeln, und zeigt keinen. Eine Sicherung ohne Schlüsselverzeichnis bekommt
        jetzt eines, geschrieben aus der wiederhergestellten `.env`;
    11. erst dann löscht sie die `__old`-Datenbanken und die aufbewahrten Kopien, nimmt die Wartungsseite weg und
        meldet **Restore complete**. Danach kann eine Wiederherstellung nicht mehr zurückgehen;
    12. ab dem Tausch in Schritt 8 bis Schritt 11 geht sie nach einem Fehler in jedem Schritt zurück. Unter Linux und
        macOS tun das auch Strg+C, `kill`, Strg+\ und ein geschlossenes Terminal (nicht unter `nohup`). Unter Windows
        tun das Strg+C und Strg+Pause. Ein geschlossenes Konsolenfenster oder Stop-Process unter Windows, `kill -9` und
        ein Stromausfall beenden sie, ohne dass sie zurückgeht. Beim Zurückgehen stoppt sie die Dienste und setzt
        zurück, was die Wiederherstellung ersetzt hat, die Datenbanken zuletzt. Die Installation startet erst wieder,
        wenn all das zurück ist. Dann endet die Wiederherstellung mit einem Fehler, der nennt, warum sie zurückging.
        Konnte ein Teil nicht zurück, nennt der Fehler ihn und den Ordner mit den aufbewahrten Kopien. Die Dienste
        bleiben dann gestoppt: Setzen Sie zurück, was er nennt, und führen Sie dann `faden up` aus.

| Eine Wiederherstellung ersetzt | Eine Wiederherstellung behält |
|---|---|
| Jede Datenbank, die die Sicherung enthält, genau so, wie sie gesichert wurde | Datenbanken, die die Sicherung nicht enthält, etwa die eines Moduls, das nach der Sicherung eingeschaltet wurde |
| Die `.env` (nicht mit `--db-only` oder `--skip-env`) | Das Release, das die Installation ausführt: seine Programme und Dateien der Installation |
| Das Zertifikatsmaterial (nicht mit `--db-only`) | Modelle, Runtime-Images und die Maschinen |
| Die Volumes, die die Sicherung enthält (eine Sicherung mit `--include-volumes`) | Die Volumes, die die Sicherung nicht enthält |

Ein Modell, das nach der Sicherung heruntergeladen wurde, behält seine Dateien, verliert aber seinen Eintrag auf der
Seite Modelle. Wie Sie solche Dateien entfernen, steht unter [Zurückgehen](upgrading.md#going-back).

**Benötigter Platz.** Dort, wo Postgres seine Daten ablegt, Platz für eine Kopie jeder Datenbank: so viel, wie die
Datenbank jetzt belegt, oder das Zehnfache ihres Dumps, wenn das mehr ist, und dazu 1 GB oder ein Zehntel, je
nachdem, was mehr ist, als Reserve. Bei einer Sicherung mit Volumes außerdem Platz für eine Kopie dieser Volumes
neben der Installation. Sonst nennt die Wiederherstellung, wie viel sie braucht, und ändert nichts.

| Option | Was sie tut |
|---|---|
| `--verify-only` | Die Prüfsummen der Sicherung prüfen, nichts wiederherstellen |
| `--db-only` | Nur die Datenbanken wiederherstellen |
| `--skip-env` | Die aktuelle `.env` behalten |
| `--key-file PATH` | Den Wiederherstellungsschlüssel aus dieser Datei lesen, statt nach ihm zu fragen |
| `-y` | Nicht nachfragen |

!!! warning
    Eine Wiederherstellung ersetzt die aktuellen Datenbanken. Alles, was seit der Sicherung geschehen ist, geht
    verloren: Chats, Benutzer, Einstellungen, seitdem genehmigte Maschinen.

Eine Wiederherstellung kann das Release der Sicherung als das Release vermerken, das die Installation ausführt. Das
tut sie bei einer Installation aus den veröffentlichten Images, wenn sie die `.env` der Sicherung zurücklegt und die
Dienste danach gesund sind. Sie meldet dann `.env: restored (release X)` oder
`.env: restored, with its key record (release X)`, wobei X dieses Release ist. Mit einem neueren `faden` aktualisiert
`faden upgrade` sie dann erneut.

| Sie sehen | Was es bedeutet |
|---|---|
| **`Not enough room for the restore ...`** | Nichts wurde geändert. Machen Sie den genannten Platz frei, oder stellen Sie auf einem Server mit mehr Platz wieder her. |
| **`The restore failed: pg_restore failed for <database>`** | Nichts wurde geändert; die Installation läuft wie zuvor. Das genannte Log enthält die ganze Ausgabe von pg_restore. |
| **`The restored install did not become healthy ...`** | Alles ist so zurückgesetzt, wie es vor der Wiederherstellung war, und läuft wieder. Lesen Sie `faden logs <service>` für die genannten Dienste. |
| **`This backup is of release <X>, newer than this faden (<Y>): nothing was changed. Restore it with the faden of that release (or newer): <install command>`** | Installieren Sie das `faden`, das die Meldung nennt, und stellen Sie damit wieder her. |
| **`The keys in the restored .env do not open the restored data: ...`**, mit dem Schlüssel und den Spalten, die er nicht öffnet | Die Schlüssel der `.env` aus der Sicherung öffnen die damit wiederhergestellten Daten nicht. Alles ist so zurückgesetzt, wie es vor der Wiederherstellung war, und läuft wieder. Prüfen Sie, dass die `.env` in der Sicherung die ist, mit der die Daten versiegelt wurden (siehe [Das Schlüsselverzeichnis](#the-key-record)). |
| **`An earlier restore left <name>__old ...`** | Eine Wiederherstellung hat nach dem Tausch aufgehört, bevor sie die Datenbanken von vorher löschen konnte. Prüfen Sie diese; die Meldung nennt den Befehl, um sie zu löschen. Führen Sie dann die Wiederherstellung erneut aus. |

### Eine Sicherung prüfen {#check-a-backup}

Führen Sie ab und zu `faden restore --verify-only` mit einer Kopie einer Sicherung aus. Der Befehl zeigt Ihnen, ob
die Datenbank-Dumps, die Volume-Archive, die Zertifikatsdateien, `.env.bak` (ab Release 0.5.0) und das
Schlüsselverzeichnis (ab 0.7.5) vollständig und unverändert sind. Die Installation tastet er nicht an.

## Einen verlorenen Server neu aufbauen {#rebuild-a-lost-server}

Die Wiederherstellung wird noch getestet: Probieren Sie sie zuerst an einer Kopie des Servers aus (siehe
[Wiederherstellen](#restore)).

1. Installieren Sie mit `faden deploy` einen neuen Server mit dem Release, das die Sicherung enthält.
   `faden restore --verify-only` zeigt es als **Backup of release …** an (`release` in der `manifest.json` der
   Sicherung). Eine Sicherung, die vor 0.7.0 angelegt wurde, nennt nur die `faden`-Version, mit der sie angelegt
   wurde, und sagt das; bei der Sicherung eines Upgrades ist das das Release, das installiert wird, während die
   Daten die des Releases davor sind.
2. Kopieren Sie die Sicherung darauf und führen Sie `faden restore` mit ihrem Pfad aus, bei einer verschlüsselten
   Sicherung mit dem Wiederherstellungsschlüssel. Der neue Server verschlüsselt seine eigenen Sicherungen für den
   Schlüssel, den sein `faden deploy` angelegt hat.
3. Hat der neue Server eine andere Adresse, führen Sie auf jeder Maschine die Installationszeile aus seiner
   Konsole erneut aus, damit sich die Agenten mit ihm verbinden (siehe [GPU-Maschinen](machines.md)).
4. Führen Sie `faden runtime-images` aus, wenn die Maschinen Runtime-Images brauchen werden, die der Server noch
   nicht vorhält.
5. Cluster, die nach der Sicherung erstellt wurden, sind nicht darin enthalten, aber ihre Maschinen führen sie
   weiter aus. Übernehmen Sie sie, statt sie neu zu erstellen: siehe [Cluster übernehmen](taking-over.md).

Weil die Sicherung die Zertifizierungsstelle enthält, vertrauen Maschinen, die dem alten Server vertraut haben,
auch dem neuen.
