#!/usr/bin/env python3
"""
imap_filter.py — IMAP mail sorter for one or more mailboxes.

Reads rules from the rules/ directory and credentials from config.ini
(see config.example.ini). Can move, delete, silently copy, or forward
messages, and may send copies via SMTP.

Usage:
    python3 imap_filter.py              # live mode
    python3 imap_filter.py --dry-run    # log only, do not change mailboxes
"""

import imaplib
import smtplib
import configparser
import fcntl
import os
import sys
import html as html_module
import logging
from pathlib import Path
from datetime import datetime
from email import message_from_bytes, policy as email_policy
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.message import MIMEMessage
from email.mime.image import MIMEImage
from email.header import decode_header, make_header

# --- Configuration ---
BASE_DIR = Path(__file__).parent
RULES_DIR = BASE_DIR / "rules"
LOG_FILE = BASE_DIR / "logs" / "imap_filter.log"
CONFIG_FILE = BASE_DIR / "config.ini"
LOCK_FILE = BASE_DIR / "imap_filter.lock"

DRY_RUN = "--dry-run" in sys.argv

# --- Logging ---
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(sys.stderr)
    ]
)
log = logging.getLogger(__name__)


def load_rules(filename):
    """Charge un fichier de règles : une entrée par ligne, ignore # et lignes vides."""
    path = RULES_DIR / filename
    if not path.exists():
        log.warning(f"Fichier règles introuvable : {path}")
        return []
    entries = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                entries.append(line)
    return entries


def load_forward_pairs(filename):
    """Load source/destination pairs from a rule file.

    Each non-comment line must be:  source_address  destination_address
    The two addresses may be separated by whitespace or by '->'.
    """
    pairs = []
    for entry in load_rules(filename):
        if "->" in entry:
            left, right = entry.split("->", 1)
            src, dst = left.strip(), right.strip()
        else:
            parts = entry.split()
            if len(parts) != 2:
                log.warning(f"Ignoring forward rule (expected 'source dest'): {entry}")
                continue
            src, dst = parts
        if src and dst:
            pairs.append((src, dst))
    return pairs


def connect(server, username, password, use_ssl=True):
    """Connexion IMAP avec SSL."""
    if use_ssl:
        imap = imaplib.IMAP4_SSL(server)
    else:
        imap = imaplib.IMAP4(server)
    imap.login(username, password)
    log.info(f"Connecté : {username}")
    return imap


def search_messages(imap, mailbox, criteria):
    """Recherche des messages dans une boîte. Retourne une liste d'UIDs."""
    imap.select(mailbox, readonly=DRY_RUN)
    status, data = imap.uid("SEARCH", None, criteria)
    if status != "OK" or not data[0]:
        return []
    return data[0].split()


def search_by_header(imap, mailbox, header, values):
    """Recherche des messages correspondant à n'importe quelle valeur dans un header."""
    uids = []
    for value in values:
        criteria = f'({header} "{value}")'
        found = search_messages(imap, mailbox, criteria)
        uids.extend(found)
    # Dédupliquer
    return list(set(uids))


def delete_messages(imap, mailbox, uids):
    """Supprime définitivement les messages (flag \\Deleted + EXPUNGE)."""
    if not uids:
        return
    imap.select(mailbox, readonly=False)
    for uid in uids:
        log.info(f"  DELETE uid={uid.decode()} dans {mailbox}")
        if not DRY_RUN:
            imap.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    if not DRY_RUN:
        imap.expunge()


def move_messages(imap, mailbox, uids, destination, mark_seen=None):
    """Déplace les messages vers un dossier destination."""
    if not uids:
        return
    imap.select(mailbox, readonly=False)
    for uid in uids:
        log.info(f"  MOVE uid={uid.decode()} : {mailbox} → {destination}")
        if not DRY_RUN:
            if mark_seen is True:
                imap.uid("STORE", uid, "+FLAGS", "(\\Seen)")
            elif mark_seen is False:
                imap.uid("STORE", uid, "-FLAGS", "(\\Seen)")
            # IMAP MOVE (RFC 6851) ou COPY+DELETE
            result = imap.uid("MOVE", uid, destination)
            if result[0] != "OK":
                # Fallback : COPY + DELETE
                imap.uid("COPY", uid, destination)
                imap.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    if not DRY_RUN:
        imap.expunge()


