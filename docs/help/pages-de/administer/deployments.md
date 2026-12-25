# Bereitstellungen {#deployments}

Eine Bereitstellung ist ein Modell, das auf einem Ihrer Cluster läuft, in einer oder mehreren Kopien. Diese Seite
beschreibt, wie Sie ein Modell bereitstellen, die Seite einer Bereitstellung lesen, ändern, wie viele Kopien laufen
und wie die Engine sie ausführt, und was die Zustände und Meldungen bedeuten.

![KI-Infrastruktur → Deployments: jede Bereitstellung mit Modell, Cluster, Zustand, Kopien und Adresse, oben „Modell bereitstellen“ und in jeder Zeile Stoppen oder Starten und Löschen](../images/administer/deployments.png)

## Bevor Sie beginnen {#before-you-start}

- Ein Cluster, der läuft (siehe [Cluster](../operate/clusters.md)).
- Ein Modell: aus dem [Modell-Marktplatz](models.md) oder eines, das dieser Server bereits vorhält.

## Ein Modell bereitstellen {#host-a-model}

Beginnen Sie an einer dieser Stellen; alle öffnen denselben Dialog:

- **Bereitstellen** auf der Karte eines Modells unter **KI-Infrastruktur → Modell-Marktplatz**;
- **Modell bereitstellen** auf der Seite eines Clusters;
- **Modell bereitstellen** unter **KI-Infrastruktur → Deployments** (der Dialog beginnt dann mit dem Schritt
  **Modell**: Wählen Sie eines der Modelle, die dieser Server vorhält).

Dann:

![Der Schritt „Wo“ des Bereitstellungsdialogs: der Cluster mit seiner Passform und der Zahl der Kopien, für die er Platz hat, die Größe jeder Kopie (ein Anteil an einem Beschleuniger, 1 GPU oder 2 GPUs) und „Kopien“](../images/administer/host-where.png)

1. **Wo.** Wählen Sie den **Cluster**, die **Größe jeder Kopie** und wie viele **Kopien** laufen. Wählen Sie
   **Weiter**.

    ??? info "Mehr zur Größe einer Kopie"
        Die Größe ist ein Anteil an einem Beschleuniger, ein Beschleuniger oder mehrere (die Kopie wird dann auf
        sie aufgeteilt). Die Prüfung, ob das Modell passt, wählt eine Größe und sagt, für wie viele Kopien der
        Cluster Platz hat.

