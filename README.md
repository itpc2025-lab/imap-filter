# imap-filter

Python IMAP mail sorter for one or more mailboxes. It can:

- **Move** messages into folders (`ALIRE`, `ATRAITER`, `EXCHANGE`, `NAS`, `Spam`) based on From, To, or Subject rules
- **Delete** mail sent to obsolete aliases
- **Forward** misaddressed mail (then delete the original)
- **Copy** selected messages to an archive mailbox over SMTP, without removing the original
- **Rescue** everything a provider filed as Spam or Promotions back to INBOX (`spam_rescue.py`), which is useful when a mailbox only receives technical copies

A lock file prevents overlapping runs. Use `--dry-run` to log what would happen without changing any mailbox.

## Layout

```
imap-filter/
├── imap_filter.py              # main sorter
├── spam_rescue.py              # optional: Spam/Promotions → INBOX
├── monitor.py                  # optional: scan the sorter log for errors
├── config.example.ini          # copy to config.ini
├── spam_rescue.example.ini     # copy to spam_rescue.ini
├── rules/                      # one entry per line; # starts a comment
├── systemd/                    # timer units (every 3 / 5 minutes)
├── logs/                       # created at runtime
└── LICENSE                     # MIT
```

## Requirements

Python 3.10+ and a mailbox that speaks IMAP (SSL). No third-party packages. SMTP on port 465 is used only when a rule forwards or copies a message.

## Configuration

```bash
cp config.example.ini config.ini
# edit config.ini — set server, username, password, and the optional
# copy_to / forward_unseen_to addresses
```

`config.ini` and `spam_rescue.ini` are gitignored. Never commit them.

Each `[account1]`, `[account2]`, `[account3]` section is optional: a missing section is skipped. Keys:

| Key | Role |
|---|---|
| `server`, `username`, `password`, `ssl` | IMAP login |
| `copy_to` | Destination for silent copies (accounts 1 and 2) |
| `forward_unseen_to` | Destination for every unseen INBOX message (account 3) |
| `smtp_server`, `smtp_username`, `smtp_password` | Optional SMTP overrides (default: the IMAP server and credentials) |

## Rule files

Rules live in `rules/`. Format: one entry per line; empty lines and lines starting with `#` are ignored. An entry is usually an email address. A bare domain (for example `news.example.com`) is also valid and is passed to an IMAP `FROM`/`TO` header search, so it matches any address containing that domain.

| File | Used by | Meaning |
|---|---|---|
| `account1_copy_to.txt` | account 1 | To-addresses whose mail is silently copied to `copy_to` |
| `account1_forward_delete.txt` | account 1 | Pairs `source  destination` (or `source -> destination`). Mail to `source` in INBOX and Spam is forwarded, then deleted |
| `account1_delete_to.txt` | account 1 | To-addresses deleted from INBOX and Spam |
| `account1_alire_from.txt` / `_to.txt` | account 1 | From / To → folder `ALIRE` (marked unread) |
| `account1_atraiter_from.txt` / `_to.txt` | account 1 | From / To → folder `ATRAITER` (marked unread) |
| `account1_exchange_to.txt` | account 1 | To → folder `EXCHANGE` (marked unread) |
| `account1_spam_from.txt` / `_to.txt` | account 1 | From / To → folder `Spam` (marked read) |
| `account2_copy_from.txt` | account 2 | From-addresses silently copied to `copy_to` |
| `account2_copy_to.txt` | account 2 | To/Cc/Bcc addresses that trigger a silent copy to `copy_to` |
| `account2_nas_from.txt` / `_subject.txt` | account 2 | From / Subject → folder `NAS` (marked read) |

Account 1 runs in that order (copies, forwards, deletes, then the folder moves). A message already moved or deleted is not seen by later rules. The example files contain a few fictitious addresses so the format is obvious; replace them with your own.

Folders are created if they do not already exist.

## Run

```bash
python3 imap_filter.py --dry-run
python3 imap_filter.py
```

```bash
cp spam_rescue.example.ini spam_rescue.ini
# edit spam_rescue.ini
python3 spam_rescue.py --dry-run
python3 spam_rescue.py
```

```bash
python3 monitor.py              # summary, even when the log looks clean
python3 monitor.py --alert-only # print only if problems were found
python3 monitor.py --lines 500
```

`monitor.py` writes to stdout. Pipe it to whatever notifier you already use; it does not send messages itself.

## systemd

The units assume the project lives in `/opt/imap-filter` and runs as `YOUR_USERNAME`. Edit those two values, then:

```bash
sudo cp systemd/imap-filter.service systemd/imap-filter.timer /etc/systemd/system/
sudo cp systemd/spam-rescue.service systemd/spam-rescue.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now imap-filter.timer
sudo systemctl enable --now spam-rescue.timer
```

- `imap-filter.timer` — every 3 minutes (first run 60 seconds after boot)
- `spam-rescue.timer` — every 5 minutes (first run 2 minutes after boot)

An exclusive lock is taken at startup, so a run that lasts longer than the interval is skipped rather than overlapped.

## License

MIT. See [LICENSE](LICENSE).