def ensure_mailbox(imap, name):
    """Crée le dossier s'il n'existe pas."""
    if not DRY_RUN:
        imap.create(name)  # échoue silencieusement si déjà existant


def forward_and_delete(imap, mailbox, to_address, forward_to, smtp_server, smtp_user, smtp_password):
    """Forward les emails adressés à to_address vers forward_to avec une note, puis les supprime."""
    uids = search_by_header(imap, mailbox, "TO", [to_address])
    log.info(f"FORWARD {to_address} → {forward_to} : {len(uids)} message(s)")
    if not uids:
        return

    imap.select(mailbox, readonly=False)
    for uid in uids:
        status, data = imap.uid("FETCH", uid, "(RFC822)")
        if status != "OK" or not data or not data[0]:
            log.warning(f"  FETCH uid={uid.decode()} échoué")
            continue

        raw_email = data[0][1]
        original_msg = message_from_bytes(raw_email, policy=email_policy.compat32)

        orig_subject = str(make_header(decode_header(original_msg.get("Subject", "(sans objet)"))))
        orig_from    = original_msg.get("From", "")
        orig_date    = original_msg.get("Date", "")

        log.info(f"  FORWARD uid={uid.decode()} : {orig_subject[:60]}")

        if not DRY_RUN:
            note_text = (
                f"⚠️ Ce message vous est transmis car il a été adressé par erreur à "
                f"{to_address} (domaine privé) au lieu de "
                f"{forward_to} (votre adresse).\n\n"
                "Merci de bien vouloir informer votre interlocuteur de corriger "
                "l'adresse email dans son carnet d'adresses.\n\n"
                + "─" * 40 + "\n"
                + "Message original :\n"
                + f"De      : {orig_from}\n"
                + f"Date    : {orig_date}\n"
                + f"Objet   : {orig_subject}\n"
                + "─" * 40
            )

            fwd = MIMEMultipart("mixed")
            fwd["From"]    = smtp_user
            fwd["To"]      = forward_to
            fwd["Subject"] = f"Fwd: {orig_subject}"

            fwd.attach(MIMEText(note_text, "plain", "utf-8"))
            fwd.attach(MIMEMessage(original_msg))

            try:
                with smtplib.SMTP_SSL(smtp_server, 465) as smtp:
                    smtp.login(smtp_user, smtp_password)
                    smtp.sendmail(smtp_user, forward_to, fwd.as_bytes())
                log.info(f"  → Forwardé à {forward_to}")
            except Exception as e:
                log.error(f"  SMTP erreur uid={uid.decode()} : {e}")
                continue  # ne pas supprimer si le forward a échoué

            imap.uid("STORE", uid, "+FLAGS", "(\\Deleted)")

    if not DRY_RUN:
        imap.expunge()


def _decode_original_headers(raw_email):
    """Parse les headers décodés + retourne les 2 objets Message (compat32 + default).

    Retourne (orig_subject, orig_from, orig_date, original_msg_compat32, parsed_modern_or_None).
    parsed_modern peut être None si le parse policy=default échoue (fallback gracieux).
    """
    original_msg = message_from_bytes(raw_email, policy=email_policy.compat32)
    parsed_modern = None
    try:
        parsed_modern = message_from_bytes(raw_email, policy=email_policy.default)
    except Exception as e:
        log.warning(f"  parse policy=default échoué, fallback : {e}")
    orig_subject = str(make_header(decode_header(original_msg.get("Subject", "(sans objet)"))))
    orig_from    = original_msg.get("From", "")
    orig_date    = original_msg.get("Date", "")
    return orig_subject, orig_from, orig_date, original_msg, parsed_modern


