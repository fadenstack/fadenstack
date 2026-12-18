# Ihre Daten und Datenschutz {#your-data-and-privacy}

Fadenstack läuft auf dem eigenen Server Ihrer Organisation. Diese Seite beschreibt, was dort gespeichert wird, wer es sehen kann, wie personenbezogene Daten geschützt werden, wenn Ihre Organisation das eingerichtet hat, und was Ihre Organisation verlässt, wenn ein Modell bei einem externen Provider läuft.

## Was gespeichert wird, und wo {#what-is-kept-and-where}

Auf dem Server Ihrer Organisation:

- Ihr Konto;
- Ihre Chats: die Nachrichten, die Antworten und ihre Titel;
- Ihre Projekte mit ihren Einstellungen und Dateien;
- die Dateien, die Sie anhängen, und der Text, der daraus gelesen wurde;
- Zusammenfassungen langer Chats, von einer KI geschrieben, wenn Ihr Administrator sie eingeschaltet hat;
- Ihre Skills;
- Ihre Einstellungen im Chat, etwa die Denkstufe pro Modell;
- Nutzungsdaten: wann Sie welches Modell genutzt haben, wie viel Text hinein- und herausging und welche Tools liefen. Sie enthalten nicht, was gesagt wurde.

Die Nachrichten, die Antworten, die Zusammenfassungen langer Chats, die Chat-Titel, Projektnamen, -beschreibungen und -anweisungen, Dateinamen, die angehängten Dateien und der aus ihnen gelesene Text werden verschlüsselt gespeichert. Ohne den Schlüssel, mit dem sie verschlüsselt sind, startet der Server nicht. Chats aus der Zeit vor dem Upgrade Ihrer Organisation auf diese Version verschlüsselt das Upgrade. Das Nachdenken eines Modells wird gar nicht gespeichert.

Auf Ihrem eigenen Computer:

| | Seine Unterhaltungen | Ihre Anmeldung |
|---|---|---|
| **Der Browser-Agent** | Verschlüsselt in Ihrem Browser, nicht auf dem Server | Ebenfalls in Ihrem Browser, unverschlüsselt |
| **Die Office-Add-ins** | Verschlüsselt auf Ihrem Computer | Geschützt durch Windows |

