# Termini d'uso

Cosa puoi aspettarti da fcmgr e da chi lo pubblica, e cosa no. Prima viene la licenza MIT: questi termini non le aggiungono condizioni.
Bozza, non consulenza legale: falla verificare da un professionista prima di farci affidamento. Aggiornati al 24 dicembre 2026. Se questa pagina e la [versione inglese](terms.en.md) differiscono, prevale questa.

- 📜 [Prima viene la licenza](#prima-viene-la-licenza)
- 🔍 [Cos'è fcmgr](#cosè-fcmgr)
- 📦 [Software di terze parti](#software-di-terze-parti)
- 🧠 [Usarlo con giudizio](#usarlo-con-giudizio)
- 🛟 [Garanzia e responsabilità](#garanzia-e-responsabilità)
- 🎨 [Il nome e l'icona](#il-nome-e-licona)
- 🇮🇹 [Legge applicabile e foro competente](#legge-applicabile-e-foro-competente)
- 📝 [Modifiche](#modifiche)
- 📬 [Contatti](#contatti)

## Prima viene la licenza

fcmgr è software libero distribuito con licenza MIT ([LICENSE](../../LICENSE), [traduzione italiana](license.it.md)). È la licenza a permetterti di usare, copiare, modificare e ridistribuire il codice, anche a fini commerciali. Questi termini non le aggiungono condizioni e non ti tolgono nessuno di questi diritti. Se qualcosa qui sembra farlo, prevale la licenza.

## Cos'è fcmgr

Uno strumento per eseguire microVM Firecracker sul tuo computer Linux, scritto da una persona nel tempo libero e distribuito gratuitamente. Non è un servizio: non ci sono account, abbonamenti, contratti di assistenza né promesse di aggiornamenti futuri. È sperimentale. Le sezioni "Limits" del README e "Security boundaries, honestly" di ARCHITECTURE.md dicono da cosa protegge e da cosa no.

## Software di terze parti

fcmgr scarica ed esegue software scritto da altri: Firecracker, kernel Linux, Debian, Ubuntu e Arch Linux con i loro pacchetti. Ognuno ha la propria licenza, elencata nei [crediti](credits.it.md). fcmgr non cambia quelle licenze, e chi lo pubblica non può garantire per software che non ha scritto.

## Usarlo con giudizio

Non sono condizioni, solo cose utili da sapere:

- Sei tu a decidere cosa gira nelle tue VM, e ne sei responsabile, comprese le licenze di ciò che installi e i dati che tratti lì.
- Tieni aggiornati fcmgr, Firecracker, il kernel delle VM e le VM stesse (`fcmgr update`, `fcmgr upgrade`).
- Per carichi di lavoro ostili usa invece la configurazione di produzione di Firecracker, con il jailer.
- Una VM esportata in un file contiene tutte le password e le chiavi che ci sono sui suoi dischi, e non è cifrata. Importa solo file di persone di cui ti fidi: cosa gira in una VM importata l'hanno deciso loro.

## Garanzia e responsabilità

Come dice la licenza MIT, fcmgr è fornito "così com'è", senza alcuna garanzia, nei limiti consentiti dalla legge. Negli stessi limiti, chi pubblica fcmgr non risponde dei danni derivanti dal suo uso, come dati persi o un sistema che non si avvia più.

Nulla in questi termini limita o esclude:

- la responsabilità per dolo o colpa grave, che la legge italiana non consente di escludere (art. 1229 del Codice civile);
- la responsabilità per morte o lesioni personali, né qualsiasi altra responsabilità che la legge non consente di limitare;
- i diritti che il Codice del consumo (D.Lgs. 206/2005) o le norme imperative a tutela dei consumatori del Paese in cui vivi riconoscono ai consumatori.

## Il nome e l'icona

Il nome "fcmgr" e la sua icona non sono coperti dalla licenza MIT. [TRADEMARKS.md](../../TRADEMARKS.md) spiega cosa puoi farne senza chiedere. Questo non limita in alcun modo il codice.

## Legge applicabile e foro competente

Questi termini sono regolati dalla legge italiana. Se sei un consumatore, conservi la tutela delle norme imperative del Paese in cui risiedi abitualmente (art. 6 del Regolamento (CE) 593/2008, "Roma I"). Per le controversie con un consumatore è competente il giudice del luogo di residenza o di domicilio del consumatore (Codice del consumo, artt. 33 e 66-bis; per i consumatori di altri Paesi UE, art. 18 del Regolamento (UE) 1215/2012). In tutti gli altri casi valgono le regole ordinarie sulla competenza.

## Modifiche

Se questi termini cambiano, il nuovo testo vale per le versioni pubblicate dopo la modifica. La storia del repository conserva ogni testo precedente.

## Contatti

Chi pubblica fcmgr è HexRelic. Le [note legali](notice.it.md) dicono come contattarlo.