def _build_copy_message(original_msg, parsed_modern, *, subject, intro_lines,
                        smtp_user, forward_to, extra_headers=None):
    """Construit le message de 'Copie automatique' (multipart/mixed) — corps inliné.

    - extrait le corps via parsed_modern.get_body(preferencelist=('html','plain'))
    - construit multipart/mixed → multipart/alternative (plain + html, html éventuellement
      encapsulé dans multipart/related pour images CID inline) + .eml en pièce jointe
    - encodage UTF-8 forcé partout

    Args:
      original_msg : Message compat32 (pour MIMEMessage attachement .eml)
      parsed_modern : Message policy=default (pour get_body/iter_attachments) — peut être None
      subject : Subject final du message envoyé (avec préfixe éventuel ex. "[ALIAS] xxx")
      intro_lines : list de tuples (label, value) pour l'en-tête humain inséré dans le corps.
                    Premier tuple = titre (ex. ("📩 Copie automatique — email reçu à",
                    "alias@example.com")). Les suivants sont des paires affichées
                    "Label : Value" (ex. ("De", orig_from), ("Date", orig_date), ...).
      extra_headers : dict de headers SMTP supplémentaires (X-Imap-Filter-Source, etc.)

    Retourne : bytes prêts à passer à smtp.sendmail.
    """
    # ── Extraction du corps original ────────────────────────
    html_body = None
    plain_body = None
    related_parts = []  # images CID inline
    if parsed_modern is not None:
        try:
            body = parsed_modern.get_body(preferencelist=('html', 'plain'))
            if body is not None:
                ctype = body.get_content_type()
                if ctype == 'text/html':
                    html_body = body.get_content()
                    plain_alt = parsed_modern.get_body(preferencelist=('plain',))
                    if plain_alt is not None:
                        try:
                            plain_body = plain_alt.get_content()
                        except Exception:
                            plain_body = None
                else:
                    plain_body = body.get_content()
            # Collecter toutes les parts image avec Content-ID
            for part in parsed_modern.walk():
                if part.get_content_maintype() == 'image' and part.get('Content-ID'):
                    related_parts.append(part)
        except Exception as e:
            log.warning(f"  extraction corps original échouée : {e}")

    # ── Racine multipart/mixed ──────────────────────────────
    root = MIMEMultipart("mixed")
    root["From"]    = smtp_user
    root["To"]      = forward_to
    root["Subject"] = subject
    if extra_headers:
        for k, v in extra_headers.items():
            root[k] = v

    # ── multipart/alternative (plain + html) ────────────────
    alt = MIMEMultipart("alternative")

    # En-tête humain — plain
    plain_lines = []
    if intro_lines:
        head_label, head_value = intro_lines[0]
        plain_lines.append(f"{head_label} : {head_value}" if head_value else head_label)
        for label, value in intro_lines[1:]:
            plain_lines.append(f"{label:<7s} : {value}")
    plain_header = "\n".join(plain_lines) + "\n" + ("─" * 40) + "\n\n"
    plain_content = plain_header + (
        plain_body if plain_body
        else "(corps original disponible uniquement en HTML ou dans la pièce jointe .eml)"
    )
    alt.attach(MIMEText(plain_content, "plain", "utf-8"))

    # En-tête humain — html
    html_rows = ""
    if intro_lines:
        head_label, head_value = intro_lines[0]
        if head_value:
            html_rows += (
                f'<div style="margin-bottom:6px;">{html_module.escape(head_label)} : '
                f'<code>{html_module.escape(head_value)}</code></div>'
            )
        else:
            html_rows += f'<div style="margin-bottom:6px;">{html_module.escape(head_label)}</div>'
        for label, value in intro_lines[1:]:
            html_rows += (
                f'<div><strong>{html_module.escape(label)}</strong> : '
                f'{html_module.escape(value or "")}</div>'
            )
    html_header = (
        '<div style="background:#f0f4f8;border-left:4px solid #4a90e2;'
        'padding:12px 16px;margin:0 0 16px 0;'
        'font-family:-apple-system,BlinkMacSystemFont,sans-serif;font-size:14px;color:#333;">'
        + html_rows + '</div>'
    )
    if html_body:
        full_html = (
            '<!doctype html><html><head><meta charset="utf-8"></head><body>'
            + html_header + html_body + '</body></html>'
        )
    elif plain_body:
        full_html = (
            '<!doctype html><html><head><meta charset="utf-8"></head><body>'
            + html_header
            + '<pre style="white-space:pre-wrap;font-family:-apple-system,sans-serif;'
              'font-size:14px;color:#222;">'
            + html_module.escape(plain_body)
            + '</pre></body></html>'
        )
    else:
        full_html = (
            '<!doctype html><html><head><meta charset="utf-8"></head><body>'
            + html_header
            + '<p><em>Corps original non extractible — voir la pièce jointe .eml.</em></p>'
            + '</body></html>'
        )

    if related_parts:
        related = MIMEMultipart("related")
        related.attach(MIMEText(full_html, "html", "utf-8"))
        for img_part in related_parts:
            try:
                img_data = img_part.get_payload(decode=True)
                if not img_data:
                    continue
                img_subtype = img_part.get_content_subtype()
                img_mime = MIMEImage(img_data, _subtype=img_subtype)
                cid = img_part.get('Content-ID')
                if img_mime.get('Content-ID'):
                    img_mime.replace_header('Content-ID', cid)
                else:
                    img_mime.add_header('Content-ID', cid)
                img_mime.add_header('Content-Disposition', 'inline')
                related.attach(img_mime)
            except Exception as e:
                log.warning(f"  image CID skip : {e}")
        alt.attach(related)
    else:
        alt.attach(MIMEText(full_html, "html", "utf-8"))

    root.attach(alt)

    # ── Pièce jointe .eml original (conservée) ──────────────
    attachment = MIMEMessage(original_msg)
    attachment.add_header('Content-Disposition', 'attachment', filename='original.eml')
    root.attach(attachment)

    return root.as_bytes()


