# Tools im Chat {#tools-in-the-chat}

Mit Tools kann das Modell mehr als schreiben: etwas in einem Dienst nachschlagen, den Ihre Organisation nutzt, ein Ticket lesen, Dateien durchsuchen oder etwas für Sie ändern. Diese Seite zeigt, wie Sie Tools in einem Chat einschalten und wie Sie die Kontrolle darüber behalten, was sie tun.

![Der Tool-Bereich: die Reiter „Tools“ und „Datenschutz“, „Ausführung“ auf „Server Only“, die Schaltflächen für den Tool-Modus „Aus“, „Nur lesen“, „Fragen“ und „Automatisch“, wobei „Fragen“ gewählt ist, und die Tools eines Dienstes zum Anhaken, jedes als „nicht eingestuft“ und „fragt zuerst“ markiert](../images/use/chat-tools-panel.png)

## Welche Tools es gibt {#what-tools-there-are}

- **Tools, die Ihr Administrator angebunden hat.** Jeder Dienst (ein Ticketsystem, eine Code-Plattform, ein Dateispeicher, eine Suchmaschine) bringt eine Gruppe von Tools mit. Welche Dienste es gibt, entscheidet Ihr Administrator; wie sie angebunden werden, steht unter [MCP-Server](../administer/mcp-servers.md).
- **Tools, die immer da sind.** Das Modell kann das aktuelle Datum und die Uhrzeit lesen, unter den Tools, die Ihr Chat verwenden darf, nach einem passenden suchen und die Wissensdatenbank Ihrer Organisation sowie lange Dateien durchsuchen, die Sie angehängt haben (siehe [Wissen](knowledge.md)). Diese Tools lesen nur.

Jedes Tool hat eine Klasse, die angibt, was es tut:

| Klasse | Bedeutung |
|---|---|
| **lesen** | Liest nur; ändert nichts |
| **schreiben** | Ändert etwas, das sich zurückändern lässt |
| **zerstörend** | Löscht etwas oder tut etwas, das sich nicht rückgängig machen lässt |
| **nicht eingestuft** | Niemand hat bisher festgelegt, was es tut |

## Die Tools öffnen {#open-the-tools}

![Das Nachrichtenfeld: oben der Text; darunter links Schraubenschlüssel, Puzzleteil und Büroklammer, rechts das Modell, die Denkstufe und die Senden-Schaltfläche](../images/use/chat-composer.png)

Wählen Sie den Schraubenschlüssel neben dem Nachrichtenfeld. Der Bereich, der sich öffnet, hat zwei Reiter: **Tools** und **Datenschutz** für den Schutz personenbezogener Daten in diesem Chat (siehe [Ihre Daten und Datenschutz](privacy.md)).

## Tools einschalten {#switch-tools-on}

Die Tools der Dienste sind in jedem Chat zunächst ausgeschaltet.

1. Öffnen Sie den Tool-Bereich.
2. Setzen Sie bei einem Tool einen Haken, um es einzuschalten, oder bei einer Gruppe, um alle ihre Tools einzuschalten.

Eingeschaltete Tools werden dem Modell mit jeder Nachricht angeboten. Die Zahl neben **Tools** zeigt, wie viele eingeschaltet sind.

??? info "Mehr zum Einschalten von Tools"
    - Sie können Tools schon vor Ihrer ersten Nachricht anhaken; sie gelten für den Chat, sobald er beginnt.
    - Sie müssen nicht alles einschalten, was Sie vielleicht brauchen. Passt keines seiner Tools zu Ihrer Frage, kann das Modell unter den Tools, die Ihr Chat verwenden darf, nach einem suchen und es selbst einschalten. Es bleibt dann für den Rest des Chats eingeschaltet, und der Bereich zeigt es angehakt. Entfernen Sie den Haken, um es wieder auszuschalten.
    - Ein Tool mit einem Hinweis darunter lässt sich gerade nicht verwenden, und der Hinweis sagt, warum: z. B. ist sein Dienst nicht erreichbar, Ihre Organisation erlaubt es nicht, oder der Tool-Modus schließt es aus.

