# Crediti open source

fcmgr è un sottile strato sopra il lavoro di molte altre persone. Questa pagina elenca quel lavoro e le sue licenze.
fcmgr non ne include nulla: usa ciò che il tuo sistema ha già, o lo scarica dalla fonte originale. [English version](credits.en.md).

- 🔥 [fcmgr](#fcmgr)
- 💻 [Sul tuo computer](#sul-tuo-computer)
- 📥 [Scaricato da fcmgr](#scaricato-da-fcmgr)
- 🐧 [Dentro le tue VM](#dentro-le-tue-vm)
- 📃 [Testi delle licenze](#testi-delle-licenze)

## fcmgr

Il codice è distribuito con licenza MIT ([LICENSE](../../LICENSE), [traduzione italiana](license.it.md)). Il nome e l'icona sono riservati ([TRADEMARKS.md](../../TRADEMARKS.md)). La TUI conosce la palette di colori pubblicata da [Catppuccin](https://github.com/catppuccin/palette) (MIT), così si accorda esattamente con un tema tmux Catppuccin.

## Sul tuo computer

Programmi che fcmgr avvia sull'host. Li installa la tua distribuzione, come dipendenze del pacchetto.

| Componente | A cosa serve a fcmgr | Licenza | Testo |
|---|---|---|---|
| Python 3 | esegue fcmgr | PSF-2.0 | [PSF-2.0](licenses/PSF-2.0.txt) |
| Client OpenSSH | SSH nelle VM, tunnel VNC, generazione delle chiavi | licenza OpenSSH (tipo BSD) | [OpenSSH](licenses/OpenSSH.txt) |
| slirp4netns | rete senza privilegi di root | GPL-2.0-or-later | [GPL-2.0](licenses/GPL-2.0.txt) |
| libslirp | lo stack di rete dentro slirp4netns | BSD-3-Clause | [BSD-3-Clause](licenses/BSD-3-Clause.txt) |
| iproute2 | dispositivo TAP e rotte nel namespace | GPL-2.0 | [GPL-2.0](licenses/GPL-2.0.txt) |
| iptables | NAT e regole sulla LAN nel namespace | GPL-2.0 | [GPL-2.0](licenses/GPL-2.0.txt) |
| util-linux | `unshare` e altri strumenti di sistema | GPL-2.0-or-later, alcune parti LGPL-2.1-or-later | [GPL-2.0](licenses/GPL-2.0.txt), [LGPL-2.1](licenses/LGPL-2.1.txt) |
| fakeroot | creare i dischi Ubuntu 24.04 senza root | GPL-3.0-or-later | [GPL-3.0](licenses/GPL-3.0.txt) |
| squashfs-tools | estrarre l'immagine Ubuntu di Firecracker | GPL-2.0-or-later | [GPL-2.0](licenses/GPL-2.0.txt) |
| e2fsprogs | creare, controllare, ingrandire e modificare i dischi ext4 | GPL-2.0, librerie con licenze LGPL e BSD | [GPL-2.0](licenses/GPL-2.0.txt) |
| procps | controlli sui processi | GPL-2.0-or-later, librerie LGPL-2.1-or-later | [GPL-2.0](licenses/GPL-2.0.txt), [LGPL-2.1](licenses/LGPL-2.1.txt) |
| ca-certificates | certificati attendibili per i download HTTPS | MPL-2.0 | [MPL-2.0](licenses/MPL-2.0.txt) |
| coreutils, diffutils | copiare i dischi e confrontare le copie | GPL-3.0-or-later (le versioni recenti di Ubuntu ne prendono una parte da uutils, MIT) | [GPL-3.0](licenses/GPL-3.0.txt) |
| GNU tar, gzip | esportare le VM in un file | GPL-3.0-or-later | [GPL-3.0](licenses/GPL-3.0.txt) |
| Zstandard (facoltativo) | comprimere le VM esportate | BSD-3-Clause o GPL-2.0 | [BSD-3-Clause](licenses/BSD-3-Clause.txt), [GPL-2.0](licenses/GPL-2.0.txt) |
| systemd (facoltativo) | avviare le VM all'accesso | LGPL-2.1-or-later | [LGPL-2.1](licenses/LGPL-2.1.txt) |
| tmux (facoltativo) | leggere i colori del tuo tema | ISC | nel suo pacchetto, `/usr/share/doc/tmux/copyright` |
| Visualizzatore TigerVNC (facoltativo) | mostrare le VM desktop | GPL-2.0-or-later | [GPL-2.0](licenses/GPL-2.0.txt) |

## Scaricato da fcmgr

| Componente | Cos'è | Licenza | Testo |
|---|---|---|---|
| [Firecracker](https://github.com/firecracker-microvm/firecracker) | il monitor delle macchine virtuali | Apache-2.0 | [Apache-2.0](licenses/Apache-2.0.txt) |
| Configurazioni del kernel di Firecracker | configurazione dei kernel che fcmgr compila | Apache-2.0 | [Apache-2.0](licenses/Apache-2.0.txt) |
| [Linux](https://kernel.org) | il kernel delle VM, prima dal bucket CI di Firecracker e poi compilato dai sorgenti di kernel.org | GPL-2.0 con la Linux syscall note | [GPL-2.0](licenses/GPL-2.0.txt) |
| Immagine CI Ubuntu 24.04 di Firecracker | VM di build, e VM create con `--os ubuntu-24.04` | ogni pacchetto Ubuntu con la propria licenza | nell'immagine, `/usr/share/doc/PACCHETTO/copyright` |

La VM che compila il kernel installa anche strumenti di build (GCC, make, GnuPG e altri) da Ubuntu, dentro la sua VM usa e getta. Restano in quella VM, con le loro licenze.

## Dentro le tue VM

Le immagini di base sono costruite dagli archivi ufficiali di Debian, Ubuntu e Arch Linux, con `debootstrap` (MIT) oppure con il tarball di bootstrap di Arch e `pacman`. Le VM desktop aggiungono TigerVNC (GPL-2.0-or-later), Xfce (GPL-2.0-or-later, librerie LGPL) e D-Bus (AFL-2.1 o GPL-2.0-or-later). Ogni pacchetto porta con sé la propria licenza, installata nella VM: `/usr/share/doc/PACCHETTO/copyright` su Debian e Ubuntu, `/usr/share/licenses/PACCHETTO` su Arch.

## Testi delle licenze

I testi completi, in [licenses](licenses/), come li distribuiscono i progetti o Debian (le licenze sono in inglese, che è la versione valida):

- [Apache-2.0](licenses/Apache-2.0.txt)
- [BSD-3-Clause](licenses/BSD-3-Clause.txt), con il titolare dei diritti di ogni componente nei suoi file
- [GPL-2.0](licenses/GPL-2.0.txt) e [GPL-3.0](licenses/GPL-3.0.txt)
- [LGPL-2.1](licenses/LGPL-2.1.txt)
- [MPL-2.0](licenses/MPL-2.0.txt)
- [OpenSSH](licenses/OpenSSH.txt)
- [PSF-2.0](licenses/PSF-2.0.txt), la licenza di Python con la sua storia
- MIT, quella di fcmgr: [LICENSE](../../LICENSE), [traduzione italiana](license.it.md)

Nell'app: `fcmgr legal credits --lang it`, poi per esempio `fcmgr legal GPL-2.0`.
