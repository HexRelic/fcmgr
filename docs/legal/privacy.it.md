# Informativa sulla privacy

Come fcmgr e chi lo pubblica trattano i dati personali. In breve: il programma gira sul tuo computer e non invia nulla a chi lo pubblica.
Bozza, non consulenza legale: falla verificare da un professionista prima di farci affidamento. Aggiornata al 24 dicembre 2026. Se questa pagina e la [versione inglese](privacy.en.md) differiscono, prevale questa.

- 🪪 [Titolare del trattamento](#titolare-del-trattamento)
- 💻 [Cosa fa fcmgr sul tuo computer](#cosa-fa-fcmgr-sul-tuo-computer)
- 🌐 [Connessioni che fcmgr fa per te](#connessioni-che-fcmgr-fa-per-te)
- 💬 [Quando contatti il progetto](#quando-contatti-il-progetto)
- 🌍 [Destinatari e trasferimenti fuori dall'UE](#destinatari-e-trasferimenti-fuori-dallue)
- 🙋 [I tuoi diritti](#i-tuoi-diritti)
- 📣 [Reclami](#reclami)
- 📝 [Modifiche a questa informativa](#modifiche-a-questa-informativa)

## Titolare del trattamento

Questa informativa segue il GDPR (Regolamento (UE) 2016/679) e il Codice in materia di protezione dei dati personali (D.Lgs. 196/2003). Il titolare dei pochi trattamenti descritti qui è chi pubblica fcmgr:

- **Nome:** HexRelic, una persona fisica che pubblica con questo nome
- **Contatto per la privacy:** roundish-old-comic@duck.com

Non c'è un responsabile della protezione dei dati (DPO). Un progetto privato e non commerciale non è tenuto a nominarlo (art. 37 GDPR).

## Cosa fa fcmgr sul tuo computer

fcmgr è un programma che esegui con il tuo utente. Non ha account, telemetria, segnalazioni automatiche di errori né controlli di aggiornamento in background. Tutto ciò che crea (dischi delle VM, chiavi SSH, log, template) resta nella tua cartella home, soprattutto in `~/.local/share/fcmgr` e `~/.config/fcmgr`. Niente di tutto questo arriva a chi pubblica fcmgr. Anche l'elenco delle microVM di altri programmi viene dai processi in esecuzione sul tuo computer e resta lì. Una VM esportata in un file contiene tutto ciò che c'è sui suoi dischi, comprese chiavi e password, e non è cifrata: decidi tu a chi darla.

Quello che fai dentro le tue VM riguarda te. Se lì tratti dati personali di altre persone, il titolare di quel trattamento sei tu, non chi pubblica fcmgr.

## Connessioni che fcmgr fa per te

fcmgr va in rete solo quando un comando che esegui ha bisogno di scaricare qualcosa: quando crei la prima VM, quando costruisci un'immagine di base o quando lanci `fcmgr setup`, `fcmgr update` o `fcmgr kernel` per un'altra serie di kernel. `fcmgr start` (anche all'accesso, se hai impostato l'avvio automatico di una VM) e `fcmgr import` vanno in rete solo se il kernel di cui hanno bisogno manca o è danneggiato. In quei casi fcmgr si collega direttamente a:

- GitHub (github.com e i suoi server di download), per le release di Firecracker e le configurazioni del kernel di Firecracker;
- Amazon S3 (`s3.amazonaws.com`), per il kernel iniziale e l'immagine Ubuntu nel bucket CI di Firecracker;
- kernel.org, per i sorgenti del kernel e le chiavi di firma;
- i mirror di Debian, Ubuntu e Arch Linux, per le immagini di base e i pacchetti.

Anche le tue VM vanno in rete per conto loro, come qualsiasi computer. I sistemi che fcmgr vi installa cercano gli aggiornamenti dei pacchetti e ricevono l'ora esatta dai server usati dalla loro distribuzione. Una VM senza rete (`--network none`) non fa né l'una né l'altra cosa.

Se aggiungi il repository apt o pacman di HexRelic, il tuo gestore di pacchetti scarica da hexrelic.github.io l'elenco dei pacchetti ogni volta che cerca aggiornamenti, e anche le nuove versioni di fcmgr. Quell'indirizzo è GitHub Pages, e GitHub [registra gli indirizzi IP dei visitatori](https://docs.github.com/en/pages/getting-started-with-github-pages/what-is-github-pages#data-collection) per motivi di sicurezza. Se togli il repository dal sistema, queste connessioni cessano.

Questi servizi vedono ciò che vede qualunque server web: il tuo indirizzo IP, l'ora e cosa è stato scaricato. Decidono in autonomia come trattarlo, secondo le loro informative. Chi pubblica fcmgr non riceve nulla da queste connessioni.

## Quando contatti il progetto

Se apri una issue, avvii una discussione, invii una pull request o segnali una vulnerabilità su GitHub, chi pubblica fcmgr tratta ciò che invii e ciò che GitHub mostra di te: il tuo nome utente e il profilo pubblico su GitHub, il contenuto del messaggio e gli eventuali allegati. Se scrivi un'email, si tratta del tuo indirizzo, del messaggio e dei suoi allegati.

- **Perché:** per risponderti, correggere bug e problemi di sicurezza, e tenere una traccia pubblica dello sviluppo del progetto.
- **Base giuridica:** il legittimo interesse di chi pubblica fcmgr a mantenere il progetto e a rispondere a chi lo usa (art. 6, par. 1, lett. f) GDPR).
- **Per quanto tempo:** issue e pull request pubbliche restano nel repository finché esiste, perché fanno parte della storia del progetto. Puoi modificare o cancellare i tuoi commenti direttamente su GitHub. Le segnalazioni private di vulnerabilità sono conservate fino alla correzione e alla pubblicazione del problema, e poi per non più di 12 mesi. Le email sono cancellate quando non servono più a gestire la richiesta, al più tardi 12 mesi dopo la sua chiusura.

Non devi contattare il progetto per usare fcmgr. Se non lo fai, questa sezione non ti riguarda.

## Destinatari e trasferimenti fuori dall'UE

Contributi e segnalazioni sono conservati da GitHub (GitHub, Inc. negli Stati Uniti e GitHub B.V. nei Paesi Bassi), che ospita il repository ed è titolare autonomo per la propria piattaforma. Per i trasferimenti verso gli Stati Uniti, [l'informativa di GitHub](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement) richiama il Data Privacy Framework UE-USA e le clausole contrattuali tipo della Commissione europea.

Le email passano dal servizio di inoltro DuckDuckGo Email Protection, gestito da Duck Duck Go, Inc. negli Stati Uniti, fino alla casella privata di chi pubblica fcmgr. DuckDuckGo dichiara di non salvare i messaggi che inoltra. [La sua informativa](https://duckduckgo.com/privacy) non indica una garanzia specifica per i dati che arrivano negli Stati Uniti: non scrivere in un'email ciò che non vuoi far passare da lì. I fornitori di posta coinvolti trattano i messaggi solo per recapitarli e conservarli.

Chi pubblica fcmgr non vende, non affitta e non cede i tuoi dati a nessun altro.

## I tuoi diritti

Nei limiti previsti dal GDPR, puoi chiedere in qualsiasi momento a chi pubblica fcmgr di:

- darti copia dei dati personali che ti riguardano (art. 15);
- correggerli (art. 16);
- cancellarli (art. 17);
- limitarne l'uso (art. 18);
- consegnarteli in un formato portabile (art. 20);
- smettere di usarli, dato che la base giuridica è il legittimo interesse (art. 21).

Nessuna decisione che ti riguarda viene presa con mezzi esclusivamente automatizzati (art. 22). Per esercitare questi diritti scrivi a roundish-old-comic@duck.com, non in una issue pubblica. È gratuito e ricevi una risposta entro un mese; se la richiesta è complessa possono servire fino a due mesi in più, e ti viene comunicato entro il primo (art. 12). Se non è chiaro che la richiesta viene da te, chi pubblica fcmgr può chiederti quanto serve per verificarlo. Di solito puoi anche modificare o cancellare direttamente su GitHub ciò che hai pubblicato, e le impostazioni di GitHub coprono il tuo account lì.

## Reclami

Se ritieni che i tuoi dati siano trattati in modo illecito, puoi presentare reclamo al Garante per la protezione dei dati personali (https://www.garanteprivacy.it) o all'autorità di controllo del Paese UE in cui vivi o lavori (art. 77 GDPR). Puoi anche rivolgerti al giudice (art. 79 GDPR).

## Modifiche a questa informativa

Se un giorno fcmgr dovesse fare qualcosa di nuovo con i dati, questa pagina cambierà prima. La storia del repository conserva ogni testo precedente.
