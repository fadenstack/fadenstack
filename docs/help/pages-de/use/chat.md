# Chat {#chat}

Sprechen Sie mit den Modellen Ihrer Organisation: einen Chat beginnen, ein Modell wählen und Ihre Chats wiederfinden.

![Der Chat: links Ihre Chats und Projekte, in der Mitte Vorschläge, unten das Nachrichtenfeld](../images/use/chat.png)

## Einen Chat beginnen {#start-a-chat}

![Das Nachrichtenfeld: oben der Text; darunter links Schraubenschlüssel, Puzzleteil und Büroklammer, rechts das Modell, die Denkstufe und die Senden-Schaltfläche](../images/use/chat-composer.png)

1. Wählen Sie in der Seitenleiste **Neuer Chat**.
2. Wählen Sie in der Auswahl **Modell** ein Modell.
3. Geben Sie Ihre Nachricht ein und drücken Sie die Eingabetaste. Umschalt+Eingabetaste beginnt eine neue Zeile.

Die Antwort erscheint, während sie geschrieben wird. Um eine Datei hinzuzufügen, wählen Sie vor dem Senden die Büroklammer, ziehen Sie die Datei auf den Chat oder fügen Sie sie in das Nachrichtenfeld ein. Ein Bild, das Sie anhängen, sehen Sie in der gesendeten Nachricht.

??? info "Mehr zum Beginnen eines Chats"
    Ein Modell ist bereits ausgewählt: das erste der Liste oder das, das Sie zuletzt gewählt haben. Ein neuer Chat wird nach dem Anfang Ihrer ersten Nachricht benannt. Das Modell liest eine angehängte Datei zusammen mit Ihrer Frage und kann sie für den Rest des Chats nutzen. Welche Dateien Sie hinzufügen können und welche Grenzen gelten, steht unter [Wissen](knowledge.md).

## Ein Modell wählen {#choose-a-model}

![Die geöffnete Auswahl „Modell“ mit den Modellen zur Wahl](../images/use/chat-model.png)

Sie können mitten in einem Chat das Modell wechseln: Die nächste Antwort kommt von dem jetzt gewählten Modell, und es sieht das bisherige Gespräch.

Im Nachrichtenfeld steht der Text in einer eigenen Zeile. Darunter liegen links Tools, Skills und die Büroklammer, rechts das Modell, die Denkstufe und die Senden-Schaltfläche.

Die Denkstufe ist **Auto**, **Aus**, **Niedrig**, **Mittel** oder **Hoch**. Bei **Auto** entscheidet das Modell. Das Menü zeigt nur die Stufen, die das gewählte Modell unterscheidet; bei manchen Modellen macht nur **Aus** einen Unterschied. **Aus** antwortet schneller; höhere Stufen denken länger nach, bevor sie antworten. Die Wahl wird pro Person und pro Modell gespeichert und gilt ab Ihrer nächsten Nachricht.

??? info "Wo läuft ein Modell?"
    Manche Modelle laufen auf den eigenen Maschinen Ihrer Organisation, andere bei einem externen Provider. Der Name in der Liste verrät nicht immer, was davon zutrifft; fragen Sie Ihren Administrator, wenn es für das, was Sie schreiben, eine Rolle spielt. Siehe [Ihre Daten und Datenschutz](privacy.md).

## Während eine Antwort geschrieben wird {#while-a-reply-is-written}

| Um | So geht's |
|---|---|
| die Antwort zu stoppen | Wählen Sie das Quadrat, das die Senden-Schaltfläche ersetzt. Was geschrieben ist, bleibt stehen und wird als **Angehalten** markiert. |
| frühere Nachrichten zu lesen | Scrollen Sie nach oben; der Chat folgt der Antwort dann nicht mehr. **Zur neuesten Nachricht** (die runde Schaltfläche mit dem Pfeil) bringt Sie wieder nach unten. |
| zu sehen, wie das Modell nachgedacht hat | Manche Modelle denken zuerst nach: **Denkt nach…** zeigt die letzten Zeilen und wird dann zu **N s nachgedacht** zusammengeklappt, was Sie auswählen können. Es wird nicht mit dem Chat gespeichert. |

## Den Chat verlassen, während eine Antwort geschrieben wird {#leave-while-a-reply-is-written}

Das geht: Die Antwort wird weiter geschrieben, wenn Sie einen anderen Chat öffnen, zu einer anderen Seite wechseln, die Seite neu laden oder den Tab schließen. Kehren Sie zurück, zeigt der Chat die Antwort von Anfang an. Ein Chat, dessen Antwort noch geschrieben wird, hat in der Seitenleiste ein kleines Ladesymbol.