def copy_silently(imap, mailbox, to_address, forward_to, smtp_server, smtp_user, smtp_password):
    """Copie silencieuse vers forward_to sans supprimer l'original.
    Corps original réinjecté inline (lisible iOS Mail) + .eml conservé en pièce jointe.
    """
    uids = search_by_header(imap, mailbox, "TO", [to_address])
    log.info(f"COPY {to_address} → {forward_to} : {len(uids)} message(s)")
    if not uids:
        return

    imap.select(mailbox, readonly=False)
    for uid in uids:
        status, data = imap.uid("FETCH", uid, "(RFC822)")
        if status != "OK" or not data or not data[0]:
            log.warning(f"  FETCH uid={uid.decode()} échoué")
            continue

        raw_email = data[0][1]
        try:
            orig_subject, orig_from, orig_date, original_msg, parsed_modern = \
                _decode_original_headers(raw_email)
        except Exception as e:
            log.error(f"  parse headers uid={uid.decode()} : {e}")
            continue

        log.info(f"  COPY uid={uid.decode()} : {orig_subject[:60]}")

        # Préfixe auto-dérivé du local-part : alias@example.com → [ALIAS]
        local_prefix = to_address.split("@")[0].upper()
        if not DRY_RUN:
            try:
                payload = _build_copy_message(
                    original_msg, parsed_modern,
                    subject=f"[{local_prefix}] {orig_subject}",
                    intro_lines=[
                        ("📩 Copie automatique — email reçu à", to_address),
                        ("De", orig_from),
                        ("Date", orig_date),
                        ("Objet", orig_subject),
                    ],
                    smtp_user=smtp_user,
                    forward_to=forward_to,
                    extra_headers={"X-Imap-Filter-Source": to_address},
                )
            except Exception as e:
                log.error(f"  construction message uid={uid.decode()} : {e}")
                continue

            try:
                with smtplib.SMTP_SSL(smtp_server, 465) as smtp:
                    smtp.login(smtp_user, smtp_password)
                    smtp.sendmail(smtp_user, forward_to, payload)
                log.info(f"  → Copié à {forward_to}")
                # Marquer comme vu (pas supprimé)
                imap.uid("STORE", uid, "+FLAGS", "(\\Seen)")
            except Exception as e:
                log.error(f"  SMTP erreur uid={uid.decode()} : {e}")


