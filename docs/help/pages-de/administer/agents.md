# Agenten und Add-ins {#agents-and-add-ins}

Ein Agent ist der Assistent in einer anderen Anwendung: die Seitenleiste des Fadenstack-Browser-Agenten für
Chrome oder der Aufgabenbereich des Add-ins für Word, Excel, PowerPoint oder Outlook. Die Anwendung bringt die
Tools mit (die Seite lesen, ein Formular ausfüllen, eine Zelle schreiben); Fadenstack entscheidet, wer den
Agenten nutzen darf, welches Modell antwortet und welche Tools der Anwendung er ausführen darf. Sie richten pro
Anwendung einen Agenten ein und gewähren ihn den Teams, die ihn haben sollen.

Was Benutzer mit den Agenten tun, ist in [Der Browser-Agent](../use/browser-agent.md) und
[Office-Add-ins](../use/office-add-ins.md) beschrieben.

![Agenten → Agenten: jeder Agent mit Adresse, Beschreibung, Status (Veröffentlicht oder Stillgelegt), aktiver Version und wann er geändert wurde, oben „Neuer Agent“](../images/administer/agents.png)

## Bevor Sie beginnen {#before-you-start}

- **Die Anwendung** ist für Ihre Benutzer installiert (siehe [Die Anwendungen installieren](#install-the-applications)).
- **Ein Modell**, mit dem der Agent antwortet: eine Ihrer eigenen Bereitstellungen oder das Modell eines
  externen Providers. Alles, was eine Person fragt, und die Seite oder das Dokument, das der Agent dafür liest,
  geht an dieses Modell; wählen Sie es also mit derselben Sorgfalt wie für den Chat (siehe
  [Was die Organisation verlässt](providers.md#what-leaves-the-organisation)).
- **Eine Gruppe** mit den betreffenden Personen (**Zugriffskontrolle → Gruppen**) oder die Personen selbst: Ein
  Agent wird Personen und Gruppen gewährt und allen anderen verweigert.

## Den Agenten erstellen {#create-the-agent}

![Neuer Agent mit Chrome unter „Von einer App ausgehen“: der Name, die Adresse browser-assistant, das noch zu wählende Modell, „Wer ihn nutzen darf“ und „Sofort veröffentlichen“ angehakt](../images/administer/new-agent.png)

1. Öffnen Sie **Agenten → Agenten** und wählen Sie **Neuer Agent**.
2. Wählen Sie unter **Von einer App ausgehen** die Anwendung: **Chrome**, **Microsoft Word**,
   **Microsoft Excel**, **Microsoft PowerPoint** oder **Microsoft Outlook**. Ihre Definition wird ausgefüllt:
   die Anweisungen, die Tools, die die Anwendung mitbringt, mit ihren Klassen, und die Begrüßung.
3. Behalten Sie die **Adresse** bei. Nach ihr fragt die Anwendung, und sie lässt sich später nicht ändern:

    | Anwendung | Adresse |
    |---|---|
    | Chrome | `browser-assistant` |
    | Word | `word-assistant` |
    | Excel | `excel-assistant` |
    | PowerPoint | `powerpoint-assistant` |
    | Outlook | `outlook-assistant` |

4. Wählen Sie das **Modell**. Es ist Pflicht: Die Anwendungen überlassen die Wahl des Modells dem Agenten, und
   ohne Modell kann der Agent nicht antworten.
5. Geben Sie unter **Wer ihn nutzen darf** einen Teil eines Gruppennamens oder eine E-Mail-Adresse ein und
   wählen Sie den Eintrag aus.
6. Setzen Sie das Häkchen bei **Sofort veröffentlichen**, um den Agenten diesen Personen sofort bereitzustellen.
   Ohne Häkchen beginnt er als Entwurf, den nur seine Betreuer nutzen können.
7. Wählen Sie **Erstellen**.

Die Seite des Agenten öffnet sich. Sein Status in der Liste ist **Entwurf**, **Veröffentlicht** oder
**Stillgelegt**.

## Die Seite des Agenten {#the-agents-page}

![Die Seite des Word-Assistenten auf dem Reiter „Definition“: die Reiter Definition, Versionen, Apps, Zugriff, Skills und Aktivität, oben Bearbeiten und Stilllegen, die Anweisungen und das Modell](../images/administer/agent-definition.png)

| Reiter | Was er enthält |
|---|---|
| **Definition** | Die Version, die Benutzer erhalten: **Anweisungen**, **Modell**, **Wissen** (Sammlungen, die er durchsuchen darf), **Server-Tools** (**Wie im Chat**, **Nur diese** oder **Keine**), **Lokale MCP-Server** (mit **Erweitert** → **Unverschlüsseltes HTTP im lokalen Netz erlauben**), **Lokale Skills**, **Host-Tools** (die Tools der Anwendung und ihre Klassen), **Freigabestufen** (der Tool-Modus, in dem Unterhaltungen beginnen, und der höchste), **Darstellung** (Begrüßung und vorgeschlagene Prompts) und **Datenschutz**. |
| **Versionen** | Jede Version. Mit **Veröffentlichen** eine Version veröffentlichen, mit **Zurücksetzen** zu einer früheren zurückkehren, unter **Änderungen** die Unterschiede sehen. |
| **Zugriff** | **Wer ihn nutzen darf**, die Liste **Ausgeschlossene Personen** <span class="fs-enterprise" title="Erfordert Fadenstack Enterprise">Enterprise</span> und seine **Betreuer** (mit Enterprise: **Betreuer und Prüfer** <span class="fs-enterprise" title="Erfordert Fadenstack Enterprise">Enterprise</span>). **Zugriff prüfen** zeigt, ob eine Person den Agenten nutzen darf, und warum. |
| **Skills** | Die Skills der Organisation, die in die Chats des Agenten kommen, ohne dass jemand sie auswählt: die allen zugewiesenen und die diesem Agenten zugewiesenen. Für alle, die den Agenten verwalten. |
| **Aktivität** | Die Nutzung des Agenten über 7, 30 oder 90 Tage, nach Tag: Anfragen, Fehler, Tokens, Benutzer und Unterhaltungen, nur Zahlen, nie Inhalte. Ein Tag zeigt nur Zahlen, wenn **Nutzung** den Agenten zeigt: ein abgeschlossener Tag, an dem mindestens fünf Personen ihn genutzt haben (die [Mindestgruppengröße](usage.md#the-minimum-group-size)). Andere Tage sind Lücken, und der Reiter sagt, wie viele. Die Summen zählen die angezeigten Tage zusammen und enthalten Ihre eigene Nutzung. Benutzer und Unterhaltungen sind der höchste Wert eines Tages, eine Untergrenze. **Was die Anwendungen gemeldet haben, nach Art** zählt die Ereignisse aller, Ihre eingeschlossen: ausgeführte Tools, Zustimmungen, angebundene lokale MCP-Server, unverschlüsseltes HTTP ein- oder ausgeschaltet, Sitzungsstatistiken. Eine Art zählt an einem abgeschlossenen Tag nur, wenn mindestens fünf Personen sie gesendet haben. **Was Ihre Anwendungen gemeldet haben** listet Ihre eigenen Ereignisse einzeln. **Angemeldete Geräte**, jedes mit dem, was seine Anwendung zuletzt über es gemeldet hat (siehe [Was ein Gerät meldet](#what-a-device-reports)). Er nennt niemanden außer Ihnen. Das Gerät einer anderen Person erscheint ohne die Person, ohne den Gerätenamen und ohne jede Zeit. Sein Bericht listet weiterhin die lokalen MCP-Server, die es lädt: Namen, Dateinamen der Programme und SHA-256. Ein Betreuer kann das Gerät einer anderen Person trotzdem abmelden. Ihre eigenen Einträge erscheinen vollständig. |
| **Apps** | Was die Anwendungen mitbringen, verglichen mit der Version des Agenten (siehe [Wenn eine Anwendung neue Tools mitbringt](#when-an-application-brings-new-tools)). |

??? info "Mehr zu Server-Tools"
    **Nur diese** nimmt Namen oder Muster (`mcp.github.*`, `knowledge_search`, `current_time`,
    `get_available_tools`); **Keine** führt nichts auf. Die Begrenzung gilt für jedes Tool, das das Gateway für den
    Agenten ausführt: MCP-Tools, die Wissenssuche, an die Unterhaltung angehängte Dateien und die System-Tools. Ein
    Tool außerhalb davon wird nicht angeboten, von der Tool-Suche nicht gefunden und mit einem Fehler abgelehnt,
    wenn das Modell (oder Text, den die Anwendung einspeist) es trotzdem nennt. Die eigenen Tools der Anwendung
    (**Host-Tools**) und die Dateien eines Skills, den der Agent nutzt, bleiben unberührt.

??? info "Mehr zu lokalen MCP-Servern"
    **Lokale MCP-Server**: **Nicht erlaubt** (die Voreinstellung) beschränkt den Agenten auf die Tools des Servers
    und die Tools der Anwendung, die seine Version unter **Host-Tools** nennt. Eine Version, die keine nennt, hält
    nichts zurück, doch dann ist jedes Tool der Anwendung nicht eingestuft. **Erlaubt** lässt ihn MCP-Server auf
    dem Computer der Person einbinden, und auch deren Tools sind nicht eingestuft. Außerhalb von
    [Bypass](policies.md#bypass) fragt ein nicht eingestuftes Tool vor jedem Aufruf, und **Nur lesen** bietet es
    nicht an.
    Personen im **Entwicklermodus** (siehe
    [Benutzer, Gruppen und Rollen](users.md#developer-mode)) dürfen sie in jedem Fall einbinden.

    **Erweitert** → **Unverschlüsseltes HTTP im lokalen Netz erlauben** ist in der Voreinstellung aus. Ohne diese
    Einstellung erreicht die Anwendung die MCP-Server einer Person über https oder auf ihrem eigenen Computer. Mit
    ihr darf die Anwendung einen Server auch über unverschlüsseltes HTTP unter einer Adresse im lokalen Netz
    erreichen, sobald die Person das für den Server einschaltet und eine Warnung bestätigt. Jeder im Netz kann
    lesen und ändern, was zu einem solchen Server geht und von ihm kommt: die Tool-Aufrufe, ihre Argumente und ihre
    Ergebnisse, die Inhalte von Dokumenten enthalten können. Nutzen Sie es nie mit Geheimnissen: Über
    unverschlüsseltes HTTP lehnt die Anwendung einen Server ab, der einen Schlüssel oder eine Anmeldung braucht. Der
    **Entwicklermodus** setzt diese Einstellung nicht außer Kraft. Schaltet eine Person unverschlüsseltes HTTP für
    einen Server ein oder aus, hält das Audit-Protokoll unter **Logs → Audit** das innerhalb von Minuten fest. Der
    Eintrag (`agent.local_mcp.plain_http`) nennt, wer es war, Schema, Host und Port des Servers und ob ein oder aus.
    Der Reiter **Aktivität** zeigt nur, wie oft das geschah.

??? info "Mehr zu lokalen Skills"
    **Lokale Skills**: **Nicht erlaubt** (die Voreinstellung) beschränkt den Agenten auf die Skills Ihrer
    Organisation. Die Skills, die eine Person auf ihrem eigenen Gerät hat, bleiben aus.
    **Erlaubt** lässt die Anwendung auch diese Skills nutzen, neben denen Ihrer Organisation. Sie sind als nicht
    geprüft gekennzeichnet, weil niemand in Ihrer Organisation sie geprüft hat; Skripte darin laufen nie. Personen
    im **Entwicklermodus** (siehe [Benutzer, Gruppen und Rollen](users.md#developer-mode)) dürfen sie in jedem
    Fall nutzen. Die Einstellung sagt der Anwendung nur, was sie darf. Die Skills liegen auf dem Gerät der Person,
    nicht auf dem Server; nutzt das Modell einen, wird sein Text Teil der Unterhaltung, wie jede andere Nachricht.

??? info "Mehr zu den Skills eines Agenten"
    ![Der Reiter „Skills“: „Für alle in Ihrer Organisation“ mit einem Skill und „Für diesen Agenten“ mit zwei Skills und der Suche, um weitere hinzuzufügen](../images/administer/agent-skills.png)

    **Für alle in Ihrer Organisation** listet die Skills, die allen zugewiesen sind; sie erreichen auch diesen
    Agenten, und Sie ändern das auf der Seite des Skills. **Für diesen Agenten** enthält die Skills, die diesem
    Agenten zugewiesen sind: Suchen Sie sie nach Name oder Beschreibung unter den veröffentlichten Skills, die Sie
    verwalten, dann **Speichern**. Ein Skill, den Sie nicht verwalten, erscheint ohne Schaltfläche zum Entfernen:
    Jemand, der diesen Skill verwaltet, hat ihn zugewiesen.
    Der Reiter ist kein Teil einer Version: Eine Änderung gilt sofort, für jede Version. Er betrifft die Skills
    Ihrer Organisation; **Lokale Skills** auf dem Reiter **Definition** betrifft die Skills, die Personen auf ihrem
    eigenen Gerät haben. Andere Skills kommen weiter über ihre Auslöser hinzu oder wenn eine Person sie auswählt.

??? info "Mehr zu gleichzeitig laufenden Chat-Sitzungen"
    **Gleichzeitig laufende Chat-Sitzungen** (unter **Darstellung**) legt fest, wie viele Chat-Sitzungen dieses
    Agenten auf einem Gerät gleichzeitig arbeiten können: 1 bis 5 oder **Standard (5)**. Mehr Sitzungen kosten
    mehr und brauchen mehr Aufmerksamkeit. Der Desktop-Agent hält sich an diese Grenze; weitere Einstellungen sind
    nicht nötig.

![Der Reiter „Versionen“ des Word-Assistenten: v1, aktiv, mit ihren Daten und Ansehen, unterhalb der Reiter des Agenten und der Schaltflächen Bearbeiten und Stilllegen](../images/administer/agent-versions.png)

Das Speichern der Definition erzeugt eine neue Version (**Als neue Version speichern** oder **Speichern und
veröffentlichen**); Versionen ändern sich nie. Eine veröffentlichte Version erreicht alle, die den Agenten
nutzen, bei ihrer nächsten Anfrage.

![Der Reiter „Zugriff“: „Wer ihn nutzen darf“ mit „Person oder Team hinzufügen“ und der Person, der der Agent gewährt ist, darunter seine Betreuer und „Zugriff prüfen“](../images/administer/agent-access.png)

**Betreuer** ändern den Agenten, veröffentlichen Versionen, entscheiden, wer ihn nutzen darf, und können ihn
schon vor der Veröffentlichung nutzen. Das tun sie über **Agenten** im Benutzermenü des Chats; Zugriff auf die
Konsole brauchen sie nicht.

<span class="fs-enterprise" title="Erfordert Fadenstack Enterprise">Enterprise</span> Mit Enterprise kann ein Agent auch **Prüfer** haben: Wählen Sie **Hinzufügen als** → **Prüfer**, bevor Sie
die Person auswählen, oder ändern Sie die Rolle eines Mitglieds in der Liste, und wählen Sie **Speichern**.
Prüfer sehen die Versionen, Mitglieder, Einstellungen und Aktivität des Agenten und ändern nichts; nutzen
können sie ihn nur, wenn er ihnen wie allen anderen freigegeben ist. Ohne gültige Enterprise-Lizenz sehen sie
ihn nicht mehr.

Um den Zugriff einer Person zu prüfen, geben Prüfer ihre ganze E-Mail-Adresse ein: Ein Teil davon findet
niemanden, so listet die Prüfung nicht alle auf (DSGVO Art. 5 Abs. 1 lit. c, Art. 25 Abs. 2). Jede Prüfung wird
im Audit-Protokoll festgehalten, mit wer wen geprüft hat (`agent.access.check`).

!!! note "Betriebsrat"
    Prüfer lesen, was Personen mit einem Agenten getan haben. Eine technische Einrichtung, die Verhalten oder
    Leistung der Beschäftigten überwachen kann, braucht die Zustimmung des Betriebsrats (BetrVG § 87 Abs. 1
    Nr. 6): Vereinbaren Sie die Prüferrolle mit ihm, bevor Sie sie vergeben.

<span class="fs-enterprise" title="Erfordert Fadenstack Enterprise">Enterprise</span> Mit Enterprise dürfen **Ausgeschlossene Personen** den Agenten nicht nutzen, auch nicht über ein Team, das ihn
nutzen darf: Wählen Sie die Person, geben Sie eine **Begründung** an und wählen Sie **Ausschließen**. Das wirkt
in den Anwendungen sofort und wird im Audit-Protokoll festgehalten. Die Person erfährt nur,
dass sie ausgeschlossen ist; die Begründung ist für die Betreuer und Administratoren des Agenten. Betreuer und
Administratoren behalten den Agenten immer und können nicht ausgeschlossen werden.

Ohne gültige Enterprise-Lizenz können einen Agenten mit ausgeschlossenen Personen nur seine Betreuer nutzen,
damit niemand Ausgeschlossenes ihn zurückbekommt; der Reiter **Zugriff** sagt das.
**Für alle Berechtigten öffnen** hebt das auf: Alle, denen der Agent freigegeben ist, können ihn wieder nutzen.
Sobald die Lizenz wieder gültig ist, bleiben die noch aufgeführten ausgeschlossenen Personen wieder außen vor.

### Was ein Gerät meldet {#what-a-device-reports}

Jede Anwendung meldet beim Start das Gerät, auf dem sie läuft: das Betriebssystem, die Version der Anwendung und
die Plugins und lokalen MCP-Serverprogramme, die sie lädt, jedes mit dem SHA-256 seiner Datei. Der Reiter
**Aktivität** zeigt das unter jedem angemeldeten Gerät, beim Gerät einer anderen Person ohne jede Zeit und ohne
Tag. Jede Person sieht ihre eigenen Geräte mit ihren Zeiten unter **Mein Profil**. Um ein geändertes Programm zu
finden, vergleichen Sie seinen SHA-256 mit dem, den Ihre IT freigegeben hat.

Ein Programm wird mit seinem Dateinamen gespeichert, ohne seinen Ordner, damit kein Benutzername über einen Pfad
hereinkommt. Die Meldung eines Geräts wird gelöscht, wenn das Konto der Person gelöscht wird, und 90 Tage nach der
letzten Meldung des Geräts.

Wenn die Anwendung ein Tool freigibt oder ausführt, kann sie außerdem den SHA-256 der Argumente des Aufrufs senden.
Dieser Wert wird mit dem Ereignis und mit dem Entscheidungsdatensatz gespeichert, nie die Argumente selbst. Er
stimmt mit dem Eintrag im Audit-Protokoll überein, das die Anwendung auf dem Gerät führt.

## Die Anwendungen installieren {#install-the-applications}

**Chrome.** Installieren Sie die Erweiterung für Ihre Benutzer mit der Chrome-Richtlinie
`ExtensionInstallForcelist`, und geben Sie Server und Agent im verwalteten Speicher der Erweiterung vor
(Chrome-Richtlinie `3rdparty`), sodass Benutzer sich nur anmelden und beides nicht ändern können:

```json
{ "server": "https://ai.example.internal", "agent": "browser-assistant" }
```

`server` ist der aktuelle Name des Schlüssels; der ältere Name `serverUrl` wird weiterhin gelesen.

Mit `"language": "de"` legen Sie die Sprache der Seitenleiste für alle fest; ohne wählt jede Person sie in den
Einstellungen der Seitenleiste, und **Automatisch** ist die Sprache des Browsers.

Mit `"webSearch": true` schalten Sie die Websuche für alle ein, mit `false` lassen Sie sie aus; ohne die Angabe
entscheidet jede Person in den Einstellungen der Seitenleiste, und bis dahin ist sie aus. Suchanfragen gehen an die
in Chrome eingestellte Suchmaschine, nicht über Fadenstack; die Chrome-Richtlinie `DefaultSearchProviderSearchURL`
kann sie auf Ihren eigenen Suchdienst richten.

Um den Agenten von bestimmten Websites fernzuhalten (Onlinebanking, Personalsysteme), sperren Sie sie für die
Erweiterung mit der Chrome-Richtlinie `ExtensionSettings` (`runtime_blocked_hosts` unter der ID der Erweiterung):
Chrome lässt sie diese Websites dann weder lesen noch darauf handeln, was immer eine Person erlaubt.

Ein Agent aus der Chrome-Vorlage bekommt die Wissenssuche und die Uhrzeit als **Server-Tools**; weitere, etwa eine
Websuche, fügen Sie in seiner **Definition** hinzu. Screenshots und Bilder gehen nur an ihn, wenn sein **Modell**
Bilder sieht.

Agenten für Chrome, die vor Version 0.7.3 erstellt wurden, behalten ihre Definition. Öffnen Sie den Agenten und
sehen Sie auf dem Reiter **Definition** unter **Host-Tools** nach. Stellen Sie die **Freigabe** von `search_web` und
`navigate_page` auf **Immer nachfragen**. Tun Sie dasselbe bei `open_page`, `click_element`, `press_key` und
`use_page_tool`, wenn diese auch in Bypass nachfragen sollen. Wählen Sie dann **Speichern und veröffentlichen**.

Chrome nutzt den Zertifikatspeicher des Betriebssystems: Die Computer müssen dem Zertifikat des Servers
vertrauen (siehe [HTTPS und Vertrauen](../operate/https.md)).

**Office.** Die Add-ins laufen im Desktop-Office für Windows: Word, Excel, PowerPoint und Outlook, getestet nur mit
den Apps von Microsoft 365. Bei Outlook nur im klassischen Outlook: Das neue Outlook für Windows führt solche
Add-ins nicht aus. Die IT gibt Server und Agenten in der Computerrichtlinie
`%PROGRAMDATA%\Fadenstack\Office\policy.json` vor; was dort festgelegt ist, können Benutzer nicht ändern:

```json
{
  "serverUrl": "https://ai.example.internal",
  "agents": {
    "word": "word-assistant",
    "excel": "excel-assistant",
    "powerpoint": "powerpoint-assistant",
    "outlook": "outlook-assistant"
  },
  "trustedCaCertificate": null
}
```

Mit `"language": "de"` legen Sie die Sprache der Bereiche für alle fest; ohne wählt jede Person sie in den
Einstellungen des Bereichs, und **Automatisch** ist die Anzeigesprache von Office. Die Add-ins bringen Englisch,
Deutsch, Französisch, Spanisch und vereinfachtes Chinesisch mit: Verteilen Sie die Ordner `de`, `fr`, `es` und
`zh-Hans` neben dem Add-in, sonst bleiben die Bereiche auf Englisch.

Eine Anmeldung gilt für alle Office-Add-ins auf einem Computer.

Ein Agent aus einer Office-Vorlage bekommt wie der aus der Chrome-Vorlage die Wissenssuche und die Uhrzeit als
**Server-Tools**; weitere fügen Sie in seiner **Definition** hinzu.

??? info "Mehr zu trustedCaCertificate"
    `trustedCaCertificate` nennt eine CA-Zertifikatsdatei, der für den Server vertraut werden soll – für eine
    Installation, deren CA nicht an die Computer verteilt ist.

Benutzer melden sich mit ihrem Fadenstack-Konto an. Ihre Unterhaltungen bleiben auf ihrem Computer; der Server
speichert Nutzung und Ereignisse (welche Tools liefen, wie lange, mit welchem Ergebnis), nie den Inhalt. Was
der Agent liest, erreicht das Modell über Fadenstack, daher gilt Ihre
[Richtlinie für personenbezogene Daten](policies.md).

## Tools und Zustimmungen {#tools-and-approvals}

Jedes Tool, das eine Anwendung mitbringt, hat eine Klasse, die die Version des Agenten festlegt:

| Klasse | In den Tool-Modi |
|---|---|
| **Lesen** | Läuft in jedem Tool-Modus außer **Aus**, es sei denn, eine Regel **Sperren** oder das **Ausschalten** der Person verweigert es. Eines, das nach außen wirkt, fragt unterhalb von **Automatisch** nach, außer eine Erlaubnis deckt es ab oder die Version stellt es auf **Nie nachfragen**. |
| **Schreiben** | Fragt im Modus **Fragen** zuerst nach, außer eine Erlaubnis deckt es ab oder die Version stellt es auf **Nie nachfragen**, und läuft im Modus **Automatisch**. |
| **Zerstörend** | Fragt in den Modi **Fragen** und **Automatisch** nach, läuft in **[Bypass](policies.md#bypass)** und wird in **Aus** und **Nur lesen** nicht angeboten. |
| **Nicht eingestuft** | Fragt in den Modi **Fragen** und **Automatisch** nach, läuft in **[Bypass](policies.md#bypass)** und wird in **Aus** und **Nur lesen** nicht angeboten. |

Benutzer wählen den Tool-Modus im Bereich des Agenten, pro Unterhaltung. Unter **Freigabestufen** legt die Version
fest, wo jede Unterhaltung beginnt (**Beginnt in**, **Fragen**, solange Sie nichts ändern) und welchen Modus Benutzer
höchstens wählen können (**Höchstens**, **Automatisch**, solange Sie nichts ändern); der Start liegt nie über dem
höchsten, und die Grenzen Ihrer Organisation schränken beide ein. **Bypass** kann nur dann die höchste Stufe sein, wenn ein Administrator es unter **Einstellungen → Freigaben** erlaubt, und eine Version mit Bypass lässt sich nur dann veröffentlichen; Unterhaltungen können nie damit beginnen. Siehe [Bypass](policies.md#bypass). Ein Recherche-Agent etwa kann in **Nur lesen**
beginnen und höchstens **Fragen** erlauben. Die Anwendung kann eine Klasse verschärfen, nie lockern. Ihre [Tool-Regeln](policies.md#tool-rules)
gelten für Agenten ebenso wie für Chats.

Unter **Host-Tools** kann die Version außerdem festlegen, wie jedes Tool nachfragt (**Freigabe**):

| Freigabe | Was sie bewirkt |
|---|---|
| **Wie der Tool-Modus** | Die Tabelle oben entscheidet. |
| **Immer nachfragen** | Fragt jedes Mal; nichts, was die Person vorher erlaubt hat, für den Chat oder immer, beantwortet die Frage. Für Tools, die über Personen entscheiden (DSGVO Art. 22) oder in der physischen Welt handeln. |
| **Nachfragen** | Fragt auch dort, wo der Tool-Modus das Tool ausführen würde; die Person kann es für den Chat oder immer erlauben. |
| **Nie nachfragen** | Ein Tool der Klasse Lesen oder Schreiben läuft in **Fragen** und **Automatisch** ohne Nachfrage. Eine Version, in der ein zerstörendes oder nicht eingestuftes Tool diese Freigabe hat, wird nicht veröffentlicht. |

Keine davon zeigt ein Tool, das der Tool-Modus ausblendet. Solange Fadenstack Tools, die in der physischen Welt
handeln, etwa an einer Maschine oder einer Tür, noch nicht kennzeichnen kann, geben Sie ihnen **Immer nachfragen**
oder legen eine [Tool-Regel](policies.md#tool-rules) **Erst nachfragen** an. Zwei Beispiele: Das Outlook-Add-in sendet nie selbst E-Mails, es öffnet
Entwürfe für die Person; und der Browser-Agent liest oder füllt nie Passwortfelder oder Kartenfelder, die die
Website als solche kennzeichnet.

Unter **Ort** kann ein Tool angeben, welches seiner Argumente nennt, wo ein Aufruf handelt (ein JSON-Pointer wie
`/path`), und welche Art von Ort es ist: Dokument, Ordner, Website, App oder Schreibtisch. Eine Arbeitsfreigabe, die
eine Person einem Agenten für eine Weile geben kann, deckt die Aufrufe des Tools nur an den Orten, die sie nennt. Ein
Tool ohne Ort fragt weiterhin nach.

## Wenn eine Anwendung neue Tools mitbringt {#when-an-application-brings-new-tools}

Bei jedem Start teilt eine Anwendung dem Server mit, was sie mitbringt: ihre Tools mit der Klasse, die ihr
Entwickler ihnen gegeben hat, den Kontext, den sie anbietet, ihre Begrüßung und ihre Version. Der Reiter
**Apps** vergleicht das mit der Version des Agenten.

Bringt ein Update der Anwendung ein Tool mit, das die Version des Agenten nicht aufführt, geht nichts kaputt:
Das Tool wird zurückgehalten (das Modell sieht es nicht), und die Anwendung arbeitet mit den Tools weiter, die
sie nutzen darf. Das [Dashboard](dashboard.md) zeigt „Wartende Tool-Änderungen bei …“, bis Sie entscheiden.

![Der Reiter „Apps“ eines Agenten ohne offene Entscheidung: Version 2 enthält alles, was die Apps mitbringen, und jedes Tool mit dem Status „Im Vertrag“, seiner Klasse und dem Add-in, das es mitbringt](../images/administer/agent-apps.png)

1. Öffnen Sie den Reiter **Apps** des Agenten. Jedes Tool zeigt einen Status:

    | Status | Bedeutung |
    |---|---|
    | **Neu** | Die Version des Agenten führt es nicht auf: Es wird zurückgehalten. |
    | **Geändert** | Seine Parameter weichen von den übernommenen ab. |
    | **Riskanter** | Die Anwendung stuft es jetzt riskanter ein als der Agent. |
    | **Ungenutzt** | Steht in der Version des Agenten, aber keine genutzte Anwendung bringt es mit. |
    | **Im Vertrag** | Nichts zu tun. |

2. Lesen Sie die Beschreibung des Tools, besonders wenn sie eine Warnung trägt: **Weist das Modell an**,
   **Versteckte Zeichen**, **Link** oder **Lang**. Modelle lesen Tool-Beschreibungen wie Anweisungen.
3. Behalten oder ändern Sie die Klasse, die die Anwendung vorschlägt, oder wählen Sie **Weglassen**.
4. Wählen Sie **Übernehmen und veröffentlichen** oder **Als Entwurf übernehmen**, um später unter **Versionen**
   zu veröffentlichen.

Ohne diesen Klick wird nichts übernommen. **Apps im Einsatz** listet jede Anwendung und Version auf, die den
Agenten ausführt, wer sie zuletzt gemeldet hat und welchen Kontext sie anbietet.

## Aus der Erweiterung erstellte Agenten {#agents-created-from-the-extension}

Wer eine Rolle mit `agents:create` hat, kann auch in der Chrome-Erweiterung beginnen: Findet sie unter ihrer
Adresse keinen Agenten, bietet sie **Create it from this extension** an. Der Agent wird aus der Definition der
Erweiterung als Entwurf erstellt, den diese Person betreut. Veröffentlicht und anderen gewährt wird er dann in
der Konsole oder auf ihrer Seite **Agenten**.

## Einen Agenten ausschalten {#turn-an-agent-off}

**Ausschalten**, oben auf der Seite des Agenten, stoppt seine Anwendungen sofort, für alle, auch für seine
Betreuer und Administratoren. Jeder Chat und jeder Tool-Aufruf wird abgelehnt, und die Anwendungen melden, dass
Ihre Organisation den Agenten ausgeschaltet hat. Nutzen Sie es, wenn etwas nicht stimmt: Eine Anwendung verhält
sich falsch, ein Tool tut, was es nicht soll, oder das Modell darf eine Weile nicht gefragt werden. Wer den
Agenten verwaltet, kann ihn ausschalten, so wie er ihn stilllegen kann.

- **Freigaben enden.** Die Freigaben, die Personen dem Agenten für eine Arbeit gegeben haben, enden, und keine
  davon gilt wieder, wenn der Agent zurück ist.
- **Anmeldungen bleiben.** **Einschalten** holt den Agenten so zurück, wie er war, und niemand muss sich neu
  anmelden.
- **Der Verlauf bleibt vollständig.** Die Anwendungen melden weiter, was sie getan haben und auf welchen Geräten
  sie laufen.
- **Es wird angezeigt und festgehalten.** Die Seite und die Liste des Agenten zeigen **Aus**, mit wann und von
  wem er ausgeschaltet wurde. **Zugriff prüfen** sagt, dass der Agent aus ist, und was sonst gälte. Jedes Schalten
  wird im Audit-Protokoll festgehalten (`agent.turn_off`, `agent.turn_on`).

**Stilllegen** sperrt den Agenten auch, aber seine Anmeldungen funktionieren dann nicht mehr, und es kommt vor
dem Löschen des Agenten. Schalten Sie den Agenten aus, wenn er bald zurückkommen soll.

??? info "Wenn Einschalten fehlschlägt"
    Bevor der Agent zurück ist, werden die Freigaben von vor dem Ausschalten noch einmal beendet. Geht das gerade
    nicht, bleibt der Agent aus, und die Seite sagt das: Wählen Sie **Einschalten** in einem Moment erneut.

## Stilllegen und löschen {#retire-and-delete}

| Um | So geht's |
|---|---|
| seine Anwendungen eine Weile zu stoppen | **Ausschalten** (siehe [Einen Agenten ausschalten](#turn-an-agent-off)); **Einschalten** holt ihn zurück. |
| den Agenten sofort für alle zu sperren | **Stilllegen**: Anmeldungen funktionieren nicht mehr; seine Versionen, Zugriffe und sein Verlauf bleiben erhalten. **Wiederherstellen** holt ihn so zurück, wie er war. |
| einen stillgelegten Agenten endgültig zu löschen | **Löschen**, dann zur Bestätigung seine Adresse eingeben. Seine Versionen, Zugriffe und Anmeldungen werden entfernt; was er getan hat, bleibt in den Nutzungs- und Audit-Logs, und seine Adresse ist für einen neuen Agenten frei. Zum Löschen ist die Berechtigung `agents:delete` nötig, die die integrierte Rolle `admin` hat, Betreuer aber nicht. |
| die Anmeldung eines Geräts zu beenden | **Abmelden** auf dem Reiter **Aktivität**: Die Person muss sich erneut anmelden. |

??? info "Wie lange Agent-Anmeldungen gelten"
    Eine Agent-Anmeldung auf einem Gerät gilt 30 Tage und endet nach 7 Tagen ohne Nutzung.
    Das Entziehen des Zugriffs, das Deaktivieren der Person, das Ausschalten des Agenten oder das Abmelden eines
    einzelnen Geräts wirkt bei der nächsten Anfrage. Ein abgemeldetes Gerät bekommt über seine offene Verbindung für
    lokale Tools keine Tool-Aufrufe mehr. Diese Verbindung schließt sich innerhalb einer Minute. Die Lebensdauer des
    Zugriffstokens legt fest, wie oft eine Anwendung es mit ihrer Anmeldung erneuert.
    Diese Werte sind
    **Agent sign-in lifetime (s)**, **Agent sign-in idle timeout (s)** und **Agent access token lifetime (s)**
    (60 bis 300, in der Voreinstellung 300) unter **Einstellungen → Allgemein**.

    <span class="fs-enterprise" title="Erfordert Fadenstack Enterprise">Enterprise</span> Mit Enterprise kann ein Agent kürzere haben: **Gültigkeit der Anmeldung** auf seinem Reiter **Definition**,
    in Sekunden, mindestens 60; ein leeres Feld behält den Wert des Mandanten. Sie gelten mit der Version, die
    Sie speichern und veröffentlichen. Längere als die des Mandanten werden abgelehnt, und wird der Wert des
    Mandanten später gesenkt, verkürzt das auch die des Agenten. Bereits angemeldete Geräte erhalten die kürzere
    Gültigkeit, wenn ihre Anmeldung das nächste Mal erneuert wird. Ein Zugriffstoken gilt höchstens 300 Sekunden,
    was auch immer eingestellt ist.

## Wenn es nicht funktioniert {#when-it-does-not-work}

Der Agent zeigt in der Anwendung an, warum eine Anmeldung fehlgeschlagen ist:

| Sie sehen | Was Sie tun |
|---|---|
| **Unter dieser Adresse gibt es keinen Agenten.** | Die Adresse in der Anwendung weicht von der des Agenten ab. Vergleichen Sie sie mit der Liste **Agenten**; ein Agent, der ohne **Von einer App ausgehen** erstellt wurde, hat eine aus seinem Namen abgeleitete Adresse. |
| **Die Person hat keinen Zugriff.** | Fügen Sie sie oder ihre Gruppe auf dem Reiter **Zugriff** hinzu, und prüfen Sie, ob der Agent veröffentlicht ist. **Zugriff prüfen** zeigt, was sie daran hindert, etwa ein Ausschluss. |
| Die Anwendung meldet, dass Ihre Organisation den Agenten ausgeschaltet hat | Jemand hat den Agenten ausgeschaltet. **Einschalten** auf seiner Seite holt ihn zurück (siehe [Einen Agenten ausschalten](#turn-an-agent-off)). |
| **Der Server antwortet nicht.** | Prüfen Sie die Serveradresse in der Anwendung und ob der Computer dem Zertifikat des Servers vertraut. |
| Ein Tool, das die Anwendung anbietet, wird nicht genutzt | Es wird zurückgehalten: Übernehmen Sie es auf dem Reiter **Apps**. |
