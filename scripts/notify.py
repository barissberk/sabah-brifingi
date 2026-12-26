"""Arıza bildirimi: yalnızca bülten sahibine (SMTP_USER) kısa bir e-posta gönderir; abonelere gitmez.

Yalnızca standart kütüphane kullanır: bağımlılık kurulumu bozulsa da çalışır.
    python3 scripts/notify.py "Konu" "Metin"
"""
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage


def build(subject: str, body: str, owner: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = f"⚠️ {subject}", f"Bülten Bekçisi <{owner}>", owner
    msg.set_content(body)
    return msg


def main() -> int:
    owner, password = os.environ.get("SMTP_USER", ""), os.environ.get("SMTP_PASSWORD", "")
    if not (owner and password and len(sys.argv) == 3):
        print("Bildirim gönderilemedi: SMTP bilgisi veya metin eksik")
        return 1
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(owner, password)
        smtp.send_message(build(sys.argv[1], sys.argv[2], owner))
    print("Bildirim gönderildi")
    return 0


if __name__ == "__main__":
    sys.exit(main())
