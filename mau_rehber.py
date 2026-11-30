from panel_result import panel_only, write_result, person_summary
import csv
import html
import json
import logging
import os
import smtplib
import sys
import time
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

API_URL = "https://rehber.maltepe.edu.tr/rehber/Home/GetPerson"
STATE_FILE = Path(os.getenv("STATE_FILE", "rehber_durumu.csv"))
VOWELS = ("a", "e", "i", "u", "ı", "ü")
MIN_PERSONNEL = int(os.getenv("MIN_PERSONNEL", "50"))
CHANGE_LOG_FILE = Path(os.getenv("CHANGE_LOG_FILE", "haftalik_degisiklikler.csv"))
CHANGE_LOG_FIELDS = ("Tarih", "Durum", "Unvan", "Ad", "Soyad", "Birim", "Görev", "E-posta")
CHANGE_LOG_KEEP_DAYS = 90
LOCAL_TZ = ZoneInfo("Europe/Istanbul")


def local_now():
    return datetime.now(LOCAL_TZ)


def weekly_mode():
    return os.getenv("WEEKLY_REPORT", "").strip().lower() == "true"


def setup_logging():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Eksik ortam değişkeni: {name}")
    return value


def fetch_one(session, token, letter, premium=False):
    params = {"token": token, "url": API_URL}
    if premium:
        params.update(super="true", geoCode="tr")
    response = session.post(
        "https://api.scrape.do/",
        params=params,
        json={"groupId": None, "key": letter, "nameLike": True},
        timeout=90,
    )
    response.raise_for_status()
    payload = response.json()
    data = payload.get("Data", payload) if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        raise ValueError(f"'{letter}' sorgusu beklenen listeyi döndürmedi")
    return data


def fetch_personnel():
    token = required("SCRAPEDO_TOKEN")
    results = {}
    pending = list(VOWELS)
    with requests.Session() as session:
        for premium in (False, False, True, True):
            if not pending:
                break
            failed = []
            for letter in pending:
                try:
                    results[letter] = fetch_one(session, token, letter, premium)
                    logging.info("'%s': %d kayıt", letter, len(results[letter]))
                except Exception as exc:
                    logging.warning("'%s' alınamadı (%s): %s", letter, "premium" if premium else "standart", exc)
                    failed.append(letter)
            pending = failed
            if pending:
                time.sleep(2)
    if pending:
        raise RuntimeError("Eksik tarama; durum dosyası korunuyor. Harfler: " + ", ".join(pending))

    unique = {}
    for letter in VOWELS:
        for person in results[letter]:
            key = "|".join(
                [
                    str(person.get("Adi", "")).replace(" ", "").upper(),
                    str(person.get("Soyadi", "")).replace(" ", "").upper(),
                    str(person.get("Mail", "")).strip().casefold(),
                    str(person.get("BirimAdi", "")).strip().casefold(),
                ]
            )
            unique.setdefault(key, normalize(person))
    personnel = list(unique.values())
    if len(personnel) < MIN_PERSONNEL:
        raise RuntimeError(f"Yalnızca {len(personnel)} kişi geldi; durum dosyası güvenlik için korunuyor")
    return personnel


def normalize(p):
    return {
        "Unvan": str(p.get("Unvan", "") or "").strip(),
        "Ad": str(p.get("Adi", p.get("Ad", "")) or "").strip(),
        "Soyad": str(p.get("Soyadi", p.get("Soyad", "")) or "").strip(),
        "Birim": str(p.get("BirimAdi", p.get("Birim", "")) or "").strip(),
        "Görev": str(p.get("GorevAdi", p.get("Görev", "")) or "").strip(),
        "E-posta": str(p.get("Mail", p.get("E-posta", "")) or "").strip(),
        "Dahili": str(p.get("Dahili", "") or "").strip(),
    }


def person_key(p):
    email = p["E-posta"].casefold()
    return ("mail", email) if email else ("name", (p["Ad"] + " " + p["Soyad"]).strip().casefold())


def load_state():
    if not STATE_FILE.exists():
        return []
    with STATE_FILE.open(encoding="utf-8-sig", newline="") as handle:
        return [normalize(row) for row in csv.DictReader(handle)]


def save_state(rows):
    if panel_only():
        return
    fields = ("Unvan", "Ad", "Soyad", "Birim", "Görev", "E-posta", "Dahili")
    temp = STATE_FILE.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(STATE_FILE)