??? info "Wie viele Antworten gleichzeitig"
    - Eine Antwort pro Chat zur selben Zeit: Senden Sie die nächste Nachricht, wenn die Antwort fertig ist.
    - Antworten in bis zu drei Chats gleichzeitig, sofern Ihr Administrator keine andere Zahl festgelegt hat. Eine vierte wird abgelehnt, bis eine davon fertig ist; wählen Sie dann **Erneut versuchen**.

## Wenn eine Antwort fehlschlägt {#when-a-reply-fails}

Eine fehlgeschlagene Antwort bleibt mit dem Grund im Chat stehen. Wählen Sie **Erneut versuchen** unter der letzten Antwort des Chats, um mit dem jetzt gewählten Modell erneut zu fragen; die neue Antwort tritt an ihre Stelle. Nutzt sie ein Tool, das Ihre Zustimmung braucht, [fragt sie Sie erneut](tools.md#approve-a-tool).

Sagt das Modell, dass der Chat für es zu lang ist, versucht der Chat es von selbst noch einmal, mit weniger der älteren Nachrichten. Erst wenn auch das fehlschlägt, schlägt die Antwort fehl.

??? info "Was das Modell danach sieht"
    Eine fehlgeschlagene Antwort wird mit Ihren späteren Nachrichten nicht an das Modell gesendet. Eine gestoppte Antwort schon. Wenn Sie die letzte Antwort gestoppt haben, steht **Erneut versuchen** ebenfalls daneben.

## Details einer Antwort {#details-of-a-reply}

![Eine Antwort mit einer Tabelle und einer Zeile Code, beide mit eigener Schaltfläche zum Kopieren. Unter der Antwort: die Schaltfläche „Kopieren“, die Größe in Tokens und das ⓘ, das das Modell nennt](../images/use/chat-reply-details.png)

Unter jeder Antwort: wie lange sie gedauert hat (wenn der Chat bei Ihnen offen war), ihre Größe in Tokens (zeigen Sie auf das Feld für Prompt, Antwort und Summe) und ein ⓘ, das das Modell nennt. Solange der Chat offen ist, zeigt seine neueste Antwort auch, wie viel vom Kontext des Modells der Chat genutzt hat (**Kontext: 12.302 von 25.804 Tokens**).

In einem langen Chat gehen die ältesten Nachrichten nicht mehr an das Modell, sobald der Chat nicht mehr in das passt, was das Modell auf einmal liest; eine Zeile im Chat zeigt, ab wo. Ein Modell, das Tools nutzt, kann die früheren Nachrichten des Chats noch durchsuchen, wenn eine Frage sie braucht, kann dabei aber Einzelheiten übersehen: Beginnen Sie für ein neues Thema einen neuen Chat.

!!! note "Zusammenfassungen langer Chats"
    Ihr Administrator kann für ein Modell Zusammenfassungen einschalten. In einem langen Chat schreibt das Modell dann eine Zusammenfassung der älteren Nachrichten, und die Zusammenfassung geht an ihrer Stelle an das Modell. Das Schreiben zählt wie eine Antwort zu Ihrer Nutzung. Fallen weitere Nachrichten weg, ergänzt das Modell zuerst die Zusammenfassung und antwortet dann. Diese Antwort kann länger dauern, bei einem langsamen Modell um Minuten. Die Zusammenfassung schreibt eine KI; sie kann Gesagtes auslassen oder falsch wiedergeben. Mit **Zusammenfassung anzeigen** in der Zeile, ab der ältere Nachrichten nicht mehr an das Modell gehen, lesen Sie sie. Sie wird verschlüsselt mit dem Chat gespeichert, Administratoren sehen sie in der Konsole nicht, und sie wird mit dem Chat gelöscht. Zusammenfassungen sind aus, solange Ihr Administrator sie nicht einschaltet.

    ![Ein langer Chat: die Zeile, ab der ältere Nachrichten nicht mehr an das Modell gehen, mit „Zusammenfassung anzeigen“ und dem Hinweis, dass eine KI die Zusammenfassung schrieb; darunter eine Frage, ihre Antwort und wie viel vom Kontext des Modells der Chat genutzt hat](../images/use/chat-summary.png)

    ![Die geöffnete Zusammenfassung: der Hinweis, dass eine KI sie schrieb, die Zusammenfassung selbst und welches Modell sie wann schrieb](../images/use/chat-summary-dialog.png)

## Eine Nachricht erneut verwenden {#use-a-message-again}

Wählen Sie den Stift neben Ihrer eigenen Nachricht (**Erneut verwenden**). Ihr Text kommt in das Nachrichtenfeld, hinter das, was Sie dort schon geschrieben haben. Ändern Sie ihn, wenn Sie möchten, und senden Sie ihn. Er geht als neue Nachricht hinaus, und die frühere bleibt im Chat.

Nur der Text kommt zurück. Dateien, die Sie mit der Nachricht gesendet haben, sind weiterhin im Chat. Eine Nachricht, die Ihre Organisation abgelehnt hat, hat kein **Erneut verwenden**, weil ihr Text nicht aufbewahrt wird.

## Eine Antwort kopieren {#copy-an-answer}

Wählen Sie unter einer Antwort **Kopieren**, um sie anderswo zu verwenden. Ein Codeblock hat darüber eine eigene Schaltfläche (**Code kopieren**), eine Tabelle darunter (**Tabelle kopieren**). Hat es geklappt, steht dort kurz **Kopiert**.

??? info "Was eine Kopie enthält"
    - Eine Antwort und eine Tabelle werden zweifach kopiert: mit Formatierung und als reiner Text. Das Programm, in das Sie einfügen, nimmt eines von beiden.
    - Die formatierte Kopie trägt ein Kennzeichen, das Sie normalerweise nicht sehen. Es sagt, dass eine KI den Text erzeugt hat. Hat die Antwort einen signierten Beleg, nennt das Kennzeichen ihn. Bitte lassen Sie das Kennzeichen stehen. Manche Editoren und E-Mail-Programme verwerfen es beim Einfügen oder Speichern.
    - Der reine Text einer Antwort ist die Antwort, wie sie gespeichert ist, ohne dieses Kennzeichen. In einer Tabellenkalkulation landet jede Zelle einer kopierten Tabelle in einer eigenen Zelle. Text, der mit `=`, `+`, `-` oder `@` beginnt, kann dort zur Formel werden, in einer Tabelle und auch in einer ganzen Antwort. Prüfen Sie solchen Text, bevor Sie ihn einfügen. Warnt die Tabellenkalkulation vor aktiven Inhalten, fügen Sie ohne diese ein oder lassen Sie sie ausgeschaltet.
    - **Code kopieren** kopiert nur den reinen Text, ohne das Kennzeichen.
    - Die formatierte Kopie enthält keine Bilder. Hat ein Bild eine Beschreibung, steht sie an seiner Stelle.

    Wie Sie einen Text später prüfen, steht unter [Inhalte prüfen](checking-content.md).

## Titel, Projekte und Suche {#titles-projects-and-search}

![Die Seitenleiste: „Neuer Chat“, „Chats durchsuchen“, ein Projekt mit Einstellungen und Papierkorb, und die Chats nach Tagen](../images/use/chat-sidebar.png)

- **Einen Chat umbenennen:** Wählen Sie den Stift neben seinem Titel in der oberen Leiste.
- **Projekte** fassen Chats zusammen. Wählen Sie **Neues Projekt** neben **Projekte**. Die **Projekteinstellungen** eines Projekts enthalten eine Beschreibung, einen **System-Prompt** (Anweisungen, die jeder Nachricht in seinen Chats vorangestellt werden) und **Dateien** (Dateien, die mit jeder Nachricht in seinen Chats mitgehen). Eine Datei, die zu lang ist, um ganz mitzugehen, wird stattdessen durchsucht: Das Modell sucht die Teile heraus, die es braucht. In den **Projekteinstellungen** können Sie auch das Standardmodell des Projekts festlegen: Seine neuen Chats beginnen damit.
- **Einen Chat in ein Projekt verschieben:** Ziehen Sie ihn auf das Projekt, oder verwenden Sie **In Projekt verschieben**.
- **Chats durchsuchen** findet Chats schon während der Eingabe anhand ihres Titels, nicht anhand dessen, was darin geschrieben wurde.

![„Chats durchsuchen“ mit einem eingegebenen Wort: Die Seitenleiste listet die Chats, deren Titel passt](../images/use/chat-search.png)

??? info "Mehr zur Seitenleiste"
    Die Seitenleiste listet Ihre neuesten Chats danach, wann Sie sie genutzt haben (**Heute**, **Gestern**, **Letzte 7 Tage**, **Letzte 30 Tage**, **Älter**); **Mehr anzeigen** lädt ältere. **Einklappen** (der Pfeil unten) klappt sie zu einem schmalen Streifen zusammen, das Logo öffnet sie wieder. Auch der schmale Streifen hat eine Schaltfläche **Neues Projekt**: Sie öffnet die Seitenleiste, und das Namensfeld ist bereit. **Kein Projekt** unter **In Projekt verschieben** nimmt einen Chat aus seinem Projekt. Ihre Chats gehören Ihnen: Aus dem Chat heraus lässt sich ein Chat nicht mit Kollegen teilen.

!!! warning "Löschen lässt sich nicht rückgängig machen"
    **Löschen** bei einem Chat fragt zuerst nach. Wenn Sie bestätigen, wird er sofort entfernt und lässt sich nicht zurückholen. Auch beim Löschen eines Projekts wird zuerst nachgefragt; danach werden alle Chats darin endgültig gelöscht. Was mit gelöschten Chats auf dem Server geschieht, steht unter [Ihre Daten und Datenschutz](privacy.md#deleting).

## Auf dem Smartphone {#on-a-phone}

![Der Chat auf dem Smartphone, mit der runden Menü-Schaltfläche in der unteren Ecke](../images/use/chat-phone.png){ width="280" }

Die Seitenleiste öffnen Sie mit der runden Menü-Schaltfläche in einer unteren Ecke oder mit dem Logo. Mit **Menü-Schaltfläche** (**Links** oder **Rechts**) in der Seitenleiste legen Sie die Schaltfläche auf die Seite Ihres Daumens. Auf dem Smartphone beginnt die Eingabetaste eine neue Zeile, die Senden-Schaltfläche sendet, und die Aktionen eines Chats (**In Projekt verschieben**, **Löschen**) liegen hinter seiner Schaltfläche ⋮.

## Wenn es nicht funktioniert {#when-it-does-not-work}

| Sie sehen | Was Sie tun |
|---|---|
| **Keine Modelle** neben dem Nachrichtenfeld | Ihnen wird noch kein Modell angeboten. Wenden Sie sich an Ihren Administrator. |
| **A reply is still being written in this chat. Wait for it, or stop it.** | Warten Sie auf die Antwort oder stoppen Sie sie, und senden Sie dann erneut. |
| **Anfragelimit erreicht** mit **Replies are being written in 3 of your chats. Wait for one to finish.** | Sie haben die Zahl der Antworten erreicht, die gleichzeitig geschrieben werden können. Wählen Sie **Erneut versuchen**, sobald eine fertig ist. |
| **Anfragelimit erreicht** mit **Erneut versuchen in N s.** | Ihre Organisation begrenzt, wie viele Anfragen in einem Zeitraum gesendet werden können. Warten Sie, und wählen Sie dann **Erneut versuchen**. |
| **The model did not start its reply within … s; it may be busy.** | Viele Personen nutzen gerade dieses Modell. Wählen Sie **Erneut versuchen**, versuchen Sie es später oder wählen Sie ein anderes Modell. |
| **Der Server wurde neu gestartet, während diese Antwort geschrieben wurde.** | Wählen Sie **Erneut versuchen**. |
| **Nur als reiner Text kopiert, ohne Formatierung** | Der Browser hat den Text übernommen, die Formatierung nicht. Fügen Sie den Text so ein, oder versuchen Sie es mit einem anderen Browser. |
| **Nicht kopiert: Der Browser hat es abgelehnt** | Markieren Sie den Text und kopieren Sie ihn mit Strg+C (auf dem Mac mit Cmd+C). |
| **Image generation is turned off in this version. …** | Das Modell hat mit einem Bild geantwortet, oder die Anfrage hat eines verlangt. Diese Version erzeugt keine Bilder: Bitten Sie um eine Antwort in Worten, oder wählen Sie ein anderes Modell. |
| **… wurde nicht gesendet: Das Bild konnte nicht gelesen werden. …** | Die Datei ist beschädigt oder hat ein anderes Format, als ihr Name sagt. Speichern Sie sie als PNG oder JPEG und hängen Sie sie erneut an. |
| **… wurde nicht gesendet: Die Bilder zusammen liegen über der Grenze für eine Anfrage. …** | Der Chat hat mehr Bilder, als eine Frage aufnehmen kann (siehe [Wissen](knowledge.md)). Fragen Sie in einem neuen Chat nach den älteren, oder verkleinern Sie die Bilder. |
| **Das Modell kann keine Bilder lesen. …** | Der Chat konnte vor dem Senden nicht warnen: Er wusste nicht, dass dieses Modell keine Bilder lesen kann. **Erneut versuchen** sendet das Bild noch einmal und hilft daher nicht. Wählen Sie ein anderes Modell, oder senden Sie die Nachricht ohne das Bild erneut. Fragen Sie Ihren Administrator, welche Modelle Bilder lesen können. |