def forward_unseen(imap, mailbox, forward_to, smtp_server, smtp_user, smtp_password):
    """Forward tous les messages non lus vers forward_to, puis les marque comme lus."""
    imap.select(mailbox, readonly=DRY_RUN)
    status, data = imap.uid("SEARCH", None, "UNSEEN")
    if status != "OK" or not data[0]:
        log.info(f"FORWARD UNSEEN → {forward_to} : 0 message(s)")
        return
    uids = data[0].split()
    log.info(f"FORWARD UNSEEN → {forward_to} : {len(uids)} message(s)")

    if DRY_RUN:
        for uid in uids:
            log.info(f"  [DRY-RUN] FORWARD uid={uid.decode()}")
        return

    imap.select(mailbox, readonly=False)
    for uid in uids:
        status, data = imap.uid("FETCH", uid, "(RFC822)")
        if status != "OK" or not data or not data[0]:
            log.warning(f"  FETCH uid={uid.decode()} échoué")
            continue

        raw_email = data[0][1]
        original_msg = message_from_bytes(raw_email, policy=email_policy.compat32)
        orig_subject = str(make_header(decode_header(original_msg.get("Subject", "(sans objet)"))))
        orig_from    = original_msg.get("From", "")
        orig_date    = original_msg.get("Date", "")

        log.info(f"  FORWARD uid={uid.decode()} : {orig_subject[:60]}")

        note_text = (
            f"Message transféré automatiquement depuis {smtp_user}\n"
            + "─" * 40 + "\n"
            + f"De      : {orig_from}\n"
            + f"Date    : {orig_date}\n"
            + f"Objet   : {orig_subject}\n"
            + "─" * 40
        )

        fwd = MIMEMultipart("mixed")
        fwd["From"]    = smtp_user
        fwd["To"]      = forward_to
        fwd["Subject"] = f"Fwd: {orig_subject}"
        fwd.attach(MIMEText(note_text, "plain", "utf-8"))
        fwd.attach(MIMEMessage(original_msg))

        try:
            with smtplib.SMTP_SSL(smtp_server, 465) as smtp:
                smtp.login(smtp_user, smtp_password)
                smtp.sendmail(smtp_user, forward_to, fwd.as_bytes())
            log.info(f"  → Forwardé à {forward_to}")
            imap.uid("STORE", uid, "+FLAGS", "(\\Seen)")
        except Exception as e:
            log.error(f"  SMTP erreur uid={uid.decode()} : {e}")
            # Ne pas marquer comme lu si le forward a échoué



def copy_by_from(imap, mailbox, from_address, forward_to, smtp_server, smtp_user, smtp_password, prefix="", flag="ImapFilterCopied"):
    """Copie vers forward_to les mails dont From contient from_address.
    Idempotent grâce à un flag IMAP custom — ne touche pas au flag \\Seen.
    Corps original réinjecté inline + .eml conservé en pièce jointe.
    """
    imap.select(mailbox, readonly=DRY_RUN)
    status, data = imap.uid("SEARCH", None, f'FROM "{from_address}" NOT KEYWORD {flag}')
    if status != "OK" or not data[0]:
        log.info(f"COPY FROM {from_address} → {forward_to} : 0 message(s)")
        return
    uids = data[0].split()
    log.info(f"COPY FROM {from_address} → {forward_to} : {len(uids)} message(s)")
    if DRY_RUN:
        for uid in uids:
            log.info(f"  [DRY-RUN] COPY uid={uid.decode()}")
        return
    imap.select(mailbox, readonly=False)
    for uid in uids:
        status, data = imap.uid("FETCH", uid, "(RFC822)")
        if status != "OK" or not data or not data[0]:
            log.warning(f"  FETCH uid={uid.decode()} échoué")
            continue
        raw_email = data[0][1]
        try:
            orig_subject, orig_from, orig_date, original_msg, parsed_modern = \
                _decode_original_headers(raw_email)
        except Exception as e:
            log.error(f"  parse headers uid={uid.decode()} : {e}")
            continue

        log.info(f"  COPY uid={uid.decode()} : {orig_subject[:60]}")

        try:
            payload = _build_copy_message(
                original_msg, parsed_modern,
                subject=f"{prefix}{orig_subject}" if prefix else orig_subject,
                intro_lines=[
                    (f"📩 Copie automatique — mail reçu dans {mailbox} de {smtp_user}", ""),
                    ("De", orig_from),
                    ("Date", orig_date),
                    ("Objet", orig_subject),
                ],
                smtp_user=smtp_user,
                forward_to=forward_to,
                extra_headers={
                    "X-Imap-Filter-Source": f"{mailbox} de {smtp_user}",
                    "X-Imap-Filter-Original-From": orig_from,
                },
            )
        except Exception as e:
            log.error(f"  construction message uid={uid.decode()} : {e}")
            continue

        try:
            with smtplib.SMTP_SSL(smtp_server, 465) as smtp:
                smtp.login(smtp_user, smtp_password)
                smtp.sendmail(smtp_user, forward_to, payload)
            log.info(f"  → Copié à {forward_to}")
            imap.uid("STORE", uid, "+FLAGS", f"({flag})")
        except Exception as e:
            log.error(f"  SMTP erreur uid={uid.decode()} : {e}")