def load_change_log():
    if not CHANGE_LOG_FILE.exists():
        return []
    rows = []
    with CHANGE_LOG_FILE.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                row["_when"] = datetime.fromisoformat(row["Tarih"])
            except (KeyError, TypeError, ValueError):
                continue
            rows.append(row)
    return rows


def record_changes(added, removed):
    """Tespit edilen değişiklikleri haftalık rapor için günlüğe ekler; eski kayıtları budar."""
    if panel_only() or not (added or removed):
        return
    now = local_now()
    cutoff = now - timedelta(days=CHANGE_LOG_KEEP_DAYS)
    rows = [r for r in load_change_log() if r["_when"] >= cutoff]
    stamp = now.isoformat(timespec="seconds")
    for status, people in (("Yeni", added), ("Ayrılan", removed)):
        for p in people:
            rows.append({"Tarih": stamp, "Durum": status, **{k: p.get(k, "") for k in CHANGE_LOG_FIELDS[2:]}})
    temp = CHANGE_LOG_FILE.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CHANGE_LOG_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(CHANGE_LOG_FILE)


def weekly_changes(days=7):
    cutoff = local_now() - timedelta(days=days)
    rows = [r for r in load_change_log() if r["_when"] >= cutoff]
    rows.sort(key=lambda r: r["_when"])
    return [r for r in rows if r["Durum"] == "Yeni"], [r for r in rows if r["Durum"] == "Ayrılan"]


def compare(old, new):
    old_map = {person_key(p): p for p in old}
    new_map = {person_key(p): p for p in new}
    return [p for k, p in new_map.items() if k not in old_map], [p for k, p in old_map.items() if k not in new_map]


def email_shell(eyebrow, title, subtitle, content, accent="#0071e3"):
    return f"""<!doctype html>
<html><body style="margin:0;padding:0;background:#f5f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;color:#1d1d1f;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f5f5f7;">
<tr><td align="center" style="padding:40px 16px;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:720px;background:#ffffff;border-radius:24px;overflow:hidden;box-shadow:0 8px 32px rgba(0,0,0,.08);">
<tr><td style="height:6px;background:{accent};font-size:0;">&nbsp;</td></tr>
<tr><td style="padding:44px 44px 26px;">
<div style="font-size:12px;line-height:18px;font-weight:700;letter-spacing:1.4px;text-transform:uppercase;color:{accent};">{eyebrow}</div>
<h1 style="margin:10px 0 12px;font-size:34px;line-height:40px;letter-spacing:-.7px;font-weight:700;color:#1d1d1f;">{title}</h1>
<p style="margin:0;font-size:17px;line-height:26px;color:#6e6e73;">{subtitle}</p>
</td></tr>
<tr><td style="padding:0 44px 44px;">{content}</td></tr>
</table>
<p style="margin:20px 0 0;font-size:12px;line-height:18px;color:#86868b;">Maltepe Personel Takip · GitHub Actions</p>
</td></tr></table></body></html>"""


def report_html(added, removed, total):
    def table(title, color, tint, rows):
        if not rows:
            return ""
        body = "".join(
            f"""<tr>
            <td style="padding:15px 12px;border-bottom:1px solid #e8e8ed;font-size:14px;line-height:20px;font-weight:600;color:#1d1d1f;">{html.escape((p['Ad']+' '+p['Soyad']).strip())}</td>
            <td style="padding:15px 12px;border-bottom:1px solid #e8e8ed;font-size:13px;line-height:19px;color:#515154;">{html.escape(p['Birim'])}</td>
            <td style="padding:15px 12px;border-bottom:1px solid #e8e8ed;font-size:13px;line-height:19px;color:#515154;">{html.escape(p['Görev'])}</td>
            </tr>"""
            for p in rows
        )
        return f"""<div style="margin-top:28px;">
        <div style="display:inline-block;padding:7px 12px;border-radius:999px;background:{tint};color:{color};font-size:13px;font-weight:700;">{title} · {len(rows)}</div>
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-top:12px;border:1px solid #e8e8ed;border-radius:16px;border-collapse:separate;border-spacing:0;overflow:hidden;">
        <tr style="background:#f5f5f7;"><th style="padding:12px;text-align:left;font-size:11px;letter-spacing:.5px;color:#6e6e73;">AD SOYAD</th><th style="padding:12px;text-align:left;font-size:11px;letter-spacing:.5px;color:#6e6e73;">BİRİM</th><th style="padding:12px;text-align:left;font-size:11px;letter-spacing:.5px;color:#6e6e73;">GÖREV</th></tr>
        {body}</table></div>"""

    summary = f"""<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin:8px 0 4px;">
    <tr>
      <td width="33%" style="padding:16px 8px 16px 0;"><div style="padding:18px;border-radius:16px;background:#f5f5f7;"><div style="font-size:28px;font-weight:700;">{total}</div><div style="font-size:12px;color:#6e6e73;">Toplam personel</div></div></td>
      <td width="33%" style="padding:16px 4px;"><div style="padding:18px;border-radius:16px;background:#edfaF1;"><div style="font-size:28px;font-weight:700;color:#188038;">+{len(added)}</div><div style="font-size:12px;color:#52755d;">Yeni katılan</div></div></td>
      <td width="33%" style="padding:16px 0 16px 8px;"><div style="padding:18px;border-radius:16px;background:#fff1f0;"><div style="font-size:28px;font-weight:700;color:#d93025;">−{len(removed)}</div><div style="font-size:12px;color:#8f5a56;">Ayrılan</div></div></td>
    </tr></table>"""
    content = summary + table("Yeni katılanlar", "#188038", "#eaf7ee", added) + table("Ayrılanlar", "#d93025", "#fff0ef", removed)
    return email_shell(
        "Personel Rehberi",
        "Rehberde değişiklik var." if (added or removed) else "Rehber kontrolü tamamlandı.",
        (
            f"{datetime.now().strftime('%d.%m.%Y %H:%M')} itibarıyla güncel karşılaştırma özeti."
            if (added or removed)
            else f"{datetime.now().strftime('%d.%m.%Y %H:%M')} itibarıyla personel değişikliği tespit edilmedi."
        ),
        content,
    )


