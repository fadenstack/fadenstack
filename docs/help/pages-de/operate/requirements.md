# Systemanforderungen {#system-requirements}

Was der Server und die GPU-Maschinen brauchen, bevor Sie etwas installieren. Die Größe des Servers richtet sich
nach den Diensten, die er ausführt, und nach den Personen, die sie nutzen; die Größe einer GPU-Maschine nach den
Modellen, die sie ausführt.

## Der Server {#the-server}

| | Minimum | Empfohlen |
|---|---|---|
| Betriebssystem | Linux, x86_64 | |
| CPU-Kerne | 4 | 8 |
| CPU-Befehle | | AVX2, für die PII-Prüfung auf der CPU ([siehe unten](#the-cpu-and-the-pii-check)) |
| Arbeitsspeicher, Kerndienste | 8 GB | 12 GB |
| Arbeitsspeicher, mit mehrsprachigem PII, MCP und Skills | 12 GB | 16 GB |
| Speicherplatz, mit den Runtime-Images für beide Maschinenarten (Standard) | 180 GB | 250 GB, zuzüglich der Größe der Modelle, die Sie bereitstellen wollen |
| Speicherplatz, nur mit den Runtime-Images für x86_64-Maschinen | 70 GB | 120 GB, zuzüglich der Größe der Modelle, die Sie bereitstellen wollen |
| GPU | keine | keine |

`faden doctor` lehnt einen Server mit weniger als 7 GB Arbeitsspeicher ab – so viel meldet ein Server mit 8 GB,
sobald der Kernel seinen Anteil hat – und einen mit weniger als 20 GB freiem Speicherplatz. Das ist seine
Untergrenze für die Dienste allein; die Werte für den Speicherplatz oben enthalten zusätzlich die Runtime-Images,
die `faden deploy` herunterlädt (siehe [Speicherplatz](#disk)).

| Der Server braucht außerdem | |
|---|---|
| **Docker Engine 24 oder neuer mit Compose v2** | Der Benutzer, der `faden` ausführt, muss Docker verwenden dürfen (also in der Gruppe `docker` sein). |
| **Python 3.12 oder neuer** | Mit `pipx` oder `uv`, um das Kommandozeilenwerkzeug `faden` zu installieren. |
| **Für die einzelne Datei `faden` unter Linux** | Einen x86-64-Prozessor mit AVX2 und glibc 2.38 oder neuer. Sie startet auf Ubuntu 24.04 und Debian 13; auf Debian 12 und Ubuntu 22.04 bricht sie mit `GLIBC_2.38 not found` ab. Virtuelle Maschinen: siehe [unten](#the-cpu-and-the-pii-check). Sonst nutzen Sie `pipx` oder `uv`. |
| **Ports 80 und 443 frei** | Auf dem Server. Andere Ports lassen sich wählen; siehe [Netzwerk und Ports](network.md). |
| **Internetzugang während Installation und Upgrade** | Um die Images der Dienste und die Runtime-Images herunterzuladen. Siehe [Was einen Internetzugang braucht](#what-needs-the-internet). |

Rechnen Sie Arbeitsspeicher für alles hinzu, was sonst noch auf dem Server läuft. Der Server braucht keine GPU:
Die Modelle laufen auf den Maschinen, die Sie hinzufügen. Einen Server mit NVIDIA-GPU können Sie zusätzlich als
Maschine hinzufügen.

`faden doctor` prüft einen Host vor der Installation: Arbeitsspeicher, freien Speicherplatz, Docker, Compose und
ob die Ports frei sind, die die Installation nach außen öffnet.

### Was womit wächst {#what-grows-with-what}

| Wenn Sie hinzufügen | Was auf dem Server wächst |
|---|---|
| Personen, die gleichzeitig chatten | Zuerst die CPU-Last des Gateways und der Konsolen-API, dann die Datenbankverbindungen |
| Das PII-Modul | Zusätzlicher Arbeitsspeicher für das gewählte Modell und mehr CPU pro Chat-Runde; mindestens 4 GB für den mehrsprachigen PII-Container zusätzlich zu den anderen Diensten einplanen |
| MCP-Tools, Skills | Einige hundert MB Arbeitsspeicher |
| Modelle | Speicherplatz: Jedes Modell wird auf den Server heruntergeladen und von dort auf die Maschinen kopiert |
| GPU-Maschinen | Die Runtime-Images jeder Maschinenart auf der Festplatte; bei CPU und Arbeitsspeicher nichts Messbares |
| Tracing | Speicherplatz für den Trace-Speicher |

Um die Dienste nach einer Änderung der Hardware neu zu bemessen, führen Sie `faden tune` und danach `faden up` aus.
Auch `faden module enable` und `faden module disable` bemessen sie neu und melden, wenn der Arbeitsspeicher für das
Eingeschaltete nicht reicht; `faden up` wendet es dann an.

PII kann eine kompatible lokale NVIDIA-GPU oder ohne GPU die CPU verwenden. Die CPU-Verarbeitung ist bei
gleichzeitigen Anfragen und langen Dokumenten langsamer. `faden doctor` zeigt Kompatibilität und CPU-Kapazität.
Siehe [Lokale PII-Verarbeitung auf CPU oder GPU](installing.md#local-pii-on-cpu-or-gpu).

### Die CPU und die PII-Prüfung {#the-cpu-and-the-pii-check}

Auf einem Server ohne GPU läuft die PII-Prüfung auf der CPU und braucht deren AVX2-Befehle, um schnell zu sein:
Ohne sie läuft sie etwa dreimal langsamer, und ein langer Text überschreitet seine Zeit eher (siehe
[Lokale PII-Verarbeitung auf CPU oder GPU](installing.md#local-pii-on-cpu-or-gpu)). Die meisten x86_64-Prozessoren
der letzten zehn Jahre haben AVX2; auf dem Server zeigt `grep -c avx2 /proc/cpuinfo` eine Zahl über 0, wenn es
vorhanden ist.

Eine virtuelle Maschine verbirgt es oft: Ein allgemeiner CPU-Typ wie die Voreinstellung von QEMU (`qemu64`,
angezeigt als „QEMU Virtual CPU“) oder bei Proxmox `kvm64` und `x86-64-v2-AES` hat kein AVX2. Geben Sie der
virtuellen Maschine des Servers den CPU-Typ des Hosts und starten Sie sie neu: bei Proxmox den CPU-Typ `host`, oder
`x86-64-v3`, wo virtuelle Maschinen zwischen Hosts mit verschiedenen Prozessoren wechseln; bei anderen Hypervisoren
die Einstellung, die die Prozessorfunktionen des Hosts durchreicht.

??? info "Mehr zur Bemessung der Dienste"
    `faden deploy` und `faden upgrade` bemessen die Dienste für den Host, auf dem sie laufen: wie viele
    Worker-Prozesse jeder Dienst bekommt und wie viele Datenbankverbindungen Postgres annimmt.

### Speicherplatz {#disk}

| Was | Größe | Nötig |
|---|---|---|
| Images der Dienste | etwa 17 GB | immer |
| Runtime-Images, x86_64-Maschinen | etwa 44 GB (drei Images mit je etwa 14,5 GB) | wenn Sie x86_64-GPU-Maschinen hinzufügen |
| Runtime-Images, Maschinen vom Typ NVIDIA DGX Spark | etwa 104 GB (drei Images mit 33 bis 35 GB) | wenn Sie DGX-Spark-Maschinen hinzufügen |
| Modellspeicher | die Modelle, die Sie bereitstellen | immer |
| Datenbank | wächst mit dem Chatverlauf | immer |
| Trace-Speicher | wächst mit den Traces | wenn Tracing eingeschaltet ist |

Der Server hält die Runtime-Images jeder Maschinenart vor, weil die Maschinen sie vom Server herunterladen, nicht
aus dem Internet. Ein Release legt drei pro Maschinenart fest: das Standard-Image und zwei ältere. Ohne weitere
Angabe lädt `faden deploy` sie für beide Maschinenarten herunter, zusammen etwa 148 GB zusätzlich zu den Images der
Dienste. Haben Sie nur eine Maschinenart, installieren Sie mit `faden deploy --runtime-images x86_64`
oder `--runtime-images aarch64`. Die Runtime-Images brauchen dann etwa 44 GB für x86_64 oder etwa 104 GB für DGX
Spark. `faden runtime-images --check` zeigt, was der Server vorhält.

!!! warning "Die Standard-Aufteilung der Festplatte bei Ubuntu Server"
    Auf einer großen Festplatte gibt das Installationsprogramm von Ubuntu Server dem Root-Dateisystem ein
    logisches Volume von etwa 100 GB und lässt den Rest der Festplatte ungenutzt. Das läuft voll, während die
    Runtime-Images heruntergeladen werden. Vergrößern Sie es vor der Installation, z. B. mit
    `sudo lvextend -r -l +100%FREE /dev/ubuntu-vg/ubuntu-lv`, oder installieren Sie mit `--runtime-images` für die
    Maschinen, die Sie haben.

Sicherungen landen standardmäßig auf derselben Festplatte; lassen Sie Platz dafür, oder legen Sie sie woanders
ab (siehe [Sicherungen](backups.md)).

## GPU-Maschinen {#gpu-machines}

| | |
|---|---|
| Betriebssystem | Linux: x86_64, oder aarch64 nur auf NVIDIA DGX Spark |
| GPU | Nur NVIDIA, mit funktionierendem Treiber: `nvidia-smi` muss Ihre Karte anzeigen |
| Container | Docker oder Podman, laufend und nutzbar für den Benutzer, unter dem der Agent läuft, mit Zugriff auf die GPU (bei Docker: das NVIDIA Container Toolkit) |
| Dienstverwaltung | systemd: Der Agent läuft als Systemdienst oder, wenn er ohne `sudo` installiert wurde, als Benutzerdienst |
| Speicherplatz | Etwa 15 GB für das Runtime-Image auf x86_64 oder 35 GB auf einer DGX Spark, plus Platz für die Modelle, die die Maschine ausführt. Ein Wechsel der Runtime braucht, solange er läuft, Platz für ein zweites Image |
| Netzwerk | Die Maschine muss den HTTPS-Port des Servers erreichen. Der Server muss den Modell-Port der Maschine erreichen. Maschinen in einem Cluster müssen einander erreichen. Siehe [Netzwerk und Ports](network.md) |

Zwei Maschinenarten werden unterstützt, jede mit eigenem Runtime-Image:

- **x86_64-Maschinen mit NVIDIA-GPUs**, von der Turing-Generation bis Blackwell. Die Karte **Laufzeit** des Clusters
  zeigt **Zertifiziert** für die beiden Images mit vLLM 0.31.0 und **Nicht zertifiziert** für das ältere mit
  vLLM 0.26.0.
- **NVIDIA DGX Spark** (GB10, aarch64).

Bei den x86_64-Images heißt **Zertifiziert**, dass das Image den eigenen Runtime-Test von Fadenstack mit 12 Prüfungen
auf einer TITAN RTX (einer Turing-GPU) bestanden hat. Es ist kein Zertifikat einer anderen Stelle.

Andere Maschinen werden nicht unterstützt.

??? info "Was mit anderen Maschinen geschieht"
    Eine Maschine ohne NVIDIA-GPU oder mit einer anderen Prozessorarchitektur kann beitreten, aber keinem Cluster
    zugeordnet werden: Der Cluster-Assistent meldet, dass kein zertifiziertes Runtime-Image auf ihr läuft. Einer
    anderen aarch64-Maschine mit NVIDIA-GPU wird das Image für DGX Spark angeboten, das nicht für sie gemacht ist.

!!! note
    Ein Modell läuft jeweils auf einer GPU-Art. Gemischte Maschinen können sich einen Cluster teilen, aber jede
    Kopie eines Modells landet auf Maschinen einer Art. Maschinen, die gemeinsam ein Modell ausführen sollen,
    brauchen dieselben GPUs.

Der GPU-Speicher entscheidet, welche Modelle passen. Der Modell-Marktplatz zeigt für jedes Modell und jeden
Cluster, ob es auf einen Teil eines Beschleunigers passt, auf einen ganzen, verteilt auf mehrere oder gar nicht
(siehe [Modelle](../administer/models.md)).

## Was einen Internetzugang braucht {#what-needs-the-internet}

| Wer | Erreicht | Wann |
|---|---|---|
| Server | Container-Registries: `ghcr.io`, Docker Hub, `nvcr.io` (NGC von NVIDIA) und die anderen, aus denen die Images stammen | bei Installation und Upgrade, und wenn ein Administrator ein Image herunterlädt: mit **Image herunterladen** beim Einrichten einer Runtime, auf der Seite **Images** oder mit `faden runtime-images` |
| Server | `fadenstack.com`: die signierten Listen der Releases und der Apps | einmal am Tag, und `faden`, wenn es läuft, höchstens einmal am Tag, um Administratoren über neue Releases zu informieren; über die Installation wird nichts gesendet (siehe [Wie Sie von einem neuen Release erfahren](upgrading.md#how-you-hear-about-a-new-release)) |
| Server | Hugging Face | beim Herunterladen von Modellen |
| Server | `recipes.vllm.ai`: die von vLLM empfohlenen Einstellungen für ein Modell | wenn der Modell-Marktplatz Einstellungen für ein Modell vorschlägt |
| Server | Externe Modell-Provider, externe MCP-Server | wenn der Administrator welche anbindet |
| Server | Fehlerberichterstattung, Tracing oder ein Dokumentkonverter auf einer anderen Maschine | wenn der Administrator so etwas einrichtet |
| Server | GitHub | um seine eigene Kopie der Agent-Builds zu prüfen, falls er eine vorhält |
| GPU-Maschinen | GitHub (die Releases des Projekts) | beim Installieren oder Aktualisieren des Agenten, sofern der Server die Agent-Builds nicht vorhält |
| GPU-Maschinen | Hugging Face | nur in einem Cluster, der so eingestellt ist, dass seine Maschinen Modelle selbst herunterladen |
| GPU-Maschinen | Die Container-Registry des Images einer Runtime | nur für eine Runtime, die ihr Image selbst holt. In der Konsole ist das eine mit der Modellquelle **Von Hugging Face herunterladen**. Über die API auch eine ohne festgelegte Image-Quelle |
| GPU-Maschinen | `usage-stats.ray.io`: die Nutzungsstatistik von Ray | einmal pro Stunde, nur von einem Cluster, der vor Release 0.7.3 gestartet wurde (siehe unten) |

Abgesehen von diesen Zeilen bekommt eine Maschine das Runtime-Image und die Modelle vom Server. Eine Maschine ohne
Internetzugang funktioniert, wenn der Server die Agent-Builds vorhält und nichts auf der Maschine aus dem Internet
holt. Siehe [Maschinen ohne Internetzugang](machines.md#machines-without-internet-access).

Ray, die Komponente, die die Modelle auf den GPU-Maschinen ausführt, kann eine Nutzungsstatistik an
`usage-stats.ray.io` senden. Ab Release 0.7.3 schaltet Fadenstack sie beim Start eines Clusters ab.

Ein Cluster, der mit einem älteren Release gestartet wurde, sendet sie weiter einmal pro Stunde, auch nach dem
Upgrade des Servers. Um das zu beenden,
[stoppen Sie den Cluster und starten Sie ihn neu](clusters.md#stop-start-and-delete). Seine Modelle antworten erst
wieder, wenn er läuft. Können Sie ihn noch nicht stoppen, sperren Sie `usage-stats.ray.io` für die GPU-Maschinen.

Jede dieser Meldungen enthält Versionen, eine Sitzungskennung, die Zahl der Maschinen, CPUs und GPUs, die Größe des
Arbeitsspeichers und den Hardwaretyp. Sie nennt auch die Architektur jedes laufenden Modells und wie es
bereitgestellt ist. Wie jede Anfrage trägt sie die IP-Adresse der Maschine. Prompts, Dokumente, Antworten,
Modellnamen oder Benutzernamen enthält sie nicht.
