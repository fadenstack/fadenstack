# Netzwerk und Ports {#network-and-ports}

Welche Verbindungen eine Installation aufbaut, zwischen welchen Maschinen, auf welchen Ports, und welche davon
verschlüsselt sind. Nutzen Sie diese Seite, um Firewalls einzurichten und um zu entscheiden, welche Netzwerke sich
die Maschinen teilen.

## Auf einen Blick {#at-a-glance}

| Von | Nach | Port | Was darüber läuft | Verschlüsselt |
|---|---|---|---|---|
| Browser, API-Clients | Server | 443 (HTTPS), 80 (leitet auf HTTPS um) | Die Konsole, die API, das Gateway (`/v1`) | Ja, sobald HTTPS an ist |
| GPU-Maschinen | Server | 443, oder 80, solange HTTPS aus ist | Die Verbindung des Agents: Befehle, Status, Downloads des Agents, der Runtime-Images und der Modelle, Logs | Ja, sobald HTTPS an ist |
| Server | Head-Maschine jedes Clusters | Der Serving-Port des Clusters (standardmäßig 8010) | Jeder Prompt und jede Antwort, vom Gateway zu den Modellen | Ja (gegenseitiges TLS). Nicht bei einem Cluster, der einen offenen Listener erlaubt oder vor dem Modell-TLS gestartet wurde |
| Server | Eine Maschine mit einem vLLM, das Sie über Fadenstack routen | Der Port dieses vLLM plus 20000 | Prompts und Antworten | Ja, immer (gegenseitiges TLS) |
| Server | Eine GPU-Maschine, auf der eine Runtime läuft | Der Host-Port der Runtime | Prompts und Antworten | Ja (gegenseitiges TLS) |
| Server | Eine Maschine mit einem vLLM, das Fadenstack gefunden hat | Der eigene Port dieses vLLM | Eine Frage nach den Modellen, die es bereitstellt, bevor es geroutet wird und wenn die Konsole es auflistet | Nein |
| Server | Cluster-Maschinen | Die Metrik-Ports von Ray | Metriken: nur Zahlen | Nein |
| Cluster-Maschinen | Untereinander, im Netzwerk des Clusters | Der Head-Port von Ray (standardmäßig 6390) und Ports, die Ray selbst wählt | Steuerung des Clusters, Daten, Aufrufe an Modellkopien auf anderen Maschinen (Prompts eingeschlossen) | Immer authentifiziert; verschlüsselt, sobald **Verkehr zwischen den Maschinen** für den Cluster an ist |
| Cluster-Maschinen | Untereinander, im Netzwerk des Clusters | GPU-zu-GPU (RDMA) | Die Daten eines Modells, solange sich eine Kopie über mehrere Maschinen erstreckt | Nein: lässt sich nicht verschlüsseln |
| Cluster-Maschinen | Untereinander, im Netzwerk des Clusters | 8271, während eine Kopie läuft | Das Runtime-Image, weitergegeben von einer Maschine, die es hat | Nein: gegen seinen Digest geprüft |
| Server | Das Internet | 443 | Abrufen von Images, Modell-Downloads, externe Provider und MCP-Server, die Sie anbinden | Ja |

Die Maschinen öffnen keinen Port, über den der Server sie steuert: Ihre Agenten bauen die Verbindung zum Server
selbst auf und halten sie offen. Damit Modelle Anfragen beantworten können, muss der Server die Head-Maschine des
Clusters jedoch auf ihrem Serving-Port erreichen, und die Maschinen eines Clusters müssen einander direkt erreichen.
Eine Maschine hinter NAT kann keinem Cluster beitreten, dessen andere Maschinen auf der anderen Seite des NAT stehen.

Wie jede dieser Verbindungen geschützt ist und was Sie dafür einschalten: [HTTPS und Vertrauen](https.md).

## Wo der Server stehen sollte {#where-to-place-the-server}