def weekly_report_html(added, removed, total, warning=""):
    now = local_now()
    start = now - timedelta(days=7)
    period = f"{start.strftime('%d.%m.%Y')} – {now.strftime('%d.%m.%Y')}"

    def table(title, color, tint, rows):
        if not rows:
            return ""
        body = "".join(
            f"""<tr>
            <td style="padding:15px 12px;border-bottom:1px solid #e8e8ed;font-size:13px;line-height:19px;color:#515154;white-space:nowrap;">{r['_when'].astimezone(LOCAL_TZ).strftime('%d.%m.%Y')}</td>
            <td style="padding:15px 12px;border-bottom:1px solid #e8e8ed;font-size:14px;line-height:20px;font-weight:600;color:#1d1d1f;">{html.escape((r['Ad']+' '+r['Soyad']).strip())}</td>
            <td style="padding:15px 12px;border-bottom:1px solid #e8e8ed;font-size:13px;line-height:19px;color:#515154;">{html.escape(r['Birim'])}</td>
            <td style="padding:15px 12px;border-bottom:1px solid #e8e8ed;font-size:13px;line-height:19px;color:#515154;">{html.escape(r['Görev'])}</td>
            </tr>"""
            for r in rows
        )
        return f"""<div style="margin-top:28px;">
        <div style="display:inline-block;padding:7px 12px;border-radius:999px;background:{tint};color:{color};font-size:13px;font-weight:700;">{title} · {len(rows)}</div>
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-top:12px;border:1px solid #e8e8ed;border-radius:16px;border-collapse:separate;border-spacing:0;overflow:hidden;">
        <tr style="background:#f5f5f7;"><th style="padding:12px;text-align:left;font-size:11px;letter-spacing:.5px;color:#6e6e73;">TARİH</th><th style="padding:12px;text-align:left;font-size:11px;letter-spacing:.5px;color:#6e6e73;">AD SOYAD</th><th style="padding:12px;text-align:left;font-size:11px;letter-spacing:.5px;color:#6e6e73;">BİRİM</th><th style="padding:12px;text-align:left;font-size:11px;letter-spacing:.5px;color:#6e6e73;">GÖREV</th></tr>
        {body}</table></div>"""

    total_text = str(total) if total is not None else "—"
    summary = f"""<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin:8px 0 4px;">
    <tr>
      <td width="33%" style="padding:16px 8px 16px 0;"><div style="padding:18px;border-radius:16px;background:#f5f5f7;"><div style="font-size:28px;font-weight:700;">{total_text}</div><div style="font-size:12px;color:#6e6e73;">Toplam personel</div></div></td>
      <td width="33%" style="padding:16px 4px;"><div style="padding:18px;border-radius:16px;background:#edfaf1;"><div style="font-size:28px;font-weight:700;color:#188038;">+{len(added)}</div><div style="font-size:12px;color:#52755d;">Bu hafta katılan</div></div></td>
      <td width="33%" style="padding:16px 0 16px 8px;"><div style="padding:18px;border-radius:16px;background:#fff1f0;"><div style="font-size:28px;font-weight:700;color:#d93025;">−{len(removed)}</div><div style="font-size:12px;color:#8f5a56;">Bu hafta ayrılan</div></div></td>
    </tr></table>"""
    notice = ""
    if warning:
        notice = f"""<div style="margin-top:20px;padding:16px 18px;border-radius:14px;background:#fff8e1;color:#8a6d00;font-size:13px;line-height:20px;">⚠️ {html.escape(warning)}</div>"""
    if added or removed:
        content = summary + notice + table("Bu hafta katılanlar", "#188038", "#eaf7ee", added) + table("Bu hafta ayrılanlar", "#d93025", "#fff0ef", removed)
        title, subtitle = "Bu hafta rehberde değişiklik oldu.", f"{period} dönemindeki personel giriş ve çıkışları."
    else:
        content = summary + notice + """<div style="margin-top:28px;padding:22px;border-radius:18px;background:#f5f5f7;font-size:15px;line-height:22px;color:#1d1d1f;">Bu hafta personel listesinde değişiklik yok.</div>"""
        title, subtitle = "Bu hafta değişiklik yok.", f"{period} döneminde personel listesinde giriş veya çıkış tespit edilmedi."
    return email_shell("Haftalık Personel Raporu", title, subtitle, content, "#5e5ce6")