Fadenstack bewahrt Ihre Chats auf, bis sie gelöscht werden. Siehe [Löschen](#deleting).

## Wer was sehen kann {#who-can-see-what}

| Wer | Was sie sehen |
|---|---|
| Sie | Ihre Chats, Projekte, Dateien und Skills |
| Kolleginnen und Kollegen | Keinen Ihrer Chats und keine Ihrer Dateien. Skills, die Sie mit ihnen teilen. Die Wissensdatenbank der Organisation teilen sich alle |
| Administratoren, in der Konsole | Dass ein Chat, ein Projekt oder eine Datei existiert (wer, wann), nicht Titel, Namen oder Inhalt. Größen und Typen Ihrer Dateien. Die Nutzung in Summen für Gruppen, nie Ihre allein; die Anfragen, die sie ansehen, nennen nicht, wer sie gesendet hat (siehe [Ihre Nutzung](#your-usage)). Welche Tools liefen und die Art eines Fehlers, nicht die Antwort des Tools. Wie oft personenbezogene Daten gefunden wurden, nicht die Daten selbst. Jeden Skill, auch private. Was sie sich in der Konsole ansehen, wird im Audit-Protokoll festgehalten |

Die Konsole zeigt Administratoren Ihre Unterhaltungen nicht. Die Personen, die den Server betreiben, haben jedoch den Schlüssel, mit dem die Chats verschlüsselt sind. Nutzen Sie den Chat deshalb wie die E-Mail Ihrer Organisation: privat gegenüber Kolleginnen und Kollegen, aber innerhalb der IT Ihrer Organisation.

## Schutz personenbezogener Daten {#personal-data-protection}

Ihre Organisation kann Fadenstack personenbezogene Daten wie Namen, E-Mail-Adressen, Telefonnummern oder Kontonummern in dem finden lassen, was Sie senden, und sie maskieren lassen, bevor sie ein Modell erreichen. Das legt Ihr Administrator in einer Richtlinie fest: ob es überhaupt aktiv ist, für welche Modelle und wonach gesucht wird. Es ist nicht immer aktiv. Siehe [Richtlinien und personenbezogene Daten](../administer/policies.md).

Wenn es aktiv ist, werden personenbezogene Daten auf eine von zwei Arten maskiert:

| Modus | Was mit personenbezogenen Daten geschieht |
|---|---|
| **Schwärzen** (`redact`) | Die Daten werden durch eine Bezeichnung wie `<PERSON>` ersetzt, bevor das Modell sie sieht, und kommen nicht zurück. Eine Antwort, die sie erwähnt, zeigt die Bezeichnung. |
| **Tokenisierung (reversibel)** (`tokenize_reversible`) | Die Daten werden auf dem Weg zum Modell durch einen Platzhalter wie `[PERSON_1]` ersetzt, und der echte Wert wird in der Antwort, die Sie sehen, wieder eingesetzt. |

??? info "Wenn die Prüfung nicht laufen kann"
    Wenn die Prüfung nicht laufen kann, entscheidet die Richtlinie: Ihre Nachricht wird nicht gesendet, sie wird trotzdem gesendet, oder sie geht stattdessen an eines der eigenen Modelle Ihrer Organisation.

!!! note "Die Erkennung ist nicht immer richtig"
    Personenbezogene Daten werden automatisch erkannt. Wie gut das gelingt, hängt von der Sprache und vom Aufbau des Textes ab: Tabellen, Listen, Code und kurze Fragmente sind schwieriger als ganze Sätze. In englischem Text findet die Erkennung die meisten personenbezogenen Daten, aber nicht alle; in deutschem oder anderssprachigem Text übersieht sie oft Namen und Orte. Sie kann auch Wörter maskieren, die keine personenbezogenen Daten sind. Geprüft wird nur Text: Ein Bild geht unverändert an das Modell, auch mit den personenbezogenen Daten, die es zeigt, und der Chat weist unter der Antwort darauf hin. Ihre Organisation kann Bilder stattdessen ablehnen lassen; dann wird die Nachricht nicht gesendet, und der Chat sagt, warum. Fügen Sie nichts ein, was Sie nicht weitergeben dürfen.

### Für einen Chat ansehen und verschärfen {#see-and-tighten-it-for-one-chat}

![Der Tab „Datenschutz“ mit „Mandanten-Standardwerte werden verwendet“, mit „Cloud-Ausgang“, „Lokaler Ausgang“, „Modus“ und „Fehleraktion“ sowie den gesuchten Arten personenbezogener Daten, jede mit einem Schloss, über „Entität hinzufügen“](../images/use/chat-privacy-tab.png)

1. Öffnen Sie mit dem Schraubenschlüssel neben dem Nachrichtenfeld den Tool-Bereich.
2. Wählen Sie **Datenschutz**.
3. Lesen Sie die oberste Zeile: **Mandanten-Standardwerte werden verwendet** (die Richtlinie Ihrer Organisation) oder **Sitzungsüberschreibung aktiv** (dieser Chat hat eigene Einstellungen).
4. Um in diesem Chat mehr zu schützen, ändern Sie eine Einstellung:

| Einstellung | Was sie bewirkt |
|---|---|
| **Cloud-Ausgang** | Schalten Sie ihn ein, um zu schützen, was an Modelle bei externen Providern geht |
| **Lokaler Ausgang** | Schalten Sie ihn ein, um zu schützen, was an die eigenen Modelle Ihrer Organisation geht |
| **Fehleraktion** | Wählen Sie, was geschieht, wenn die Prüfung nicht laufen kann |
| **Entität hinzufügen**, unter **Erkennungseinstellungen** | Fügt eine Art personenbezogener Daten hinzu, nach der gesucht wird |
| **Modus** | Wechselt zwischen **Schwärzen** und **Tokenisierung (reversibel)**, wenn Ihre Organisation es erlaubt |
| **Sitzungsüberschreibung löschen** | Es gelten wieder die Einstellungen Ihrer Organisation |

Sie können den Schutz nur strenger machen als die Richtlinie Ihrer Organisation, nie lockerer. Einstellungen, die die Richtlinie erzwingt, zeigen ein Schloss.

??? info "Im Browser-Agenten und in den Office-Add-ins"
    Im Browser-Agenten und in den Office-Add-ins zeigt ein Hinweis **Personenbezogene Daten geschützt**, wie viele Werte dem Modell vorenthalten wurden und welcher Art sie waren.

## Modelle bei externen Providern {#models-at-outside-providers}

Ihr Administrator kann neben den eigenen Modellen Ihrer Organisation auch Modelle anbieten, die bei einem externen Provider laufen, etwa bei OpenAI oder Azure. Wenn Sie eines davon wählen, geht alles, was das Modell für die Antwort braucht, an diesen Provider: Ihre Nachricht und ihre Bilder, die früheren Nachrichten des Chats, so viele hineinpassen, oder ihre Zusammenfassung, der Text Ihrer angehängten Dateien und der Dateien des Projekts, Projekt- und Skill-Anweisungen, Tool-Ergebnisse und Abschnitte aus der Wissensdatenbank. Personenbezogene Daten im Text werden vorher maskiert, wenn die Richtlinie das vorsieht; Bilder gehen unverändert. Es gelten dann die eigenen Bedingungen des Providers.

Die Modellliste zeigt nicht immer, wo ein Modell läuft. Wenn das für das, was Sie schreiben, wichtig ist, fragen Sie Ihren Administrator, oder wählen Sie ein Modell, von dem Sie wissen, dass es innerhalb Ihrer Organisation läuft. Siehe [Externe Provider](../administer/providers.md).

## Ihre Nutzung {#your-usage}

**Meine Nutzung**, im Menü hinter Ihrer Konto-Schaltfläche, zeigt, wie viel Sie genutzt haben: Ihre Tokens und geschätzten Kosten nach Tag oder Monat, nach Modell, Agent und Projekt, und die Limits, die für alle gelten. Unter **Ihre Daten** liefern **Als JSON herunterladen** und **Als CSV herunterladen** Ihre Daten: Ihre täglichen Zahlen, Ihre Einträge zu Anfragen (Zeit, Modell, Tokens, Kosten, Ergebnis; nie, was Sie geschrieben haben) und wann jemand Ihre Zahlen angesehen hat und warum.

- **Sie** sehen Ihre eigenen Zahlen.
- **Administratoren** sehen auf der Seite **Nutzung** Summen für Gruppen von mindestens fünf Personen, dort nie Ihre Zahlen allein. Der Reiter **Aktivität** eines Agenten zeigt die Zahlen dieses Agenten ohne Namen, wie wenige Personen ihn auch genutzt haben: Waren Sie in einem Zeitraum sein einziger Benutzer, sind diese Zahlen Ihre. Gehen Administratoren einer fehlgeschlagenen Anfrage nach, zeigt deren Eintrag nicht, wer sie gesendet hat.
- **Hat Ihre Organisation die personenbezogene Auswertung eingeschaltet**, steht das unter **Meine Nutzung**. Dann dürfen einige benannte Personen Ihre Zahlen ansehen, nach Tag oder nach Monat, jedes Mal mit Begründung. **Meine Nutzung** zeigt, wie oft das geschah; Ihr Download zeigt Datum und Grund jeder Einsicht, nicht, wer hineingesehen hat.

Ihre Zahlen werden so lange aufbewahrt, wie **Meine Nutzung** angibt (90 Tage, wenn Ihre Organisation nichts anderes gewählt hat), und mit Ihrem Konto gelöscht. Ihre Organisation verwendet sie für Kosten und Kapazität, nicht, um Ihre Arbeit zu beurteilen; hat sie Datenschutzhinweise für Beschäftigte, verlinkt **Meine Nutzung** darauf. Siehe [Nutzung und Datenschutz](../administer/usage-privacy.md).

Hält ein Limit eine Anfrage an, nennt die Meldung das Limit, etwa das Tageslimit der Instanz für Tokens. Fragen Sie Ihren Administrator, wenn Sie mehr brauchen.

## Tools und die Wissensdatenbank {#tools-and-the-knowledge-base}

- Ein Tool, das Ihr Administrator angebunden hat, erhält, was das Modell ihm übergibt, oft einen Suchbegriff oder Text aus Ihrer Unterhaltung. Ihr Administrator legt pro Dienst fest, wie personenbezogene Daten in diesen Aufrufen behandelt werden. Siehe [Tools im Chat](tools.md).
- Alles in der Wissensdatenbank der Organisation kann im Chat jeder Person auftauchen. Ihre angehängten Dateien und die Dateien Ihrer Projekte kommen nicht hinein. Siehe [Wissen](knowledge.md).

## Löschen {#deleting}

| Sie löschen | Was geschieht |
|---|---|
| **Einen Chat** | Er verschwindet sofort aus Ihrer Liste und lässt sich nicht zurückholen. Der Server behält ihn so lange, wie Ihre Organisation es eingestellt hat (30 Tage, wenn sie nichts anderes gewählt hat), und löscht ihn dann endgültig, mit seinen Dateien, seiner Zusammenfassung und dem, was sich der Assistent daraus gemerkt hat. |
| **Ein Projekt** | Es wird sofort endgültig gelöscht, mit seinen Dateien und allen seinen Chats und deren Dateien. |
| **Eine Datei unter Dateien eines Projekts** (**Entfernen**) | Sie wird sofort endgültig gelöscht. |
| **Ihr Konto** (ein Administrator löscht es) | Ihre Chats, Projekte, Dateien und das, was sich der Assistent gemerkt hat, werden mit ihm gelöscht, ebenso das, was Ihre Apps an den Server gemeldet haben: welche Tools wann liefen, und die Meldungen Ihrer Geräte. |
| Einen Chat im **Chatverlauf**, im Browser-Agenten | Er wird aus Ihrem Browser entfernt. |
| **Meine Daten entfernen…**, unter **Ihre Daten in diesem Browser** in den Einstellungen des Browser-Agenten | Die Chats, gespeicherten Prompts, Entscheidungen **Immer zulassen** und das Protokoll der Tool-Aufrufe, die für Sie in diesem Browser gespeichert sind, werden samt Schlüssel gelöscht, und Ihre Verbindung endet. **Alle meine Fadenstack-Daten in diesem Browser entfernen…** tut dasselbe für jede Fadenstack-App dort. **Meine Daten exportieren** speichert sie vorher als Datei. |

Muss etwas früher endgültig gelöscht werden, z. B. personenbezogene Daten, die Sie versehentlich eingefügt haben, wenden Sie sich an Ihren Administrator: Ein Chat, den er in der Konsole löscht, wird sofort gelöscht. Vorher erstellte Sicherungen enthalten ihn, bis sie ersetzt werden (die nächtlichen nach einer Woche).

## Links zu fadenstack.com {#links-to-fadenstackcom}

Die Anmeldeseite, **Über Fadenstack** (im Menü hinter Ihrer Konto-Schaltfläche), die Versionshinweise unter
**Updates**, die Fußzeile dieser Hilfeseiten und die Chat-Bereiche der Add-ins verlinken auf fadenstack.com. Ein
solcher Link teilt der Website mit, wo er angeklickt wurde (z. B. `ref=console-about`), und die Release-Linie
(`v=0.4`), damit Fadenstack zählen kann, wie seine Software genutzt wird. Er enthält nichts über Sie, Ihre
Organisation oder diesen Server, öffnet sich in einem neuen Tab und gibt die Adresse der Seite, von der Sie kommen,
nicht weiter. Gesendet wird nur etwas, wenn Sie einen anklicken.

Die Download-Links auf **Apps** führen zu der Seite, auf der eine App veröffentlicht ist (GitHub, der Chrome Web Store oder der Nextcloud-App-Store). Diese Seite sieht Ihre Adresse (IP), wie bei jedem Link; die Links senden keinen Referrer, sodass sie die Adresse des Servers Ihrer Organisation nicht erfährt. Der Server selbst liest die öffentliche Liste der Fadenstack-Apps einmal am Tag, wie die Liste der Releases, und sendet nichts über sich (siehe [Apps](apps.md)).

<span class="fs-enterprise" title="Erfordert Fadenstack Enterprise">Enterprise</span> Mit Enterprise können Administratoren die Links der Konsole entfernen (die Anmeldeseite, **Über Fadenstack**,
die Versionshinweise unter **Updates**): **Einstellungen → Erscheinungsbild → Show links to fadenstack.com**.

## Wenn es nicht funktioniert {#when-it-does-not-work}

| Sie sehen | Was Sie tun |
|---|---|
| **A PII policy is set for this workspace, but the PII module is not running.** | Die Richtlinie Ihrer Organisation verlangt die Prüfung auf personenbezogene Daten, und das Modul dafür ist ausgeschaltet. Es wurde nichts gesendet. Wenden Sie sich an Ihren Administrator. |
| **PII service unavailable and fail_action=block.** | Die Prüfung auf personenbezogene Daten konnte nicht laufen, und die Richtlinie Ihrer Organisation sieht vor, ohne sie keine Nachrichten zu senden. Versuchen Sie es später erneut; wenn es immer wieder passiert, wenden Sie sich an Ihren Administrator. |
| **The PII check took longer than its limit for this request …** | Der Text war zu lang, um ihn rechtzeitig zu prüfen; es wurde nichts gesendet. Senden Sie einen kürzeren Text, oder wenden Sie sich an Ihren Administrator, der die Prüfung schneller machen kann. |
| **The request is too large for the PII check …** | Der Verlauf oder das, was ein Tool zurückgab, ist mehr, als die Prüfung auf einmal liest; es wurde nichts gesendet. Beginnen Sie einen neuen Chat oder senden Sie weniger. |
| **Bilder werden nicht auf personenbezogene Daten geprüft, und Ihre Organisation sendet sie nicht ungeprüft.** | Die Richtlinie Ihrer Organisation lehnt Bilder ab, solange personenbezogene Daten geprüft werden. Es wurde nichts gesendet. Entfernen Sie das Bild (in einem Projekt auch unter **Dateien**) und senden Sie erneut, oder wenden Sie sich an Ihren Administrator. |
| Eine Antwort zeigt `<PERSON>` oder `[PERSON_1]`, wo ein Name stehen sollte | Der Name wurde maskiert, bevor er das Modell erreichte. Bei **Schwärzen** ist das so vorgesehen. Bei **Tokenisierung (reversibel)** sollte der Name wieder erscheinen; wenn nicht, wenden Sie sich an Ihren Administrator. |
| **Ihr Administrator hat nicht erlaubt, den PII-Modus für diesen Chat zu ändern.** | Ihre Organisation legt den Modus fest. Die anderen Einstellungen unter **Datenschutz** können Sie möglicherweise trotzdem ändern. |
| **… wird nicht angewendet. Wählen Sie den Modus erneut, um ihn anzuwenden.** | Der Modus, den Sie zuvor gewählt haben, wurde nicht wirksam. Wählen Sie ihn unter **Modus** erneut. |