Stellen Sie den Server in ein privates Netzwerk, zum Beispiel in das Ihres Unternehmens. Wer an einem anderen Ort
arbeitet, verbindet sich über ein VPN. Wer den Server erreicht, kann auf der Anmeldeseite Passwörter ausprobieren.
Auch eine Sicherheitslücke ließe sich nutzen, bevor Sie die Korrektur installiert haben.

| Von wo der Server erreichbar ist | Empfehlung |
|---|---|
| Aus Ihrem privaten Netzwerk, von außen über ein VPN | Empfohlen. Verwenden Sie ein VPN, das einen zweiten Faktor verlangt |
| Aus dem Internet, aber nur von Adressen, die Sie erlauben | Möglich, zum Beispiel für ein zweites Büro mit fester Adresse. Siehe [unten](#if-the-server-is-reachable-from-the-internet) |
| Aus dem ganzen Internet | Nicht empfohlen |

Ein gemieteter Server im Rechenzentrum hat meist eine öffentliche Adresse. Schließen Sie seine Ports 80 und 443 in der
Firewall des Anbieters, und verbinden Sie sich auch mit ihm über ein VPN.

Stellen Sie auch die GPU-Maschinen in ein privates Netzwerk. Der Server verbindet sich mit ihnen
(siehe [Die Maschinen und der Server](#the-machines-and-the-server)).

### Was einen Zugang aus dem Internet braucht {#what-needs-a-way-in-from-the-internet}

Seine Verbindungen ins Internet baut der Server selbst auf
(siehe [Was ins Internet geht](#what-reaches-the-internet)). Nur zwei Funktionen brauchen eine Verbindung von außen:

| Funktion | Ohne Zugang von außen |
|---|---|
| [Die öffentliche Prüfseite](../administer/content-marking.md#the-public-check-page) | Personen außerhalb Ihres Netzwerks können sie nicht verwenden |
| [Provisionierung](../administer/sign-in-provisioning.md) aus einem Cloud-Dienst (Enterprise) | Verwenden Sie den Agenten Ihres Identitätsanbieters in Ihrem Netzwerk, wenn er einen hat |

### Wenn der Server aus dem Internet erreichbar ist {#if-the-server-is-reachable-from-the-internet}

1. Erlauben Sie Port 443 nur für die Adressen, die ihn brauchen. Stellen Sie das in der Firewall Ihres Netzwerks oder
   des Anbieters ein. Eine Regel in `ufw` auf dem Server schützt diese Ports nicht, denn
   [von Docker veröffentlichte Ports umgehen sie](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw).
2. Lassen Sie HTTPS eingeschaltet, mit einem Zertifikat, das Browser ohne Warnung annehmen
   (siehe [Ihr eigenes Zertifikat](https.md#your-own-certificate)).
3. Installieren Sie Sicherheitsupdates, sobald sie erschienen sind. Die Konsole zeigt Administratoren neue Releases an
   (siehe [Wie Sie von einem neuen Release erfahren](upgrading.md#how-you-hear-about-a-new-release)).
4. Geben Sie jedem Superuser ein langes Passwort, das er nirgendwo sonst verwendet. Die eigene Anmeldung von Fadenstack
   hat keinen zweiten Faktor. Mit Enterprise können sich Benutzer über
   [Ihren Identitätsanbieter](../administer/sign-in.md) und dessen zweiten Faktor anmelden. Superuser behalten hier ihr
   Passwort.
5. [Entziehen Sie den Zugang](../administer/users.md#end-someones-access), wenn ihn jemand nicht mehr braucht, und
   widerrufen Sie API-Tokens, die niemand verwendet.

!!! warning "Ein Proxy mit eigener Anmeldeseite"
    Ein solcher Proxy hält auch Programme auf, die seine Anmeldeseite nicht verwenden können. Das sind API-Clients, die
    Agenten in Office, in Chrome und auf dem Desktop und die GPU-Maschinen. Lassen Sie diese über das private Netzwerk
    oder ein VPN zu.

    Fadenstack sieht dann für alle, die über den Proxy kommen, dessen Adresse. Die Grenzen für Anmeldeversuche zählen
    diese Benutzer zusammen, und das Audit-Protokoll zeigt die Adresse des Proxys. Um das zu ändern, benennen Sie den
    Proxy (siehe [Ein Proxy oder Tunnel vor dem Server](#a-proxy-or-tunnel-in-front-of-the-server)).

### Ein Proxy oder Tunnel vor dem Server {#a-proxy-or-tunnel-in-front-of-the-server}

Ein Proxy, ein Load Balancer oder ein Tunnel vor dem Server gibt Fadenstack für alle, die darüber kommen, seine eigene
Adresse weiter. Fadenstack kann diese Benutzer dann nicht an ihrer Adresse unterscheiden:

- Die Grenzen für Anmeldeversuche zählen sie zusammen.
- Das Audit-Protokoll zeigt die Adresse des Proxys.
- Meldet jemand eine App an, kann die Seite nicht erkennen, aus welchem Netzwerk die App gefragt hat. Sie bittet
  deshalb darum, den Code einzugeben, den die App zeigt.

Gibt der Proxy die Adresse der Besucher in `X-Forwarded-For` weiter, benennen Sie ihn. Tragen Sie seine Adresse oder
sein Netzwerk in `~/fadenstack/.env` ein und übernehmen Sie die Einstellung mit `faden up nginx`:

```bash
FADEN_TRUSTED_PROXIES=192.0.2.10
```

Trennen Sie mehrere Einträge mit Kommas. Fadenstack übernimmt die Adresse eines Besuchers nur von einem benannten
Proxy und nur aus `X-Forwarded-For`. Denselben Header von jeder anderen Adresse beachtet es nicht. Benennen Sie nur
Proxys, die Sie selbst betreiben, und nur deren eigene Adressen: Ein benannter Proxy kann jede beliebige Adresse
weitergeben. Jeder Rechner in einem benannten Netzwerk kann das ebenso. Fadenstack lässt einen Eintrag aus, der zu
viele Adressen nennt: ein IPv4-Netzwerk größer als /8 oder ein IPv6-Netzwerk größer als /16. Es lässt auch einen
Eintrag aus, der das Gateway seines eigenen Container-Netzwerks enthält. Über diese Adresse reicht Docker
Verbindungen von überall weiter. Beim Start nennt `faden logs nginx` die benannten Proxys oder sagt, warum ein
Eintrag ausgelassen wurde.

In diesen Fällen kann die Anmeldeseite das Netzwerk weiterhin nicht erkennen:

- Eine Anfrage trägt Proxy-Header (`X-Forwarded-For`, `Forwarded`, `Via` oder `X-Real-IP`), kam aber nicht von einem
  benannten Proxy.
- Ein benannter Proxy gibt keine Adresse weiter, mehr als eine oder einen Wert, der keine Adresse ist.
- Der Proxy läuft auf dem Server selbst. Er erreicht Fadenstack über das Gateway des Container-Netzwerks und lässt sich
  deshalb nicht benennen.
- Die Anfrage kam über Dockers eigenen Proxy zum Server, zum Beispiel über IPv6, wenn das Container-Netzwerk des
  Servers nur IPv4 hat.

Einen Proxy, der gar keinen Header hinzufügt, bemerkt Fadenstack nicht.

## Benutzer und der Server {#users-and-the-server}

Nur der Eingang des Servers ist vom Netzwerk aus erreichbar: Port 443 für HTTPS und Port 80, der nur noch auf HTTPS
umleitet, sobald HTTPS an ist. Die Konsole, die API (`/api`), das OpenAI-kompatible Gateway (`/v1`) und Grafana
(`/grafana/`) sind alle dort erreichbar.

Um andere Ports zu verwenden:

```bash
faden ports                            # zeigt sie und die Adressen, unter denen die Konsole erreichbar ist
faden ports --http 8080 --https 8443   # ändert sie; der Proxy wechselt sofort
```

Sie stehen als `FADEN_HTTP_PORT` und `FADEN_HTTPS_PORT` in `~/fadenstack/.env`. Maschinen und API-Clients brauchen
dann den neuen Port in der Adresse des Servers.

Alles andere auf dem Server lauscht nur auf der Loopback-Adresse und ist vom Netzwerk aus nicht erreichbar:

| Dienst | Port auf der Loopback-Adresse |
|---|---|
| Postgres | 5432 |
| Redis | 6379 |
| RabbitMQ | 5672, 15672 |
| ClickHouse | 8123, 9000 |
| MinIO | 9090, 9091 |
| Prometheus | 9099 |
| Loki | 3100 |
| Grafana | 3001 |
| Langfuse | 3002 |
| Der eigene Port des Gateways | 8001 |
| Einige weitere | `faden doctor` listet sie auf |

Diese Ports müssen auf dem Server selbst trotzdem frei sein; `faden doctor` listet jeden Port auf, den die
Installation verwendet, und ob ein anderes Programm ihn belegt.

!!! warning
    Geben Sie diese Ports nicht im Netzwerk frei. Loki und Prometheus antworten nur mit dem Token, das
    `faden deploy` für jeden der beiden schreibt (`FADEN_LOKI_TOKEN`, `FADEN_PROMETHEUS_TOKEN` in der `.env`).
    Setzen Sie eines von Hand, nehmen Sie mindestens 43 Buchstaben, Ziffern, `-` oder `_`. Sonst bricht `faden up` ab
    und ändert nichts. Grafana lässt nur herein, wer an der Konsole angemeldet ist und Observability-Daten, die Logs
    und das Audit-Log lesen darf. Die Konsole erreicht Loki und Grafana über den Eingang.

## Die Maschinen und der Server {#the-machines-and-the-server}

![Maschine hinzufügen: die Installationszeile und die Adressen des Servers zur Auswahl, jeweils mit der Schnittstelle, zu der sie gehören](../images/operate/add-machine.png){ width="320" }

Jede Maschine muss den Eingang des Servers erreichen, unter der Adresse, die Sie in
**Maschinen → Maschine hinzufügen** auswählen. Der Bereich listet die Adressen des Servers mit der jeweils
zugehörigen Netzwerkschnittstelle auf; wählen Sie eine im Netzwerk, das die Maschine mit dem Server teilt. Der Server
selbst baut keine Verbindungen zum Agent auf.

Für drei Dinge baut der Server allerdings Verbindungen zu den Maschinen auf:

| Für | Der Server verbindet sich mit | Was Sie erlauben |
|---|---|---|
| **Die Modelle** | Der Head-Maschine des Clusters, der das Modell bereitstellt, auf dem Serving-Port des Clusters. Oder der Maschine, auf der eine Runtime läuft, auf dem Host-Port der Runtime. Das Gateway sendet jede Anfrage dorthin | Erlauben Sie dem Server, diesen Port auf jeder Head-Maschine und jeder Maschine mit einer Runtime zu erreichen |
| **Metriken** | Den Maschinen des Clusters: Das Prometheus des Servers sammelt Metriken von ihnen | Blockiert eine Firewall das, zeigt die Cluster-Seite keine Metriken; das Beantworten von Anfragen ist nicht betroffen |
| **Gefundene vLLM** | Jedem vLLM, das er auf einer Maschine gefunden hat, auf dessen eigenem Port: Bevor der Server eines routet, und wenn die Konsole diese auflistet, fragt er jedes, welche Modelle es bereitstellt | Siehe [Vorhandene vLLM-Server](existing-vllm.md) |

## Zwischen den Maschinen eines Clusters {#between-the-machines-of-a-cluster}

Ein Cluster läuft in einem Netzwerk, das alle seine Maschinen teilen: Sie bestätigen es beim Anlegen des Clusters
und können es auf der Seite des Clusters unter **Erweitert** ändern. In diesem Netzwerk müssen die Maschinen einander
ungehindert erreichen:

- der Head von Ray lauscht auf dem Head-Port des Clusters (6390 bei einem neuen Cluster);
- weitere Ports wählt Ray selbst, für seine Knotenverwalter, seine Datenübertragung und seine Worker-Prozesse;
- eine Maschine, die das Runtime-Image braucht, erhält es über dieses Netzwerk von einer Maschine des Clusters, die
  es hat;
- GPU-zu-GPU-Verkehr (RDMA, z. B. RoCE zwischen NVIDIA-DGX-Spark-Maschinen) läuft ebenfalls hier.

Filtern Sie in diesem Netzwerk keine Ports zwischen den Maschinen. Beschränken Sie das Netzwerk selbst auf die
Maschinen des Clusters: ein direktes Kabel, ein eigener Switch oder ein VLAN. GPU-zu-GPU-Verkehr lässt sich nicht
verschlüsseln, und der eigene Verkehr von Ray ist erst verschlüsselt, wenn der Schalter
**Verkehr zwischen den Maschinen** des Clusters an ist.

Ray lauscht auf allen Adressen einer Maschine, nicht nur im Netzwerk des Clusters, und antwortet nur Aufrufern mit
dem Token des Clusters. Sperren Sie die Ports von Ray trotzdem mit der eigenen Firewall der Maschine in jedem anderen
Netzwerk, in dem die Maschine ist (das Büronetz, ein VPN wie Tailscale): Lassen Sie dort nur den Server zu den Ports
durch, die die Tabelle oben für ihn nennt (den Serving-Port, den Port eines gerouteten vLLM, die Metrik-Ports von
Ray), und ssh für die, die die Maschine verwalten.

Auch die Engine (vLLM) öffnet Ports für ihren Verkehr zwischen den Maschinen. Sperren Sie deshalb in den anderen
Netzwerken einer Maschine nicht nur die Ports von Ray, sondern jeden Port außer denen, die der Absatz oben durchlässt.

Eine Maschine, die zu einem laufenden Cluster hinzugefügt wird, wird zuerst geprüft: Sie muss den Head im Netzwerk
des Clusters erreichen (siehe [Cluster](clusters.md#add-machines-to-a-running-cluster)).

## Ports, die auf einer GPU-Maschine frei sein müssen {#ports-a-gpu-machine-must-have-free}

| Port | Auf | Für |
|---|---|---|
| Der Head-Port des Clusters (standardmäßig 6390) | der Head-Maschine | den Head von Ray |
| Der Serving-Port des Clusters (standardmäßig 8010) | der Head-Maschine | die Modelle, hinter dem Proxy, der nur das Gateway durchlässt; mit offenem Listener die Modelle selbst über unverschlüsseltes HTTP |
| Der Serving-Port plus 20000 (standardmäßig 28010) | der Head-Maschine, nur Loopback, solange der Proxy davor steht | die Modelle selbst |
| 8271 | jeder Maschine des Clusters, während sie das Runtime-Image weitergibt | das Runtime-Image für die anderen Maschinen |

Das Dashboard von Ray lauscht nur auf der Loopback-Adresse der Head-Maschine (8265). Belegt etwas auf einer Maschine
bereits einen dieser Ports, kann der Cluster nicht starten, und die Cluster-Seite zeigt den Fehler von Ray, der mit
`Address already in use` endet. Geben Sie den Port frei und wählen Sie dann **Erneut versuchen**. Ein Modell, das
auf einem Port veröffentlicht wird, den ein anderes Programm belegt, wird vor dem Start abgelehnt: „Port … is already
in use on this machine by another program“.

## Was ins Internet geht {#what-reaches-the-internet}

Siehe [Systemanforderungen](requirements.md#what-needs-the-internet). Kurz gesagt: Der Server lädt Images und Modelle
herunter; die Maschinen brauchen nichts aus dem Internet, wenn der Server die Agent-Builds bereithält.
