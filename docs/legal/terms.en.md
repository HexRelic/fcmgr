# Terms of use

What you can expect from fcmgr and its publisher, and what you can't. The MIT licence comes first: these terms add no conditions to it.
Draft, not legal advice: have a professional check it before you rely on it. Last updated 24 December 2026. If this page and the [Italian version](terms.it.md) differ, the Italian one prevails.

- 📜 [The licence comes first](#the-licence-comes-first)
- 🔍 [What fcmgr is](#what-fcmgr-is)
- 📦 [Third-party software](#third-party-software)
- 🧠 [Using it sensibly](#using-it-sensibly)
- 🛟 [Warranty and liability](#warranty-and-liability)
- 🎨 [The name and the icon](#the-name-and-the-icon)
- 🇮🇹 [Applicable law and courts](#applicable-law-and-courts)
- 📝 [Changes](#changes)
- 📬 [Contact](#contact)

## The licence comes first

fcmgr is free software under the MIT licence ([LICENSE](../../LICENSE)). The licence is what lets you use, copy, modify and redistribute the code, commercially or not. These terms don't add conditions to it and don't take any of those rights away. If anything here seems to, the licence wins.

## What fcmgr is

A tool for running Firecracker microVMs on your own Linux computer, written by one person in their free time and given away free of charge. It isn't a service: there's no account, no subscription, no support contract and no promise of future updates. It's experimental. The README's "Limits" and ARCHITECTURE.md's "Security boundaries, honestly" say what it protects against and what it doesn't.

## Third-party software

fcmgr downloads and runs software written by others: Firecracker, Linux kernels, Debian, Ubuntu and Arch Linux and the packages inside them. Each comes under its own licence, listed in the [credits](credits.en.md). fcmgr doesn't change those licences, and the publisher can't vouch for software they didn't write.

## Using it sensibly

These aren't conditions, just things worth knowing:

- You decide what runs in your VMs, and that's your responsibility, including the licences of what you install and the data you handle there.
- Keep fcmgr, Firecracker, the guest kernel and the guests themselves up to date (`fcmgr update`, `fcmgr upgrade`).
- For hostile workloads, use Firecracker's production setup with the jailer instead.
- A VM exported to a file holds every password and key on its disks and isn't encrypted. Import only files from people you trust: what runs in an imported VM was their choice.

## Warranty and liability

As the MIT licence says, fcmgr is provided "as is", without any warranty, to the extent permitted by law. To the same extent, the publisher isn't liable for damage that comes from using it, such as lost data or a broken system.

Nothing in these terms limits or excludes:

- liability for wilful misconduct or gross negligence, which Italian law doesn't allow to be excluded (art. 1229 of the Civil Code);
- liability for death or personal injury, or any other liability the law doesn't allow to be limited;
- the rights consumers have under the Italian Consumer Code (Legislative Decree 206/2005) or under the mandatory consumer protection rules of the country where they live.

## The name and the icon

The name "fcmgr" and its icon aren't covered by the MIT licence. [TRADEMARKS.md](../../TRADEMARKS.md) explains what you can do with them without asking. This doesn't restrict the code in any way.

## Applicable law and courts

These terms are governed by Italian law. If you're a consumer, you keep the protection of the mandatory rules of the country where you habitually live (Art. 6 of Regulation (EC) 593/2008, "Rome I"). For disputes with a consumer, the court of the place where the consumer lives or is domiciled has jurisdiction (Italian Consumer Code, articles 33 and 66-bis; for consumers elsewhere in the EU, Art. 18 of Regulation (EU) 1215/2012). In all other cases the ordinary rules on jurisdiction apply.

## Changes

If these terms change, the new text applies to the versions released after the change. The repository history keeps every earlier text.

## Contact

The publisher is HexRelic. The [legal notice](notice.en.md) says how to reach them.