def weekly_telegram_report(added, removed, total, warning=""):
    now = local_now()
    start = now - timedelta(days=7)
    lines = [
        "🗓️ Maltepe Rehber Haftalık Raporu",
        f"📅 {start.strftime('%d.%m.%Y')} – {now.strftime('%d.%m.%Y')}",
        "",
    ]
    if warning:
        lines.extend([f"⚠️ {warning}", ""])
    if not added and not removed:
        lines.append("ℹ️ Bu hafta personel listesinde değişiklik yok.")
    else:
        lines.append(f"🟢 Katılan: {len(added)}  |  🔴 Ayrılan: {len(removed)}")
    if total is not None:
        lines.append(f"👥 Toplam: {total}")
    for title, rows in (("🟢 BU HAFTA KATILANLAR", added), ("🔴 BU HAFTA AYRILANLAR", removed)):
        if not rows:
            continue
        lines.extend(["", f"{title} ({len(rows)})"])
        for r in rows:
            name = (r["Ad"] + " " + r["Soyad"]).strip() or "İsim belirtilmemiş"
            department = r["Birim"] or "Birim belirtilmemiş"
            lines.extend([f"• {name} ({r['_when'].astimezone(LOCAL_TZ).strftime('%d.%m')})", f"  └ {department}"])
    return "\n".join(lines)


def send_weekly_report(total, warning=""):
    added, removed = weekly_changes()
    subject = (
        "Maltepe Rehber Haftalık Raporu: Bu hafta değişiklik yok"
        if not (added or removed)
        else f"Maltepe Rehber Haftalık Raporu: {len(added)} katılan, {len(removed)} ayrılan"
    )
    try:
        send_email(subject, weekly_report_html(added, removed, total, warning))
    except Exception:
        logging.exception("Haftalık rapor e-postası başarısız")
    try:
        send_telegram(weekly_telegram_report(added, removed, total, warning))
    except Exception:
        logging.exception("Haftalık rapor Telegram bildirimi başarısız")
    logging.info("Haftalık rapor gönderildi: %d katılan, %d ayrılan.", len(added), len(removed))