2. **Engine-Einstellungen.** Die vorgeschlagenen Einstellungen passen für die meisten Zwecke (siehe
   [Engine-Einstellungen](#engine-settings)). Ändern Sie hier die längste Unterhaltung, wenn die Benutzer längere
   brauchen. Wählen Sie **Weiter**.

    ![Der Schritt „Prüfen“ des Bereitstellungsdialogs: „Name der Bereitstellung“, „Im Chat anbieten als“, eine Übersicht über Modell, Cluster, Größe und Engine-Einstellungen, „Revision (optional)“ und „Bereitstellen“](../images/administer/host-review.png)

3. **Prüfen.** Prüfen Sie **Name der Bereitstellung** und **Im Chat anbieten als**. Wählen Sie
   **Bereitstellen**.

    ??? info "Mehr zu den Namen und zur Revision"
        Der **Name der Bereitstellung** besteht aus Kleinbuchstaben, Ziffern und Bindestrichen und erscheint in
        Listen und Logs. **Im Chat anbieten als** ist der Name, den die Benutzer im Chat auswählen und an der API
        verwenden. **Revision (optional)** legt einen Branch, ein Tag oder einen Commit auf Hugging Face fest.

Der Server lädt das Modell herunter, falls er es noch nicht hat, kopiert es auf die Maschinen und startet die
Kopien. Sie müssen im Dialog nicht warten: **Deployments** und die Seite der Bereitstellung zeigen, wie weit sie
ist. Wenn nicht jede Kopie in den gerade freien Speicher passt, sagt der Dialog das; die übrigen starten, sobald
andere Modelle Platz machen.

## Die Seite der Bereitstellung {#the-deployments-page}

![Die Seite einer Bereitstellung: Zustand „Aktiv“ mit 2 von 2 Kopien, „Letzte Meldung“, „Im Chat“ und die Wartezeit auf die Antwort mit „Ändern“, „Engine-Einstellungen“, „Maschinen“ und „Modelldateien“, oben „Skalieren“, „Jetzt prüfen“ und „Stopp“](../images/administer/deployment.png)

Öffnen Sie **KI-Infrastruktur → Deployments** und wählen Sie eine Bereitstellung. Die Seite zeigt:

| Teil | Was er zeigt |
|---|---|
| **Zustand** | Den Zustand der Bereitstellung (siehe [Zustände](#states)) und **Kopien (bereit / gewünscht)**. |
| **Cluster**, **Modell** | Den Cluster, auf dem sie läuft, und das Modell. |
| **Zuletzt geprüft**, **Letzte Meldung** | Was die Bereitstellung zuletzt gemeldet hat, in Worten. **Jetzt prüfen** sieht sofort nach, statt bis zur nächsten regulären Prüfung zu warten. Steht die Bereitstellung auf **Fehlgeschlagen**, fragt es zuerst den Cluster, ob Ray das Modell mit genau diesen Einstellungen ausführt oder gerade startet. Wenn ja, übernimmt es das Modell, ohne es neu zu starten. Sonst, und bei einem Bildmodell, beginnt der Start von vorn. |
| **Im Chat** | Den Namen, unter dem sie angeboten wird, oder „nicht angeboten: nur Endpunkt“. |
| **Eine Antwort muss beginnen innerhalb von** | Die Wartezeit auf die Antwort (siehe [Wartezeit auf die Antwort](#reply-wait)). |
| **Engine-Einstellungen** | Was gegenüber den Standardwerten der Engine geändert wurde. |
| **Maschinen** | Die Maschinen des Clusters und ihren Zustand. Welche Maschine welche Kopie ausführt, wird nicht angezeigt. |
| **Modelldateien** | Ob das Modell auf jeder Maschine liegt oder auf wie vielen, und eine Schaltfläche **Synchronisieren**. |
| **Endpunkte** | Die Adresse, unter der das Modell antwortet, sobald die erste Kopie bereit ist. |
| **Anfragen**, **Generierungsgeschwindigkeit**, **Zeit bis zum ersten Token**, **Anfragelatenz**, **Fehlgeschlagen** | Am Gateway gemessene Werte der letzten Minuten; weiter unten die Werte unter **Von der Engine gemeldet**. |
| **Protokolle** | Ein gemeinsames Protokoll aller Maschinen des Clusters, mit zwei Quellen: **Modellbereitstellung** (Kopien starten, werden bereit, stoppen) und **Engine (vLLM)** (was die Engine ausgegeben hat, auch warum ein Start fehlgeschlagen ist). Filtern Sie nach Stufe, Quelle und Maschine, oder suchen Sie; kopieren Sie die Zeilen, die die Filter zeigen, oder laden Sie sie herunter. |

## Im Chat anbieten {#offer-it-in-the-chat}

Eine Bereitstellung wird im Chat nur unter einem Namen angeboten, den jemand gewählt hat. Der
Bereitstellungsdialog schlägt einen vor. So legen Sie ihn fest oder ändern ihn:

1. Wählen Sie auf der Seite der Bereitstellung **Im Chat anbieten** (oder **Ändern** neben **Im Chat**).
2. Geben Sie den Namen unter **Im Chat anbieten als** ein, oder leeren Sie das Feld, damit das Modell nur über
   seinen Endpunkt erreichbar ist.
3. Wählen Sie **Speichern**.

Das Modell läuft weiter; nur sein Name ändert sich. Es erscheint innerhalb von ein bis zwei Minuten im Chat.
Bereitstellungen mit demselben Namen teilen sich die Anfragen: Jede Anfrage geht an eine von ihnen, die
funktionsfähig ist.

## Wartezeit auf die Antwort {#reply-wait}

Die Wartezeit auf die Antwort ist, wie lange eine Anfrage darauf wartet, dass ihre Antwort beginnt. Danach schlägt
die Anfrage fehl, und die Person kann sie erneut senden. Die Wartezeit beträgt 180 Sekunden, sofern Sie sie nicht
ändern:

1. Wählen Sie **Ändern** neben **Eine Antwort muss beginnen innerhalb von**.
2. Geben Sie 10 bis 1800 Sekunden ein, oder lassen Sie das Feld leer für den Standard des Gateways.
3. Wählen Sie **Speichern**.

Das Modell läuft weiter, während Sie das ändern.

??? info "Warum Antworten in die Zeitüberschreitung laufen"
    Ein ausgelastetes Modell hält neue Anfragen in seiner Warteschlange, bis es Platz hat, und sendet so lange
    nichts. Laufen Antworten häufig in die Zeitüberschreitung, braucht das Modell mehr Platz statt mehr Geduld:
    mehr Kopien oder mehr Speicher pro Kopie.

## Skalieren {#scale-it}

![Der Dialog „Skalieren“: „Kopien“, „Beschleuniger pro Kopie“, wie viel des Speichers jedes Beschleunigers die Engine belegt, und wie viele Kopien auf den Cluster passen](../images/administer/deployment-scale.png)

1. Wählen Sie auf der Seite der Bereitstellung **Skalieren**.
2. Legen Sie unter **Kopien** fest, wie viele Kopien laufen. Mehr Kopien bedienen mehr Anfragen gleichzeitig.
3. Legen Sie **Beschleuniger pro Kopie** fest: einen Anteil an einem Beschleuniger, 1, oder ab 2, um jede
   Kopie auf so viele aufzuteilen.
4. Wählen Sie **Anwenden**.

??? info "Mehr zu „Beschleuniger pro Kopie“"
    1 ist ein ganzer Beschleuniger. Mit weniger teilen sich Kopien einen Beschleuniger; mehr als 0,5 gibt jeder
    Kopie einen eigenen. Die Engine belegt denselben Anteil am Speicher des Beschleunigers (bei einem ganzen:
    80 %), und der Dialog zeigt, wie viel das ist.

    2, 4, 8 oder 16 teilen jede Kopie auf so viele Beschleuniger auf (Tensor-Parallelität), höchstens auf so
    viele, wie der Cluster hat. Ein Modell, das für einen Beschleuniger zu groß ist, braucht das. Bei Maschinen
    mit je einem Beschleuniger erstreckt sich eine Kopie dann über so viele Maschinen. Von einer ganzen Zahl zu
    einer anderen bleibt die Speichereinstellung der Engine, wie sie ist. Ein Bildmodell läuft immer auf einem
    Beschleuniger. Solange die Bilderzeugung ausgeschaltet ist, beantwortet es keine Anfragen (siehe
    [Die Bilderzeugung ist ausgeschaltet](models.md#image-generation-is-off)).

| Sie ändern | Was passiert |
|---|---|
| Die Zahl der Kopien | Die laufenden Kopien bedienen weiter Anfragen. Neue Kopien starten daneben; überzählige Kopien beenden ihre Anfragen und stoppen. Die Bereitstellung bleibt **Aktiv**, und **Letzte Meldung** sagt, was noch aussteht, z. B. „Serving on 1 of 2 copies; 1 more starting.“ |
| **Beschleuniger pro Kopie** | Jede Kopie startet mit ihrer neuen Größe neu. Das Modell ist nicht verfügbar, bis sie wieder laufen. |

??? info "Wenn Sie mehr Kopien verlangen, als passen"
    Der Dialog zählt die Beschleuniger des Clusters: „Jede Kopie belegt 1 Beschleuniger. Dieser Cluster hat 2,
    daher passen 2 Kopien, wenn sonst nichts darauf läuft.“ Werden mehr verlangt, starten die Kopien, die passen,
    und bedienen Anfragen, und die Seite sagt, warum die übrigen nicht starten können („… 1 cannot start: each
    copy needs 1 accelerator, and this cluster has 2, so 2 fit. Scale to 2, or add a machine to the cluster.“).

??? info "Eine Kopie braucht auch Speicher"
    Eine Kopie braucht sowohl ihren Anteil an einem Beschleuniger als auch den Beschleunigerspeicher, den ihre
    Engine anfordert. Hat eine Maschine den Anteil frei, belegt aber ein anderes Modell oder Programm den
    Speicher, versucht die neue Kopie immer wieder zu starten: **Letzte Meldung** bleibt bei „Serving on 1 of 2
    copies; 1 more starting.“, und das Protokoll **Engine (vLLM)** zeigt den Speicherfehler der Engine. Die
    bereits laufenden Kopien bedienen weiter Anfragen. Skalieren Sie wieder herunter, senken Sie den
    Beschleunigeranteil oder den Speicheranteil der Engine (beides startet jede Kopie neu), stoppen Sie eine
    andere Bereitstellung auf dieser Maschine, oder fügen Sie dem Cluster eine Maschine hinzu.

??? info "Wann eine Änderung der Kopienzahl jede Kopie neu startet"
    Eine Bereitstellung, die über die API so eingerichtet ist, dass sie sich zwischen einer niedrigsten und einer
    höchsten Zahl von Kopien selbst skaliert, startet jede Kopie neu, wenn sich diese Grenzen ändern.
    **Skalieren** in der Konsole legt immer eine feste Zahl fest.

    Eine Bereitstellung, die von einer früheren Fadenstack-Version gestartet wurde, startet jede Kopie einmal neu,
    wenn sich nach dem Upgrade zum ersten Mal die Zahl ihrer Kopien ändert. Danach bedienen die laufenden Kopien
    weiter Anfragen, wenn sich die Zahl ändert. Dazu braucht es aktuelle Agenten auf den Maschinen des Clusters
    und eine aktuelle Runtime; ohne sie startet jede Änderung jede Kopie neu.

## Engine-Einstellungen {#engine-settings}

![Der Schritt „Engine-Einstellungen“ des Bereitstellungsdialogs: „Optimiert für“ mit seinen vier Voreinstellungen, „Kontext und Speicher“, „Durchsatz“, „Was es kann“ und „Kompatibilität“, mit markierten empfohlenen Werten](../images/administer/host-engine.png)

Die Engine (vLLM) führt das Modell aus. **Engine-Einstellungen → Ändern** auf der Seite der Bereitstellung öffnet
denselben Editor wie der Bereitstellungsdialog. Mit *empfohlen* markierte Werte stammen aus dem Rezept des
vLLM-Projekts für das Modell, wenn es eines gibt, sonst aus Regeln für die Modellfamilie. Jeder Wert nennt den
Grund für den Vorschlag.

| Bereich | Einstellungen |
|---|---|
| **Optimiert für** | **Ausgewogen**, **Lange Dokumente**, **Viele Nutzer** oder **Wenig Speicher**. Eine Voreinstellung ändert nur die Einstellungen, um die es ihr geht. |
| **Kontext und Speicher** | **Längste Unterhaltung** (Prompt und Antwort zusammen), **Anteil am Beschleunigerspeicher**, **8-Bit-Kontextcache**. |
| **Durchsatz** | **Gleichzeitige Anfragen**, **Gemeinsame Prompt-Anfänge wiederverwenden**, **Lange Prompts aufteilen**. |
| **Was es kann** | **Tool-Aufrufe** und das zugehörige **Format**, **Denken getrennt anzeigen**, **Embeddings bereitstellen**. Ohne Tool-Aufrufe antwortet das Modell nur mit Text, und die im Chat angebotenen Tools (MCP-Tools, die Wissensdatenbank) werden nicht genutzt. |
| **Kompatibilität** | **Graph-Erfassung überspringen**, **Eigenen Code des Modells ausführen**. Schalten Sie Letzteres nur für Herausgeber ein, denen Sie vertrauen: Es führt Python-Code aus dem Repository des Modells auf Ihren Maschinen aus. Auf einem Mac ist dieser Schalter aus und gesperrt: Dort führt keine Einstellung den eigenen Code eines Repositorys aus. Ein Modell, dessen Dateien Code mitbringen, wird dort beim Start abgelehnt. Der Status der Bereitstellung nennt den Grund, meist mit der Datei. Als Code gilt jede `.py`- oder `.pyc`-Datei, auch in Unterordnern, sowie ein Schlüssel `auto_map` in einer `*config.json`-Datei. Auch ein Schlüssel `model_file` in der `config.json` auf oberster Ebene zählt dazu. |
| **Alle vLLM-Einstellungen** | Jede Einstellung der Engine-Version, die der Cluster verwendet, durchsuchbar, und **Weitere Flags als Text** für alles andere. Alles, was aus dem Befehl ausbrechen könnte, wird abgelehnt. `--prefix-caching-hash-algo` bietet nur SHA-256-Hashes an. Die Ladeformate `ipc_cache` und `modelexpress` werden abgelehnt. Das gilt auch für `shm` (Shared Memory) bei `--mm-processor-cache-type`. |
| Eine Vorschau | Die Einstellungen, als vLLM-Flags dargestellt. |

Wer eine Bereitstellung bearbeiten darf, kann die Einstellungen setzen, die die Engine abstimmen, etwa Speicher,
Batching, Parallelisierung und Quantisierung. Dasselbe gilt für Einstellungen, deren Wert der Server prüft. Jede
andere Einstellung braucht einen Administrator (Superuser), und die Konsole sperrt sie für alle anderen. Das gilt auch
für Einstellungen, die eine spätere vLLM-Version hinzufügt, bis sie geprüft sind. Ebenso gilt es für die
Einstellungen, die jeden Prompt in das Log der Engine schreiben, etwa das Protokollieren von Anfragen oder die
Log-Stufe DEBUG. Das Log enthält dann personenbezogene Daten. Weder die [Aufbewahrungsfrist des
Anfrageprotokolls](usage-privacy.md#retention-and-erasure) noch der Export der Daten einer Person erfasst es.

Speichert ein Administrator eine Bereitstellung, hält der Server für jede Einstellung, die nur Administratoren setzen
dürfen, eine Freigabe fest. Sie gilt für genau diesen Wert und hält fest, wer gespeichert hat und wann. Andere können
die Bereitstellung dann speichern und eine solche Einstellung entfernen, aber keine hinzufügen oder ändern. Nach dem
Upgrade auf 0.7.4 hat eine zuvor gespeicherte Bereitstellung mit solchen Einstellungen keine Freigabe. Bedient sie
Anfragen, tut sie das weiter, als **Eingeschränkt**. Sie startet und übernimmt nichts mehr, auch nicht nach einem
Stopp oder Neustart des Clusters, bis ein Administrator sie speichert oder die Einstellungen entfernt sind. Speichert
jemand anderes sie mit diesen Einstellungen, wird das abgelehnt, und die Meldung nennt sie. Ein Hinweis in der Konsole
nennt jede solche Bereitstellung mit ihren Einstellungen. Für ein Modell, das Fadenstack von einem laufenden Cluster
übernommen hat, gilt dasselbe.

Führt ein Speichern in der Konsole zu neuen Freigaben, nennt die Konsole vorher die betroffenen Einstellungen und
speichert erst nach **Freigeben und speichern**.

??? info "Warnungen und der Speicheranteil"
    Vor einer Einstellung, mit der das Modell nicht starten wird, erscheinen Warnungen: eine Unterhaltung, die
    länger ist, als das Modell unterstützt oder als in den Speicher passt, ein Speicheranteil über 95 %, ein
    Tool-Format bei ausgeschalteten Tool-Aufrufen oder der eigene Code des Modells.

    Der Speicheranteil lässt sich unter den Anteil am Beschleuniger senken, der unter **Skalieren** festgelegt
    ist, aber nie darüber anheben; ein höherer Wert wird begrenzt, und der Dialog sagt das.

!!! warning
    **Speichern und neu starten** startet jede Kopie mit den neuen Einstellungen neu. Frühere Kopien
    beantworten Anfragen, bis sie ersetzt sind. In dieser Zeit steht unter **Letzte Meldung** zum Beispiel
    „Serving on 1 copy while the copies restart with the new settings.“ Antwortet keine Kopie mehr, steht die
    Bereitstellung auf **Wird gestartet** und zeigt 0 Kopien. Das Gateway schickt ihr dann keine Anfragen, bis
    wieder eine Kopie läuft. Eine Bereitstellung, die über die API so eingerichtet ist, dass sie sich bis auf
    0 Kopien selbst skaliert, behält ihre Kopienzahl und bekommt weiter Anfragen. Eine Anfrage startet dann
    eine Kopie. Startet eine Kopie nicht, nennt die Seite den Grund, und Sie können die Einstellungen
    zurücksetzen.

## Stoppen, starten und löschen {#stop-start-and-delete}

- **Stopp** auf der Seite der Bereitstellung nimmt die Kopien von den Maschinen und gibt ihre Beschleuniger frei;
  bei einem großen Modell kann das einige Minuten dauern. Die Bereitstellung behält ihre Einstellungen. **Start**
  lädt sie wieder.
- **Löschen** in den Aktionen der Zeile unter **Deployments** stoppt sie und entfernt sie aus ihrem Cluster. Sie
  verschwindet sofort aus der Liste; ihr Name ist wieder frei, sobald ihr Modell vom Cluster genommen ist,
  meist innerhalb einer Minute, und ebenso lässt sich dann ihr Cluster löschen. Das Modell bleibt auf diesem
  Server unter **Modell-Marktplatz → Auf diesem Server**, sodass es ohne erneuten Download wieder bereitgestellt
  werden kann.

## Zustände {#states}

| Zustand | Bedeutung |
|---|---|
| **In Warteschlange** | Wartet darauf, angewendet zu werden, z. B. bis ihr Cluster läuft. |
| **Modell wird kopiert** | Der Server lädt das Modell bei Bedarf herunter und kopiert es dann auf die Maschinen. |
| **Wird gestartet** | Die Kopien starten und laden das Modell. |
| **Aktiv** | Mindestens eine Kopie bedient Anfragen. |
| **Eingeschränkt** | Einige Kopien bedienen Anfragen, andere sind nicht gestartet oder fehlerhaft. Das Modell ist weiterhin nutzbar. |
| **Wird gestoppt**, **Gestoppt** | Wird gestoppt oder ist gestoppt. |
| **Fehlgeschlagen** | Sie ist nicht gestartet, oder sie lief und fiel dann aus: Ray hat ihre Kopien aufgegeben, oder eine Änderung ließ sich nicht anwenden. Sie bekommt keine Anfragen. **Letzte Meldung** und das Protokoll nennen den Grund. |
| **Entfernt** | Gelöscht. |

!!! note
    Eine fehlgeschlagene Bereitstellung kann noch Beschleunigerspeicher belegen. Nach einer fehlgeschlagenen
    Änderung läuft die Version davor womöglich weiter, auch wenn sie keine Anfragen bekommt. **Stopp** gibt den
    Speicher frei.

## Wenn es nicht funktioniert {#when-it-does-not-work}

| Sie sehen | Was Sie tun |
|---|---|
| **„Start failed: … Not tried again: this error comes back on every attempt.“** | Der Start der Engine ist an einem Fehler gescheitert, der bei jedem Versuch wiederkäme. Das sind etwa Gewichte, die sie nicht laden kann, oder eine Einstellung, die sie ablehnt. Die Meldung erscheint nur, bis eine Kopie dieser Version Anfragen bedient hat. Wählen Sie **Fehler anzeigen**, um die Zeilen im Protokoll zu sehen. Meist passt das Modell nicht in den Speicher des Beschleunigers, oder es braucht ein Zahlenformat, das die Karte nicht unterstützt. Beheben Sie die Ursache (bei Speicher: eine kürzere **Längste Unterhaltung** oder den **8-Bit-Kontextcache**), und speichern Sie dann die Änderung oder wählen Sie **Jetzt prüfen**: Der Start beginnt von vorn. |
| **„A start failed: … Ray is trying again.“** | Ein Fehler, der vorübergehen kann, etwa Speicher, der noch nicht frei ist, oder eine Zeitüberschreitung. Hat eine Kopie dieser Version Anfragen bedient, kann es auch ein Fehler sein, der bei jedem Versuch wiederkäme. Der Cluster versucht es weiter; **Fehler anzeigen** zeigt die Zeilen im Protokoll. |
| **„A start failed. Ray is trying again.“** (ohne Grund) | Der gefundene Fehler stammt nicht vom Start der Engine, etwa der Fehler einer Chat-Anfrage. Der Cluster versucht es weiter. Lesen Sie ihn unter **Fehler anzeigen**. |
| **„The model was sent to the cluster and its answer did not come back. Checking whether it runs before sending it again.“** (**Wird gestartet**) | Warten Sie bis zu 20 Minuten. Bei jeder regulären Prüfung fragt der Server den Cluster, ob Ray dieses Modell mit genau diesen Einstellungen ausführt. Wenn ja, übernimmt der Server es, ohne es neu zu starten. Fehlt das Modell oder läuft es mit anderen Einstellungen, sendet er es erneut. Bleibt 20 Minuten lang eine Antwort aus, steht die Bereitstellung auf **Fehlgeschlagen**. |
| **„serve.run(faden-…) failed: its answer did not come back, and the cluster could not say within 20 minutes whether the model runs.“** | Das Modell läuft womöglich trotzdem, darum sendet der Server es nicht von selbst erneut. Wählen Sie **Jetzt prüfen**. Es fragt zuerst den Cluster. Führt Ray das Modell mit diesen Einstellungen aus oder startet es gerade, wird es übernommen, ohne neu zu starten. Sonst beginnt der Start von vorn. |
| **„1 of 2 copies serve; the others failed to start: …“** (**Eingeschränkt**) | Das Modell läuft auf weniger Kopien als verlangt. Lesen Sie den Grund, und skalieren Sie dann herunter, geben Sie Speicher frei oder korrigieren Sie die genannte Einstellung. |
| **„… Ray has not found room for it yet -- another deployment may be using the accelerators it needs.“** | Stoppen Sie eine andere Bereitstellung auf dem Cluster oder skalieren Sie sie herunter, oder fügen Sie eine Maschine hinzu. |
| Die Bereitstellung wartet, während der Server das Modell herunterlädt, und zeigt dann einen Download-Fehler | Zum Beispiel bei einem zugangsbeschränkten Modell ohne Hugging-Face-Token oder einem falsch geschriebenen Repository. Beheben Sie das (siehe [Modelle](models.md#gated-models-and-the-hugging-face-token)) und wählen Sie **Erneut versuchen** unter **Modell-Marktplatz → Auf diesem Server**. Die Bereitstellung übernimmt das Modell, sobald es da ist. |
| Sie läuft, ist aber nicht im Chat | Sie hat keinen Chat-Namen: **Im Chat** zeigt „nicht angeboten: nur Endpunkt“. Wählen Sie **Im Chat anbieten**. |
| Antworten schlagen fehl mit **„The model did not start its reply within … s; it may be busy.“** | Das Modell war länger ausgelastet, als die Wartezeit auf die Antwort erlaubt. Fügen Sie Kopien hinzu, geben Sie jeder Kopie mehr Speicher oder erhöhen Sie die Wartezeit. |
| **„… is not a cryptographic hash, so requests could share cached text …“** beim Speichern | Die Einstellungen enthalten einen xxHash-Wert, den der Server nicht mehr annimmt. Ein früher gespeicherter Wert ist ausgegraut. Wählen Sie unter `--prefix-caching-hash-algo` **Standard (sha256)** oder `sha256_cbor` und dann **Speichern und neu starten**. |

Mehr zu Fehlern und Logs: [Fehler und Logs](../operate/failures.md).