## Den Tool-Modus wählen {#choose-the-tool-mode}

Der **Tool-Modus** legt fest, was Tools in diesem Chat tun dürfen, ohne Sie zu fragen:

| Modus | Was geschieht |
|---|---|
| **Aus** | In diesem Chat werden keine Tools verwendet, auch nicht die Wissensdatenbank. |
| **Nur lesen** | Nur Tools, die lesen, werden verwendet; die anderen werden nicht angeboten. |
| **Fragen** | Tools, die lesen, laufen; jedes andere Tool wartet auf Ihre Zustimmung. |
| **Automatisch** | Tools, die lesen oder schreiben, laufen; zerstörende und nicht eingestufte Tools warten auf Ihre Zustimmung. |

Jeder Chat beginnt mit **Fragen**. Sie können den Modus ändern, sobald der Chat begonnen hat; er bleibt dann bei diesem Chat. Bei einem Tool, das zuerst fragt, steht in der Liste **fragt zuerst**.

Ihr Administrator kann einzelne lesende oder schreibende Tools, etwa die Websuche, ohne Nachfrage laufen lassen,
auch im Modus **Fragen**.

Kein Modus bis **Automatisch** führt ein zerstörendes oder nicht eingestuftes Tool aus, ohne Sie zu fragen. Nur [Bypass](#bypass), das Ihr Administrator erlauben muss, tut das.

??? info "Warum viele Tools zuerst fragen"
    Die Tools vieler Dienste sind nicht eingestuft, bis Ihr Administrator festlegt, was sie tun. Sie fragen vor jedem Aufruf, außer in [Bypass](#bypass), und **Nur lesen** lässt sie weg.

## Ein Tool zulassen {#approve-a-tool}

Wenn ein Tool Ihre Zustimmung braucht, hält die Antwort an, und eine Karte zeigt **… möchte ausgeführt werden** mit dem, was das Tool gleich tun wird.

| Wählen Sie | Was geschieht |
|---|---|
| **Zulassen** | Das Tool wird ausgeführt. Die Antwort geht mit seinem Ergebnis weiter. |
| **Ablehnen** | Das Tool wird nicht ausgeführt; das Modell erfährt das und macht ohne es weiter. |

??? info "Mehr zum Zulassen von Tools"
    - Wenn Sie die Karte einige Minuten lang nicht beantworten, wird das Tool nicht ausgeführt.
    - Ihre Organisation kann außerdem Regeln für einzelne Tools haben: Manche werden nie ausgeführt, manche fragen immer zuerst. Wenn eine Regel ein Tool stoppt, sehen Sie, während die Antwort geschrieben wird, **Nicht ausgeführt** mit dem Namen des Tools und dem Grund.

## Ihre eigenen Tool-Regeln {#my-tool-rules}

Unter **Meine Tool-Regeln** im Benutzermenü können Sie Tools für sich selbst strenger einstellen:

![Meine Tool-Regeln: noch keine eigenen Regeln, und „Regel hinzufügen“](../images/use/my-tool-rules.png)

1. Wählen Sie **Regel hinzufügen**.

    ![Neue Regel: Tool, Aktion auf Erst nachfragen, und Agent](../images/use/my-tool-rules-add.png)

2. Geben Sie unter **Tool** einen Tool-Namen oder ein Muster mit `*` ein, z. B. `web_search` oder `own-planner__*`.
3. Wählen Sie die **Aktion**: **Erst nachfragen** (Sie bestätigen jeden Aufruf) oder **Ausschalten** (das Tool
   läuft nicht).
4. Lassen Sie **Agent** leer für alle Ihre Agenten und Chats, oder geben Sie die Adresse oder ID eines Agenten ein.
5. Speichern Sie die Regel. Sie gilt ab Ihrem nächsten Tool-Aufruf.

Erlauben können Sie hier kein Tool, und die Regeln Ihres Administrators gelten weiter. Sie können bis zu 100 Regeln
anlegen. Administratoren sehen sie nicht unter **Governance**, aber jede Änderung wird im Audit-Protokoll
festgehalten.

## Bypass für lange, sich wiederholende Arbeit {#bypass}

**Bypass** ist eine fünfte Stufe über **Automatisch**, für eine lange Aufgabe, der Sie vertrauen, etwa hunderte Dateien auf dieselbe Weise durchzugehen. In einer Unterhaltung laufen zerstörende und nicht eingestufte Tools für eine von Ihnen gewählte Zeit ohne Nachfrage. Viele Organisationen lassen es ausgeschaltet.

Es steht nur zur Verfügung, wenn Ihr Administrator es erlaubt hat, der Agent es als höchste Stufe anbietet und die Anwendung des Agenten es unterstützt. Sie schalten es selbst in der Anwendung des Agenten ein. Keine Unterhaltung beginnt damit.

1. Wählen Sie im Tool-Modus des Agenten **Bypass**.
2. Lesen Sie die Bestätigung. Sie sagt, wonach nicht mehr gefragt wird, was weiter fragt, was der Server festhält und wie lange. Sie können einen Grund angeben; Ihre Administration sieht ihn.
3. Wählen Sie auf der Karte **Bypass einschalten**. Ihr Browser öffnet die Fadenstack-Seite **Erneut anmelden**. Melden Sie sich dort erneut an, auch wenn Sie schon in der Konsole angemeldet sind: mit Ihrem Passwort oder mit der Anmeldung Ihrer Organisation, die Sie erneut fragt (mit ihrem Multi-Faktor-Schritt, falls sie einen hat). Die Seite zeigt, was Sie genehmigen: den Agenten, das Gerät, „Freigaben in einem Chat abschalten“ und die längste Zeit. Wählen Sie **Genehmigen** oder **Ablehnen**.
4. Die Anwendung wartet so lange. Ihre Karte bittet Sie, sich im Browser erneut anzumelden, und zeigt einen Code; vergleichen Sie ihn mit dem Code auf der Seite. **Seite erneut öffnen** öffnet die Seite noch einmal.

Bypass beginnt erst, wenn Sie genehmigt haben und der Server es festgehalten hat: Sind Sie offline, lehnt der Server ab, wählen Sie **Ablehnen** oder antwortet niemand innerhalb von 10 Minuten, gibt es kein Bypass, und Sie werden darüber informiert.

Solange es läuft, zeigt eine Markierung die Restzeit. Wählen Sie **Stoppen**, um es sofort zu beenden. Auch das Verlassen von Bypass beendet es, ebenso das Ende der Zeit. Das Feld für den Grund nimmt bis zu 500 Zeichen auf.

Bypass bleibt bei seinem Chat. Ein neuer Chat oder der Wechsel zu einem anderen beendet es nicht. Die Chatliste zeigt, welche Chats in Bypass laufen und wie viel Zeit bleibt; öffnen Sie einen solchen Chat, erscheint sein Band wieder.

Bypass überspringt Fragen, nie Regeln. Diese fragen weiter oder werden abgelehnt:

- Tools, die für Sie ausgeblendet oder abgelehnt sind, und Tools, die Ihr Administrator sperrt;
- alles, was Ihr Administrator zuerst erfragt haben will;
- Tools, die der Autor des Agenten mit **Immer nachfragen** markiert hat.

??? info "Mehr zu Bypass"
    - Eine neue Unterhaltung erbt Bypass nie, ebenso wenig ein Agent, an den Sie delegieren, oder einer, der Arbeit von Ihrem Agenten übernimmt. Das Modell, ein Tool, ein Skill oder ein anderer Agent kann es nicht für Sie einschalten.
    - Die längste Zeit legt Ihr Administrator fest.
    - Eine Anmeldung gilt 5 Minuten lang auch für das Einschalten von Bypass in anderen Chats mit derselben Anwendung auf demselben Computer.
    - Beendet sich die Anwendung, pausiert ein laufendes Bypass, und seine Zeit läuft weiter. Starten Sie die Anwendung innerhalb von 30 Minuten wieder, läuft es weiter, ohne neue Karte und ohne neue Anmeldung. Später ist es beendet, und die Anwendung sagt, warum. Hat Ihre Organisation Bypass inzwischen eingeschränkt, endet es, statt weiterzulaufen.
    - Endet Bypass, erfährt der Agent, dass Tools wieder nachfragen. Er darf das sagen und vorschlagen, Bypass wieder einzuschalten, kann es aber nicht selbst tun. Nur Sie können es: Wählen Sie **Wieder einschalten** in der Zeile, die sagt, dass es endete. Die Karte und die erneute Anmeldung folgen.
    - Bypass wird nicht verlängert. Ist seine Zeit um, endet es; mehr Zeit ist ein neues Bypass, erneut bestätigt.
    - Jeder Aufruf, der unter Bypass läuft, wird auf dem Server festgehalten: das Tool und die Zeit und, sofern Ihre Organisation nicht weniger festhält, seine Argumente, mit maskierten personenbezogenen Daten. Ihre Organisation kann auch eine kurze Zusammenfassung jedes Ergebnisses aufbewahren. Die Bestätigung sagt, was gilt. Lesende und schreibende Aufrufe sind eingeschlossen. Ihr Gerät meldet nach jeder Runde außerdem, was es ausgeführt hat, und der Server kennzeichnet jeden Unterschied. Nur Personen, die Ihre Organisation als Freigabe-Prüfer benannt hat, können diese Aufzeichnungen lesen, und jeder Blick wird ebenfalls festgehalten.
    - Schaltet Ihr Administrator Bypass aus, wirkt es sofort wie **Automatisch**, und laufendes Bypass endet. Beendet der Server ein Bypass (seine Zeit, ein Administrator, Bypass ausgeschaltet), verschwindet die Markierung, und die Anwendung sagt, warum.

Mehr für Administratoren: [Bypass](../administer/policies.md#bypass).

## Ausführung {#execution}

**Ausführung**, über der Tool-Liste, legt fest, woher Tools kommen. Lassen Sie die Einstellung auf **Server Only**, sofern Ihr Administrator nichts anderes sagt.

??? info "Mehr zur Ausführung"
    | Einstellung | Tools |
    |---|---|
    | **Server Only** (die Voreinstellung) | Die Tools der Dienste, die Ihre Organisation angebunden hat |
    | **Local Only**, **Hybrid** | Für Tools auf Ihrem eigenen Computer; sie funktionieren nur, wenn eine Anwendung, die Ihre Organisation bereitstellt, sie anbietet |

## Was Tools erhalten {#what-tools-receive}

Ein Tool erhält, was das Modell ihm übergibt: oft einen Suchbegriff, eine Ticketnummer oder Text aus Ihrem Gespräch. Ihr Administrator legt für jeden Dienst fest, wie personenbezogene Daten in diesen Aufrufen behandelt werden. Siehe [Ihre Daten und Datenschutz](privacy.md).

## Wenn es nicht funktioniert {#when-it-does-not-work}

| Sie sehen | Was Sie tun |
|---|---|
| **Keine Tools verfügbar. Prüfen Sie, ob die MCP-Dienste eingerichtet sind und laufen.** | Für Sie ist kein Dienst angebunden, oder keiner ist erreichbar. Wenden Sie sich an Ihren Administrator. |
| Das Modell verwendet ein Tool nicht, das Sie eingeschaltet haben | Nicht jedes Modell kann Tools verwenden. Versuchen Sie ein anderes Modell, oder schreiben Sie in Ihrer Nachricht, welches Tool es verwenden soll. |
| **Nicht ausgeführt** mit dem Namen eines Tools | Der Tool-Modus oder eine Regel Ihrer Organisation hat die Ausführung verhindert. Ändern Sie den Tool-Modus, wenn der Grund darauf hinweist; fragen Sie andernfalls Ihren Administrator. |
