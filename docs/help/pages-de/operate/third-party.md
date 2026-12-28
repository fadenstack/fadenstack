# Komponenten von Drittanbietern {#third-party-components}

Was der Server und die GPU-Maschinen außer dem eigenen Code von Fadenstack ausführen und wessen Bedingungen dafür
gelten. Diese Seite ist ein Nachschlagewerk für Lizenz- und Compliance-Prüfungen.

Der eigene Code von Fadenstack, seine Konfiguration und seine Dateien der Installation stehen unter der
Apache License 2.0: die Dienste des Servers, das Kommandozeilenwerkzeug `faden`, der Node-Agent und der
Runtime-Helfer. Diese Lizenz ändert nichts an den Bedingungen der unten aufgeführten Komponenten. Zu jedem Release
werden Softwarestücklisten (SBOMs) im Format CycloneDX 1.6 für seine Artefakte veröffentlicht; sie listen die darin
gefundenen Pakete auf. In den SBOMs der Server-Images fehlen native Bibliotheken, die manche Python-Pakete mitbringen,
zum Beispiel Pillow und cryptography. Die SBOMs der Programme `faden`, des Wheels und des Quellarchivs sind
unvollständig (siehe SECURITY.md). Für die GPU-Runtime-Images mit dem Tag `ray2.58-vllm0.31.0-2` gibt es SBOMs im Format
SPDX 2.3 in [einem eigenen
GitHub-Release](https://github.com/fadenstack/fadenstack/releases/tag/runtime-ray2.58-vllm0.31.0-2). Sie listen die in
den Images gefundenen Pakete auf. Für ältere Runtime-Tags gibt es keine SBOMs. Eine SBOM ist ein Verzeichnis, keine
Einräumung von Rechten: Maßgeblich sind die Lizenzdateien und -hinweise in jedem Image.

In den SBOMs der Server-Images fehlen auch die Rust-Crates, die in Python-Pakete hineinkompiliert sind, zum Beispiel
pydantic-core, cryptography, tokenizers und hf-xet. Manche dieser Pakete bringen eigene SBOMs in `.dist-info/sboms/`
mit, die der Scanner nicht liest.

## Auf dem Server {#on-the-server}

`faden deploy` lädt die eigenen Images von Fadenstack und diese Images von Drittanbietern herunter, jedes unter
seinen eigenen Bedingungen:

| Komponente | Was sie hier tut |
|---|---|
| nginx | Der Eingang: HTTPS, die Konsole, `/api`, `/v1` |
| PostgreSQL mit pgvector | Alle relationalen Daten und die Vektoren für die Dokumentsuche |
| Redis | Leases, Ratenbegrenzungen, Cache |
| RabbitMQ | Nachrichten zwischen den Diensten |
| ClickHouse | Der Trace-Speicher hinter Langfuse |
| MinIO | Der Dateispeicher hinter Langfuse |
| Langfuse (web und worker) | Traces der Anfragen, wenn das Tracing eingeschaltet ist (standardmäßig ist es aus) |
| Prometheus | Metriken |
| Loki | Logs |
| Grafana | Dashboards |
| Grafana Alloy | Sammelt die Container-Logs des Servers |

In den eigenen Images von Fadenstack:

| Image | Inhalte von Drittanbietern | Bedingungen |
|---|---|---|
| Alle Dienst-Images | Python-Pakete aus den Lock-Dateien der Dienste, das Python-Basis-Image, Betriebssystempakete | Jedes behält seine eigene Lizenz, und seine Lizenzdateien bleiben im Image; die SBOM des Images listet sie auf, mit den oben genannten Grenzen. Die Images der Konsolen-API und des Gateways enthalten lxml 6.2.1, das GNU libiconv 1.18 (LGPL-2.1-or-later) statisch einbindet. Die Quellen sind [libiconv 1.18](https://ftp.gnu.org/pub/gnu/libiconv/libiconv-1.18.tar.gz) und das [Quellarchiv von lxml 6.2.1](https://files.pythonhosted.org/packages/7c/b6/bf9f4746ced527642368ca56a9afe7f8c640fbf672c0f3d64d90f3d4a11f/lxml-6.2.1.tar.gz). Das Image provenance und die PII-Images, deren Tag auf `-cpu` oder `-gpu` endet, enthalten außerdem libgomp aus GCC 8.5.0. Es kommt mit torch (2.14.1+cpu in provenance, 2.10.0+cpu und 2.10.0+cu128 in PII) und steht unter GPL-3.0-or-later mit der GCC Runtime Library Exception. Den Quellcode gibt es bei [GCC](https://gcc.gnu.org/). In den Images Konsolen-API, Gateway, base, MCP, skills, PII und provenance haben manche Bibliotheken in Python-Paketen keine eigenen Lizenzdateien. Ihre Texte stehen in [THIRD-PARTY-LIBRARIES-SERVER-IMAGES.txt](https://github.com/fadenstack/fadenstack/blob/f44952272f092f8ef1aa01fee38ac5efc60b8a42/THIRD-PARTY-LIBRARIES-SERVER-IMAGES.txt). Den Quellcode der Betriebssystempakete unter GPL oder LGPL gibt es auf [snapshot.debian.org](https://snapshot.debian.org) für die Versionen, die die SBOM nennt |
| Konsole (Frontend) | npm-Pakete (React, React Router, MUI und andere); die Schriften Inter und Sora, ausgeliefert von der Konsole selbst | Jedes npm-Paket behält seine eigene Lizenz; Inter und Sora stehen unter der SIL Open Font License 1.1. Die Konsole liefert die Lizenztexte von allem, was in ihr gebündelt ist, unter `/third-party-licenses.md` aus, und die von dem, was die Build-Werkzeuge hinzufügen, unter `/licenses/supplement.md` |
| Hilfe (von der Konsole unter `/help` ausgeliefert) | Zensical, seine Symbole (Lucide, Material Design Icons), die Schriften IBM Plex Sans, IBM Plex Mono und Sora | Zensical: MIT. Lucide: ISC. Material Design Icons: Pictogrammers Free License. Die Schriften: SIL Open Font License 1.1; „Plex“ ist ein reservierter Schriftname, deshalb sind die IBM-Plex-Dateien die von IBM, unverändert. Die Texte liegen unter `/help/assets/licenses/` und `/help/assets/fonts/` |
| Konsolen-API, Gateway, PII | Swagger UI und ReDoc, für die Seiten der API-Dokumentation | Swagger UI: Apache License 2.0. ReDoc: MIT. Ihre Lizenz- und Hinweisdateien liegen daneben |
| PII | Die Sprachpakete von spaCy, unverändert: Englisch im Standard-Image; Englisch, Deutsch, Französisch und Spanisch in den Images, deren Tag auf `-cpu` oder `-gpu` endet. Das `-gpu`-Image enthält auch Software von NVIDIA, die PyTorch und Triton mitbringen | Englisch und Deutsch: MIT. Französisch: LGPL-LR (Lesser General Public License for Linguistic Resources). Spanisch: GNU GPL 3.0. Ihre Lizenzdateien und die Lizenzen der Daten, mit denen sie trainiert wurden, bleiben im Image. Ab 0.7.3 liegen die Paketdateien für Französisch und Spanisch jedem Release auf GitHub bei. Die Software von NVIDIA steht unter den Bedingungen von NVIDIA: siehe [NVIDIA-Komponenten](#nvidia-components) |

`faden deploy` lädt das Erkennungsmodell der Images mit `-cpu` und `-gpu` von Hugging Face herunter: GLiNER
(`patronus-studio/gliner_small-v2.5-edge`) oder GLiNER2 (`fastino/gliner2-privacy-filter-PII-multi`). Es lädt eine
feste Revision und prüft sie gegen ihre Prüfsumme. Beide Modelle stehen unter der Apache License 2.0. Beide bauen
auf DeBERTa-V3-Modellen von Microsoft auf, die unter der MIT-Lizenz stehen.

Das Werkzeug `faden` enthält die Dateien der Installation; seine Python-Abhängigkeiten installiert pip, und sie
behalten ihre eigenen Lizenzen.
Die eigenständigen Programme `faden` und `faden-agent` bündeln ihre Python-Abhängigkeiten, Python selbst und die
nativen Bibliotheken, die es nutzt (OpenSSL, zlib, libffi, xz und andere). Ab `faden-agent` 0.2.9 und `faden` 0.4.4
legt jedes Release deren Hinweise neben das Programm. Ab `faden` 0.7.4 und `faden-agent` 0.3.0 enthalten
sie den vollständigen Text jeder Lizenz, auf die sie verweisen. Für frühere Releases
siehe [Teile unter GNU GPL und LGPL in den Programmen](#gpl-and-lgpl-binaries).
Die Images, die die Dateien der
Installation nennen, werden separat heruntergeladen und behalten ihre eigenen Bedingungen.

## Auf den GPU-Maschinen {#on-the-gpu-machines}

| Artefakt | Basiert auf | Bedingungen |
|---|---|---|
| Runtime-Image für NVIDIA DGX Spark | Das eigene Image von vLLM (`vllm/vllm-openai`, sein CUDA-13-Build für arm64), mit CUDA und verwandten Paketen von NVIDIA, dazu Ray und zusätzliche Python-Pakete | vLLM und Ray stehen unter Apache-2.0. Die Software von NVIDIA darin (CUDA-Bibliotheken, Entwicklerwerkzeuge, die CUTLASS DSL) steht unter den Bedingungen von NVIDIA, die nicht Open Source sind: siehe [NVIDIA-Komponenten](#nvidia-components). Ihre Lizenzdateien bleiben im Image. Die FFmpeg-Pakete von Ubuntu und einige Python-Pakete darin bringen Bibliotheken unter der GNU GPL oder LGPL mit: siehe [Teile unter GNU GPL und LGPL](#gpl-and-lgpl-parts). |
| Runtime-Image für x86_64-Maschinen | Ein schlankes Python-Basis-Image, Betriebssystempakete, Ray und vLLM aus PyPI und die Python- und CUDA-Pakete, die diese nachziehen | Jede Komponente behält ihre eigene Lizenz. Die Software von NVIDIA darin (CUDA, cuDNN und verwandte Pakete, Entwicklerwerkzeuge, die CUTLASS DSL) steht unter den Bedingungen von NVIDIA, die nicht Open Source sind: siehe [NVIDIA-Komponenten](#nvidia-components). Ihre Lizenzdateien bleiben im Image. Einige Python-Pakete darin bringen Bibliotheken unter der GNU GPL oder LGPL mit: siehe [Teile unter GNU GPL und LGPL](#gpl-and-lgpl-parts). |
| Modell-TLS-Proxy | nginx | Die Lizenz von nginx |
| Die Modelle | Was Sie von Hugging Face bereitstellen oder importieren | Die eigene Lizenz jedes Modells, die der Administrator bei zugangsbeschränkten Modellen auf Hugging Face akzeptiert |

Die Maschinen erhalten diese Images vom Server.

!!! note
    Wenn Sie ein Runtime-Image außerhalb Ihrer Organisation weitergeben, prüfen Sie vorher die genauen Bedingungen
    seines Basis-Images.

## NVIDIA-Komponenten in den Runtime-Images {#nvidia-components}

Beide Runtime-Images enthalten Software von NVIDIA so, wie ihre Upstream-Projekte (vLLM, PyTorch, Triton) und
NVIDIAs eigene Python-Pakete sie verbreiten:

| Komponente | Herkunft | Bedingungen |
|---|---|---|
| CUDA-Bibliotheken (Runtime, cuBLAS, cuDNN, NCCL und andere) | NVIDIAs Python-Pakete (`nvidia-*`); im Image für DGX Spark auch das Basis-Image von vLLM | [CUDA EULA](https://docs.nvidia.com/cuda/eula/index.html) und die eigene Lizenz des jeweiligen Pakets |
| Entwicklerwerkzeuge: `ptxas`, `nvcc`, `nvdisasm`, `cuobjdump` | Das Basis-Image von vLLM, PyTorch, Triton und NVIDIAs Python-Pakete, die damit im laufenden Betrieb GPU-Code übersetzen | [CUDA EULA](https://docs.nvidia.com/cuda/eula/index.html) |
| CUTLASS DSL (`nvidia-cutlass-dsl`) | Eine Abhängigkeit von vLLM | [NVIDIA CUTLASS DSL EULA](https://docs.nvidia.com/cutlass/4.6.0/media/docs/pythonDSL/license.html) |

Auch das PII-Image, dessen Tag auf `-gpu` endet, enthält die CUDA-Bibliotheken von NVIDIA und die Werkzeuge `ptxas`,
`nvdisasm` und `cuobjdump`. Die CUTLASS DSL enthält es nicht.

### In Prüfung {#under-review}

Die Bedingungen von NVIDIA gestatten die Weitergabe einiger dieser Komponenten nicht ausdrücklich: Die Liste der
weitergebbaren Dateien in der CUDA EULA (Anhang A) nennt die Entwicklerwerkzeuge nicht, und die Lizenz der CUTLASS
DSL gestattet nur die Weitergabe ihrer Python-Quelldateien. Große Open-Source-Projekte für Inferenz geben diese
Komponenten auf dieselbe Weise weiter, und die Frage wurde öffentlich gestellt, etwa in
[triton-lang/triton#1618](https://github.com/triton-lang/triton/issues/1618), bislang ohne Antwort von NVIDIA.

Auf Grundlage der verfügbaren Informationen prüfen wir das und werden NVIDIA um Klärung bitten. Bestätigt die
Prüfung, dass eine Komponente in unseren Images nicht weitergegeben werden darf, entfernen wir sie aus künftigen
Images und ändern, wie sie auf Ihre GPU-Maschinen gelangt, etwa indem die Maschinen sie direkt von NVIDIA
herunterladen, mit einem Download-Schritt für Installationen ohne Internetzugang. Bis dahin enthalten die Images
diese Komponenten so, wie ihre Upstream-Projekte sie verbreiten.

Fadenstack ist Software vor Version 1.0 und befindet sich in der Erprobung. Rechteinhaber, die Bedenken zu einer
Komponente in unseren Images haben, erreichen uns über [emagin8.de/contact](https://emagin8.de/contact?subject=Fadenstack); wir
antworten zeitnah.

Die Nutzung von NVIDIA-Software unterliegt den Bedingungen von NVIDIA. Diese Seite dient der Transparenz; sie ist
keine Rechtsberatung und ändert nicht die Bedingungen einer Komponente.

## Teile unter GNU GPL und LGPL in den Runtime-Images {#gpl-and-lgpl-parts}

Einige Pakete in den Runtime-Images bringen native Bibliotheken unter der GNU GPL oder LGPL mit. Das gilt auch für die
Runtime-Images früherer Releases. Die Texte dieser Lizenzen liegen in jedem Image unter `/usr/share/common-licenses/`.

| Bibliothek | Mitgebracht von | Images | Lizenz | Quellcode |
|---|---|---|---|---|
| FFmpeg 9.0.2, mit eingebautem LAME | PyAV 19.0.1 und 19.0.2 | x86_64 | FFmpeg: LGPL-3.0-or-later, so wie gebaut, und es bindet x264 und x265 ein; LAME: LGPL-2.0-or-later | [FFmpeg-Build von PyAV 9.0.2-1](https://github.com/PyAV-Org/pyav-ffmpeg/tree/9.0.2-1) nennt die Quelle jeder Bibliothek und enthält die Patches |
| x264 (core 165) und x265 4.3 | PyAV | x86_64 | GPL-2.0-or-later | Wie oben |
| GnuTLS 3.8.13 mit eigener Kopie von libtasn1, alsa-lib 1.2.14 | PyAV | x86_64 | LGPL-2.1-or-later | Wie oben |
| Nettle 4.0, GMP 6.3.0, libunistring 1.4.2 | PyAV | x86_64 | LGPL-3.0-or-later oder GPL-2.0-or-later | Wie oben |
| libsndfile 1.2.2, mit eingebautem LAME 3.100 und mpg123 1.32.3 | soundfile 0.14.0 | x86_64 | LGPL-2.1-or-later; LAME: LGPL-2.0-or-later; mpg123: LGPL-2.1 | [libsndfile-binaries](https://github.com/bastibe/libsndfile-binaries/tree/a3e6f9769d0c7e91d2d036cf0fdbe5b4bbf18b87) |
| libsoxr 0.1.3, eine geänderte Kopie | soxr 1.1.0 | x86_64 | LGPL-2.1-or-later | Das Quellarchiv von [soxr 1.1.0](https://pypi.org/project/soxr/1.1.0/#files) |
| FFmpeg 8.1.1 | opencv-python-headless 5.0.0.93, PyNvVideoCodec 2.0.4 | Alle | LGPL-2.1-or-later | [ffmpeg.org](https://ffmpeg.org/releases/) |
| libgfortran; libquadmath | numpy, scipy, opencv-python-headless 5.0.0.93 | Alle; libquadmath nur x86_64 | GPL-3.0-or-later mit der GCC Runtime Library Exception; LGPL-2.1-or-later | [GCC](https://gcc.gnu.org/) |
| libgomp (GCC 8.5.0) | torch 2.11.0 und 2.13.0 | Alle | GPL-3.0-or-later mit der GCC Runtime Library Exception | [GCC](https://gcc.gnu.org/) |
| HAProxy 2.8.25, mit libxcrypt 4.5.2 | ray-haproxy 2.8.25, das Ray mitbringt | Alle | HAProxy: GPL-2.0, mit einer Ausnahme für OpenSSL; libxcrypt: LGPL-2.1-or-later | [ray-haproxy](https://github.com/ray-project/ray-haproxy/tree/v2.8.25) |
| libnuma 2.0.16, libnl3 3.7.0, libaio 0.3.112 | NIXL 1.3.1, 1.3.2 und 1.4.1 (nixl-cu12, nixl-cu13) | x86_64 (nur Tag `2.58.0`), DGX Spark | libnuma, libnl3: LGPL-2.1-only; libaio: LGPL-2.0-or-later | Quellpakete von AlmaLinux 8.10: [numactl](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/numactl-2.0.16-4.el8.src.rpm), [libnl3](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/libnl3-3.7.0-1.el8.src.rpm), [libaio](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/libaio-0.3.112-1.el8.src.rpm) |
| FFmpeg 6.1.1, x264, x265 (Pakete von Ubuntu) | Das Basis-Image von vLLM | DGX Spark | GPL-2.0-or-later, so wie Ubuntu sie baut | [Launchpad](https://launchpad.net/ubuntu/+source/ffmpeg) |
| Loader von glibc (`ld-linux-aarch64`) 2.28 | torchvision 0.28.0 | DGX Spark | LGPL-2.1-or-later | [glibc 2.28-251.el8_10.38 (AlmaLinux 8.10)](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/glibc-2.28-251.el8_10.38.src.rpm) |

PyAV und ray-haproxy bringen auch Bibliotheken unter BSD-, MIT- und anderen freizügigen Lizenzen mit. Diese haben im
Image keine eigenen Lizenzdateien. In beiden Runtime-Images bringen auch andere Pakete Bibliotheken ohne die zugehörigen
Lizenztexte oder -hinweise mit, zum Beispiel torchvision, cryptography, hf_transfer und Pillow. Die fehlenden Texte
stehen in
[runtime-image/THIRD-PARTY-LIBRARIES.txt](https://github.com/fadenstack/fadenstack/blob/f44952272f092f8ef1aa01fee38ac5efc60b8a42/runtime-image/THIRD-PARTY-LIBRARIES.txt).
Das Paket pyzmq bringt libzmq mit, das unter der MPL-2.0 steht. Die Datei nennt auch, wo es den Quellcode dazu gibt.

Den Quellcode aller Teile unserer Images unter der GNU GPL oder LGPL stellen wir auch auf Anfrage bereit. Das Angebot gilt
drei Jahre lang nach jedem Release: [emagin8.de/contact](https://emagin8.de/contact?subject=Fadenstack%20source%20request).

## Teile unter GNU GPL und LGPL in den Programmen faden und faden-agent {#gpl-and-lgpl-binaries}

Die Linux-Programme `faden` und `faden-agent` bündeln Bibliotheken aus dem System, auf dem sie gebaut wurden.
Frühere Releases können diese enthalten:

| Bibliothek | Programme und Releases | Lizenz |
|---|---|---|
| libuuid (`libuuid.so.1`, aus util-linux), für das Python-Modul `_uuid` | `faden-agent` 0.2.7 bis 0.2.12, `faden` 0.4.2 bis 0.7.3 | Zum Teil die GNU LGPL ohne Versionsnummer, also ist jede Version wählbar: LGPL-2.1 und LGPL-3.0 |
| GNU readline | `faden-agent` 0.2.7 und 0.2.8, `faden` 0.4.2 und 0.4.3 | GPL-3.0 |
| libgcc_s | `faden-agent` 0.2.7 bis 0.2.12, `faden` 0.4.2 bis 0.7.3 | GPL-3.0 mit der GCC Runtime Library Exception 3.1 |

Ab `faden-agent` 0.2.9 und `faden` 0.4.4 enthalten die Hinweise neben diesen Programmen die Copyright-Dateien der
Pakete. Einige verweisen auf `/usr/share/common-licenses`, statt den Lizenztext zu enthalten. Hier sind diese Texte:
[common-licenses bei v0.7.4](https://github.com/fadenstack/fadenstack/tree/af855de89aeed8bb40fa7102a3fbd54e719dec96/release/licenses/common-licenses).

Neben `faden-agent` 0.2.7 und 0.2.8 sowie `faden` 0.4.2 und 0.4.3 lagen keine Hinweise zu Drittkomponenten. Ihre
Hinweise, mit jedem Lizenztext vollständig, finden Sie hier: [THIRD-PARTY-NOTICES.txt](https://github.com/fadenstack/fadenstack/blob/af855de89aeed8bb40fa7102a3fbd54e719dec96/release/licenses/earlier-binaries/THIRD-PARTY-NOTICES.txt).

Jeder, der eine dieser Binärdateien hat, erhält von uns kostenlos den vollständigen korrespondierenden Quelltext von
libuuid und, wo enthalten, von readline. Das gilt mindestens drei Jahre nach jeder hier genannten Version. Für libuuid ist
das der Quelltext von util-linux, wie er gebaut wurde. Wo readline enthalten ist, gehören auch der Quelltext unseres
Programms zum Tag der Version, das Build-Skript sowie die Quelltexte von Python und readline dazu. Anfragen über
[emagin8.de/contact](https://emagin8.de/contact?subject=Fadenstack%20source%20request).

Ab `faden` 0.7.4 und `faden-agent` 0.3.0 lassen die Programme libuuid weg. Sie behalten
libgcc_s, und jedes Release legt den vollständigen Text jeder Lizenz bei, auf die seine Hinweise verweisen.

## Quellen {#sources}

- [Ray](https://github.com/ray-project/ray)
- [vLLM](https://github.com/vllm-project/vllm)
- [Swagger UI](https://github.com/swagger-api/swagger-ui)
- [ReDoc](https://github.com/Redocly/redoc)
- [Sora](https://github.com/sora-xor/sora-font)
- [Inter](https://github.com/rsms/inter)
- [IBM Plex](https://github.com/IBM/plex)
- [Zensical](https://github.com/zensical/zensical)
- [Lucide](https://github.com/lucide-icons/lucide)
- [Material Design Icons](https://github.com/Templarian/MaterialDesign)
- [CUDA EULA](https://docs.nvidia.com/cuda/eula/index.html)
- [NVIDIA CUTLASS DSL EULA](https://docs.nvidia.com/cutlass/4.6.0/media/docs/pythonDSL/license.html)