def send_email(subject, body):
    if panel_only():
        return
    sender = required("SENDER_EMAIL")
    password = required("SENDER_PASSWORD")
    recipients = [x.strip() for x in required("RECEIVER_EMAILS").split(",") if x.strip()]
    msg = MIMEText(body, "html", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, sender, ", ".join(recipients)
    with smtplib.SMTP(os.getenv("SMTP_SERVER", "smtp.gmail.com"), int(os.getenv("SMTP_PORT", "587"))) as server:
        server.starttls()
        server.login(sender, password)
        server.sendmail(sender, recipients, msg.as_string())


def send_telegram(text):
    if panel_only():
        return
    token, chat_id = os.getenv("TG_TOKEN", "").strip(), os.getenv("TG_ALLOWED_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > 3800 and current:
            chunks.append(current.rstrip())
            current = ""
        current += line
    if current:
        chunks.append(current.rstrip())
    for chunk in chunks:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": chunk},
            timeout=30,
        )
        response.raise_for_status()


def telegram_report(added, removed, total):
    lines = [
        "📋 Maltepe Rehber Güncellemesi",
        datetime.now().strftime("🕒 %d.%m.%Y %H:%M"),
        "",
        f"🟢 Yeni: {len(added)}  |  🔴 Ayrılan: {len(removed)}  |  👥 Toplam: {total}",
    ]

    if added:
        lines.extend(["", f"🟢 YENİ KATILANLAR ({len(added)})"])
        for person in added:
            name = (person["Ad"] + " " + person["Soyad"]).strip() or "İsim belirtilmemiş"
            department = person["Birim"] or "Birim belirtilmemiş"
            lines.extend([f"• {name}", f"  └ {department}"])

    if not added and not removed:
        lines.extend(["", "ℹ️ Bu kontrolde personel değişikliği tespit edilmedi."])

    if removed:
        lines.extend(["", f"🔴 AYRILANLAR ({len(removed)})"])
        for person in removed:
            name = (person["Ad"] + " " + person["Soyad"]).strip() or "İsim belirtilmemiş"
            department = person["Birim"] or "Birim belirtilmemiş"
            lines.extend([f"• {name}", f"  └ {department}"])

    return "\n".join(lines)


def main():
    setup_logging()
    try:
        if os.getenv("SEND_TEST_EMAIL", "").strip().lower() == "true":
            send_email(
                "Maltepe Rehber Botu Testi Başarılı",
                email_shell(
                    "Sistem Kontrolü",
                    "Her şey hazır.",
                    "GitHub Actions ve e-posta bağlantınız sorunsuz çalışıyor.",
                    f"""<div style="margin-top:28px;padding:22px;border-radius:18px;background:#f5f5f7;">
                    <div style="font-size:14px;font-weight:600;color:#1d1d1f;">Test başarıyla tamamlandı</div>
                    <div style="margin-top:7px;font-size:13px;line-height:20px;color:#6e6e73;">{datetime.now().strftime('%d.%m.%Y %H:%M')} · Personel listesi değiştirilmedi · Scrape.do kredisi kullanılmadı</div>
                    </div>""",
                    "#30a14e",
                ),
            )
            send_telegram(
                "✅ Maltepe Rehber Botu Testi Başarılı\n"
                + datetime.now().strftime("🕒 %d.%m.%Y %H:%M")
                + "\n\nE-posta ve Telegram bildirim kanalları test edildi."
            )
            logging.info("Test e-postası ve Telegram bildirimi gönderildi; rehber taraması yapılmadı.")
            return 0
        old = load_state()
        current = fetch_personnel()
        initial = not old
        added, removed = compare(old, current) if old else ([], [])
        summary = (
            "İlk karşılaştırma listesi oluşturuldu."
            if initial
            else "Değişiklik yok."
            if not (added or removed)
            else f"{len(added)} yeni katılan, {len(removed)} ayrılan."
        )
        write_result(
            "personel",
            status="success",
            summary=summary,
            total=len(current),
            added=[person_summary(p) for p in added],
            removed=[person_summary(p) for p in removed],
            initial=initial,
        )
        save_state(current)
        record_changes(added, removed)

        if weekly_mode():
            # Cuma akşamı raporu bugünkü değişiklikleri de içerdiğinden ayrı uyarı gönderilmez.
            send_weekly_report(len(current))
        # Bildirim yalnızca rehberde gerçek bir değişiklik tespit edilirse gönderilir.
        elif added or removed:
            try:
                send_email("Maltepe Rehber Değişiklik Raporu", report_html(added, removed, len(current)))
            except Exception:
                logging.exception("E-posta bildirimi başarısız")
            try:
                send_telegram(telegram_report(added, removed, len(current)))
            except Exception:
                logging.exception("Telegram bildirimi başarısız")
        else:
            logging.info("Değişiklik yok; bildirim gönderilmedi.")

        logging.info("Rehber kontrolü tamamlandı: %d yeni, %d ayrılan, %d toplam.", len(added), len(removed), len(current))
        return 0
    except Exception as exc:
        write_result("personel", status="error", summary="Kontrol tamamlanamadı. Son başarılı sonuç için panel geçmişine bakın.")
        logging.exception("Çalışma başarısız: %s", exc)
        if weekly_mode():
            send_weekly_report(None, "Bugünkü son tarama tamamlanamadı; rapor bu haftaki önceki kontrollere dayanıyor.")
        try:
            send_telegram("Maltepe Rehber botu hata verdi: " + str(exc))
        except Exception:
            logging.exception("Telegram hata bildirimi de gönderilemedi")
        return 1


if __name__ == "__main__":
    sys.exit(main())