def copy_by_recipient(imap, mailbox, recipient_address, forward_to, smtp_server, smtp_user, smtp_password, prefix="", flag="ImapFilterCopiedTo"):
    """Copie vers forward_to les mails ou recipient_address figure en To, Cc ou Bcc.
    Idempotent grâce à un flag IMAP custom — ne touche pas au flag \\Seen.
    Corps original reinjecte inline + .eml conserve en piece jointe.
    """
    imap.select(mailbox, readonly=DRY_RUN)
    criteria = (
        f'OR OR TO "{recipient_address}" CC "{recipient_address}" '
        f'BCC "{recipient_address}" NOT KEYWORD {flag}'
    )
    status, data = imap.uid("SEARCH", None, criteria)
    if status != "OK" or not data[0]:
        log.info(f"COPY TO/CC/BCC {recipient_address} -> {forward_to} : 0 message(s)")
        return
    uids = data[0].split()
    log.info(f"COPY TO/CC/BCC {recipient_address} -> {forward_to} : {len(uids)} message(s)")
    if DRY_RUN:
        for uid in uids:
            log.info(f"  [DRY-RUN] COPY uid={uid.decode()}")
        return
    imap.select(mailbox, readonly=False)
    for uid in uids:
        status, data = imap.uid("FETCH", uid, "(RFC822)")
        if status != "OK" or not data or not data[0]:
            log.warning(f"  FETCH uid={uid.decode()} echoue")
            continue
        raw_email = data[0][1]
        try:
            orig_subject, orig_from, orig_date, original_msg, parsed_modern = \
                _decode_original_headers(raw_email)
        except Exception as e:
            log.error(f"  parse headers uid={uid.decode()} : {e}")
            continue

        log.info(f"  COPY uid={uid.decode()} : {orig_subject[:60]}")

        try:
            payload = _build_copy_message(
                original_msg, parsed_modern,
                subject=f"{prefix}{orig_subject}" if prefix else orig_subject,
                intro_lines=[
                    (f"\U0001F4E9 Copie automatique — mail recu dans {mailbox} de {smtp_user} (destinataire detecte : {recipient_address})", ""),
                    ("De", orig_from),
                    ("Date", orig_date),
                    ("Objet", orig_subject),
                ],
                smtp_user=smtp_user,
                forward_to=forward_to,
                extra_headers={
                    "X-Imap-Filter-Source": f"{mailbox} de {smtp_user}",
                    "X-Imap-Filter-Original-From": orig_from,
                    "X-Imap-Filter-Recipient-Match": recipient_address,
                },
            )
        except Exception as e:
            log.error(f"  construction message uid={uid.decode()} : {e}")
            continue

        try:
            with smtplib.SMTP_SSL(smtp_server, 465) as smtp:
                smtp.login(smtp_user, smtp_password)
                smtp.sendmail(smtp_user, forward_to, payload)
            log.info(f"  -> Copie a {forward_to}")
            imap.uid("STORE", uid, "+FLAGS", f"({flag})")
        except Exception as e:
            log.error(f"  SMTP erreur uid={uid.decode()} : {e}")


def _smtp_kwargs(section):
    """SMTP settings for a config section, with optional overrides."""
    return {
        "smtp_server": section.get("smtp_server", section["server"]),
        "smtp_user": section.get("smtp_username", section["username"]),
        "smtp_password": section.get("smtp_password", section["password"]),
    }


