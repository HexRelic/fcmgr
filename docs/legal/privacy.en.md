# Privacy policy

How fcmgr and its publisher handle personal data. In short: the program runs on your computer and sends nothing to the publisher.
Draft, not legal advice: have a professional check it before you rely on it. Last updated 24 December 2026. If this page and the [Italian version](privacy.it.md) differ, the Italian one prevails.

- 🪪 [Who is responsible](#who-is-responsible)
- 💻 [What fcmgr does on your computer](#what-fcmgr-does-on-your-computer)
- 🌐 [Connections fcmgr makes for you](#connections-fcmgr-makes-for-you)
- 💬 [When you contact the project](#when-you-contact-the-project)
- 🌍 [Recipients and transfers outside the EU](#recipients-and-transfers-outside-the-eu)
- 🙋 [Your rights](#your-rights)
- 📣 [Complaints](#complaints)
- 📝 [Changes to this policy](#changes-to-this-policy)

## Who is responsible

This policy follows the GDPR (Regulation (EU) 2016/679) and the Italian Privacy Code (Legislative Decree 196/2003). The controller for the little processing described here is the publisher of fcmgr:

- **Name:** HexRelic, a private individual publishing under this name
- **Contact for privacy matters:** roundish-old-comic@duck.com

There is no data protection officer. A private, non-commercial project doesn't have to appoint one (Art. 37 GDPR).

## What fcmgr does on your computer

fcmgr is a program you run as your own user. It has no account, no telemetry, no crash reports and no update pings. Everything it creates (VM disks, SSH keys, logs, templates) stays in your home directory, mainly `~/.local/share/fcmgr` and `~/.config/fcmgr`. None of it ever reaches the publisher. The list of other programs' microVMs comes from the processes running on your computer, and stays there too. A VM exported to a file holds everything on its disks, including keys and passwords, and isn't encrypted: whom you give it to is up to you.

What you do inside your VMs is up to you. If you process other people's personal data there, you are the controller for that processing, not the publisher.

## Connections fcmgr makes for you

fcmgr goes online only when a command you run needs a download: when you create your first VM, build a base image, or run `fcmgr setup`, `fcmgr update` or `fcmgr kernel` for another kernel series. `fcmgr start` (also at login, if you set a VM to start then) and `fcmgr import` go online only if the guest kernel they need is missing or damaged. fcmgr then connects directly to:

- GitHub (github.com and its download servers), for Firecracker releases and Firecracker's kernel configurations;
- Amazon S3 (`s3.amazonaws.com`), for the bootstrap kernel and the Ubuntu image in Firecracker's CI bucket;
- kernel.org, for kernel sources and signing keys;
- the Debian, Ubuntu and Arch Linux mirrors, for base images and packages.

Your VMs go online on their own too, like any computer. The systems fcmgr installs in them look for package updates and get the time of day from the servers their distribution uses. A VM without a network (`--network none`) does neither.

If you add HexRelic's apt or pacman repository, your package manager gets the package list from hexrelic.github.io every time it looks for updates, and new versions of fcmgr too. That address is GitHub Pages, and GitHub [logs the IP addresses of its visitors](https://docs.github.com/en/pages/getting-started-with-github-pages/what-is-github-pages#data-collection) for security. If you remove the repository from your system, these connections stop.

These services see what any web server sees: your IP address, the time and what was downloaded. They decide on their own how to handle that, under their own privacy policies. The publisher gets nothing from these connections.

## When you contact the project

If you open an issue, start a discussion, send a pull request or report a vulnerability on GitHub, the publisher processes what you send and what GitHub shows about you: your GitHub username and public profile, the content of your message and anything you attach. If you write an email, that's your address, the message and its attachments.

- **Why:** to answer you, fix bugs and security problems, and keep a public record of how the project develops.
- **Legal basis:** the publisher's legitimate interest in maintaining the project and replying to the people who use it (Art. 6(1)(f) GDPR).
- **How long:** public issues and pull requests stay in the repository as long as it exists, because they are part of the project's history. You can edit or delete your own comments on GitHub. Private vulnerability reports are kept until the problem is fixed and disclosed, and for at most 12 months after that. Emails are deleted when they are no longer needed to handle your request, at most 12 months after it's closed.

You don't have to contact the project to use fcmgr. If you don't, none of this section applies to you.

## Recipients and transfers outside the EU

Contributions and reports are stored by GitHub (GitHub, Inc. in the United States and GitHub B.V. in the Netherlands), which hosts the repository and is an independent controller for its platform. For transfers to the United States, [GitHub's privacy statement](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement) refers to the EU-US Data Privacy Framework and to the European Commission's standard contractual clauses.

Emails pass through DuckDuckGo's Email Protection forwarding service, run by Duck Duck Go, Inc. in the United States, to the publisher's private mailbox. DuckDuckGo says it doesn't save the messages it forwards. [Its privacy policy](https://duckduckgo.com/privacy) doesn't name a specific safeguard for data that reaches the United States, so leave out of an email whatever you wouldn't want to pass through there. The email providers involved handle messages only to deliver and store them.

The publisher doesn't sell, rent or pass your data to anyone else.

## Your rights

Within the limits of the GDPR, you can ask the publisher at any time to:

- give you a copy of the personal data about you (Art. 15);
- correct it (Art. 16);
- delete it (Art. 17);
- restrict how it's used (Art. 18);
- hand it over in a portable format (Art. 20);
- stop using it, since the legal basis is legitimate interest (Art. 21).

No decision about you is ever taken by automated means alone (Art. 22). To use these rights, write to roundish-old-comic@duck.com, not in a public issue. It's free, and you get an answer within one month; if a request is complex it can take up to two months longer, and you're told so within the first (Art. 12). If it isn't clear that a request comes from you, the publisher may ask for what's needed to check. You can usually also change or delete what you posted directly on GitHub, and GitHub's own settings cover your account there.

## Complaints

If you think your data is handled unlawfully, you can lodge a complaint with the Italian supervisory authority, the Garante per la protezione dei dati personali (https://www.garanteprivacy.it), or with the authority of the EU country where you live or work (Art. 77 GDPR). You can also go to court (Art. 79 GDPR).

## Changes to this policy

If fcmgr ever starts doing something new with data, this page changes first. The repository history keeps every earlier text.