def _prefix_from_address(address):
    """Build a short subject prefix from a local-part (a.b@example.com → [AB], foo@example.com → [FOO])."""
    local = address.split("@")[0]
    if "." in local:
        initials = "".join(p[0].upper() for p in local.split(".") if p)
        return f"[{initials}] "
    return f"[{local.upper()}] "


# ─────────────────────────────────────────────
# ACCOUNT 1 — sort, forward, and optional silent copies
# ─────────────────────────────────────────────

def process_account1(imap, smtp_user, smtp_password, smtp_server, copy_to=None):
    log.info("=== account1 ===")

    # 0. Silent copies of mail sent to listed aliases
    if copy_to:
        for addr in load_rules("account1_copy_to.txt"):
            copy_silently(
                imap, "INBOX",
                to_address=addr,
                forward_to=copy_to,
                smtp_server=smtp_server,
                smtp_user=smtp_user,
                smtp_password=smtp_password,
            )
    else:
        log.info("account1: copy_to not set, skipping silent copies")

    # 1. Forward then delete (INBOX and Spam)
    for src, dst in load_forward_pairs("account1_forward_delete.txt"):
        for mailbox in ("INBOX", "Spam"):
            forward_and_delete(
                imap, mailbox,
                to_address=src,
                forward_to=dst,
                smtp_server=smtp_server,
                smtp_user=smtp_user,
                smtp_password=smtp_password,
            )

    # 2. DELETE — INBOX and Spam
    delete_to = load_rules("account1_delete_to.txt")
    uids = search_by_header(imap, "INBOX", "TO", delete_to)
    log.info(f"DELETE INBOX : {len(uids)} message(s)")
    delete_messages(imap, "INBOX", uids)

    uids = search_by_header(imap, "Spam", "TO", delete_to)
    log.info(f"DELETE Spam : {len(uids)} message(s)")
    delete_messages(imap, "Spam", uids)

    # 3. ALIRE — from + to (mark unread)
    ensure_mailbox(imap, "ALIRE")
    alire_from = load_rules("account1_alire_from.txt")
    alire_to   = load_rules("account1_alire_to.txt")
    uids  = search_by_header(imap, "INBOX", "FROM", alire_from)
    uids += search_by_header(imap, "INBOX", "TO",   alire_to)
    uids = list(set(uids))
    log.info(f"ALIRE : {len(uids)} message(s)")
    move_messages(imap, "INBOX", uids, "ALIRE", mark_seen=False)

    # 4. ATRAITER — to + from (mark unread)
    ensure_mailbox(imap, "ATRAITER")
    atraiter_to   = load_rules("account1_atraiter_to.txt")
    atraiter_from = load_rules("account1_atraiter_from.txt")
    uids  = search_by_header(imap, "INBOX", "TO",   atraiter_to)
    uids += search_by_header(imap, "INBOX", "FROM", atraiter_from)
    uids = list(set(uids))
    log.info(f"ATRAITER : {len(uids)} message(s)")
    move_messages(imap, "INBOX", uids, "ATRAITER", mark_seen=False)

    # 5. EXCHANGE — to (mark unread)
    ensure_mailbox(imap, "EXCHANGE")
    exchange_to = load_rules("account1_exchange_to.txt")
    uids = search_by_header(imap, "INBOX", "TO", exchange_to)
    log.info(f"EXCHANGE : {len(uids)} message(s)")
    move_messages(imap, "INBOX", uids, "EXCHANGE", mark_seen=False)

    # 6. SPAM — to + from (mark read)
    spam_to   = load_rules("account1_spam_to.txt")
    spam_from = load_rules("account1_spam_from.txt")
    uids  = search_by_header(imap, "INBOX", "TO",   spam_to)
    uids += search_by_header(imap, "INBOX", "FROM", spam_from)
    uids = list(set(uids))
    log.info(f"SPAM : {len(uids)} message(s)")
    move_messages(imap, "INBOX", uids, "Spam", mark_seen=True)


# ─────────────────────────────────────────────
# ACCOUNT 2 — silent copies and NAS / device alerts
# ─────────────────────────────────────────────

def process_account2(imap, smtp_user=None, smtp_password=None, smtp_server=None, copy_to=None):
    log.info("=== account2 ===")

    if copy_to and smtp_user and smtp_password and smtp_server:
        for addr in load_rules("account2_copy_from.txt"):
            copy_by_from(
                imap, "INBOX",
                from_address=addr,
                forward_to=copy_to,
                smtp_server=smtp_server,
                smtp_user=smtp_user,
                smtp_password=smtp_password,
                prefix=_prefix_from_address(addr),
            )

        for addr in load_rules("account2_copy_to.txt"):
            raw_prefix = _prefix_from_address(addr)  # "[AB] "
            dest_prefix = "[->" + raw_prefix[1:] if raw_prefix.startswith("[") else raw_prefix
            copy_by_recipient(
                imap, "INBOX",
                recipient_address=addr,
                forward_to=copy_to,
                smtp_server=smtp_server,
                smtp_user=smtp_user,
                smtp_password=smtp_password,
                prefix=dest_prefix,
            )
    else:
        log.info("account2: copy_to or SMTP not set, skipping silent copies")

    ensure_mailbox(imap, "NAS")
    nas_subjects = load_rules("account2_nas_subject.txt")
    nas_from     = load_rules("account2_nas_from.txt")

    uids = []
    for subj in nas_subjects:
        found = search_messages(imap, "INBOX", f'(SUBJECT "{subj}")')
        uids.extend(found)
    uids += search_by_header(imap, "INBOX", "FROM", nas_from)
    uids = list(set(uids))
    log.info(f"NAS : {len(uids)} message(s)")
    move_messages(imap, "INBOX", uids, "NAS", mark_seen=True)


# ─────────────────────────────────────────────
# ACCOUNT 3 — forward every unseen message
# ─────────────────────────────────────────────

def process_account3(imap, smtp_user, smtp_password, smtp_server, forward_unseen_to=None):
    log.info("=== account3 ===")
    if not forward_unseen_to:
        log.warning("account3: forward_unseen_to not set, skipping")
        return
    forward_unseen(imap, "INBOX", forward_unseen_to, smtp_server, smtp_user, smtp_password)


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────

def main():
    if DRY_RUN:
        log.info(">>> MODE DRY-RUN : aucune modification IMAP <<<")

    config = configparser.ConfigParser()
    if not CONFIG_FILE.exists():
        log.error(f"Missing {CONFIG_FILE} — copy config.example.ini and fill in your values.")
        sys.exit(2)
    config.read(CONFIG_FILE)

    if "account1" in config:
        try:
            c1 = config["account1"]
            smtp = _smtp_kwargs(c1)
            imap1 = connect(c1["server"], c1["username"], c1["password"], c1.getboolean("ssl"))
            process_account1(imap1, copy_to=c1.get("copy_to") or None, **smtp)
            imap1.logout()
        except Exception as e:
            log.error(f"account1 erreur : {e}")
    else:
        log.warning("section [account1] missing, skipping")

    if "account2" in config:
        try:
            c2 = config["account2"]
            smtp = _smtp_kwargs(c2)
            imap2 = connect(c2["server"], c2["username"], c2["password"], c2.getboolean("ssl"))
            process_account2(imap2, copy_to=c2.get("copy_to") or None, **smtp)
            imap2.logout()
        except Exception as e:
            log.error(f"account2 erreur : {e}")
    else:
        log.warning("section [account2] missing, skipping")

    if "account3" in config:
        try:
            c3 = config["account3"]
            smtp = _smtp_kwargs(c3)
            imap3 = connect(c3["server"], c3["username"], c3["password"], c3.getboolean("ssl"))
            process_account3(
                imap3,
                forward_unseen_to=c3.get("forward_unseen_to") or None,
                **smtp,
            )
            imap3.logout()
        except Exception as e:
            log.error(f"account3 erreur : {e}")
    else:
        log.warning("section [account3] missing, skipping")

    log.info("Terminé.")


if __name__ == "__main__":
    # Lock exclusif : évite les exécutions concurrentes si l'intervalle est plus court que l'exécution
    lock_fd = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("Une instance est déjà en cours — skip.")
        lock_fd.close()
        sys.exit(0)
    try:
        main()
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()
