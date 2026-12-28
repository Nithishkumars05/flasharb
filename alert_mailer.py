"""Email alerts for FlashArb. Runs every 2 minutes (systemd timer), reads the bot's NEW log lines and emails you when:
  - a trade is SENT, WON or LOST
  - a limit stops a trade (daily budget, wallet low) or the overall stop is reached
  - the bot crashes (Traceback) or is not running
plus one daily summary at about 08:00 IST. It never touches the bot, the wallet or any key.

Settings in ~/flasharb/.env:
  ALERT_EMAIL_FROM=yourname@gmail.com
  ALERT_EMAIL_APP_PASSWORD=abcdabcdabcdabcd     (a Gmail "App password", NOT your Gmail password)
  ALERT_EMAIL_TO=yourname@gmail.com             (can be the same address)

Test:  .venv/bin/python alert_mailer.py --test    (sends one test email, ~5 s)
"""
import json
import re
import smtplib
import subprocess
import sys
import time
from email.mime.text import MIMEText
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot import config as C  # noqa: E402

STATE = C.LOGS / "alert_state.json"
PATTERNS = [
    (re.compile(r"\| SENT 0x"), "Trade SENT"),
    (re.compile(r"\bWIN 0x"), "WIN"),
    (re.compile(r"\bLOST 0x"), "Lost race"),
    (re.compile(r"not sent: (?!.*transactions still pending)"), "Trade blocked by a limit"),
    (re.compile(r"Overall stop reached|Stopped for good"), "BOT STOPPED (overall limit)"),
    (re.compile(r"CRASH MODE ON"), "CRASH MODE ON"),
    (re.compile(r"CRASH MODE OFF"), "Crash mode off (early stop)"),
    (re.compile(r"Traceback"), "BOT ERROR"),
]


def send(subject, body):
    frm, pw, to = C.env("ALERT_EMAIL_FROM"), C.env("ALERT_EMAIL_APP_PASSWORD"), C.env("ALERT_EMAIL_TO")
    if not (frm and pw and to):
        raise SystemExit("set ALERT_EMAIL_FROM, ALERT_EMAIL_APP_PASSWORD, ALERT_EMAIL_TO in .env")
    msg = MIMEText(body)
    msg["Subject"], msg["From"], msg["To"] = f"[FlashArb] {subject}", frm, to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(frm, pw.replace(" ", ""))
        s.send_message(msg)


def missed():
    """The daily truth check: every real liquidation on Base in 24 h and whether we saw / took it."""
    try:
        r = subprocess.run([sys.executable, str(Path(__file__).with_name("missed_liqs.py")), "--hours", "24"],
                           capture_output=True, text=True, timeout=900, cwd=str(Path(__file__).parent))
        return "Real liquidations on Base vs our bot (last 24 h):\n" + (r.stdout or r.stderr)[-6000:]
    except Exception as e:
        return f"(missed-liquidations check failed: {e})"


def journal(args):
    return subprocess.run(["journalctl", "-u", "flasharb", "--no-pager", "-o", "cat", *args],
                          capture_output=True, text=True, timeout=60).stdout


def main():
    if "--test" in sys.argv:
        last = [ln for ln in journal(["-n", "200"]).splitlines() if "[status" in ln][-1:]
        send("test email: alerts are working", "This is a test from your FlashArb server.\n\nLatest status:\n" +
             "\n".join(last))
        print("test email sent")
        return
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    hits, cursor = [], st.get("cursor")
    out = subprocess.run(["journalctl", "-u", "flasharb", "--no-pager", "-o", "json"] +
                         (["--after-cursor", cursor] if cursor else ["--since", "-3 min"]),
                         capture_output=True, text=True, timeout=60).stdout
    for line in out.splitlines():
        try:
            j = json.loads(line)
        except Exception:
            continue
        cursor = j.get("__CURSOR", cursor)
        m = j.get("MESSAGE", "")
        if isinstance(m, list):
            m = bytes(m).decode(errors="ignore")
        for rx, label in PATTERNS:
            if rx.search(m):
                hits.append((label, m.strip()))
                break
    active = subprocess.run(["systemctl", "is-active", "flasharb"], capture_output=True, text=True).stdout.strip()
    now = time.time()
    if active != "active" and now - st.get("down_mail", 0) > 3600:
        hits.append(("BOT NOT RUNNING", f"systemctl says: {active}. Check: journalctl -u flasharb -n 40"))
        st["down_mail"] = now
    if hits:
        labels = sorted({h[0] for h in hits}, key=lambda x: [p[1] for p in PATTERNS].index(x)
                        if x in [p[1] for p in PATTERNS] else 99)
        body = "\n\n".join(f"{lab}:\n{txt}" for lab, txt in hits[:40])
        if len(hits) > 40:
            body += f"\n\n... and {len(hits) - 40} more lines."
        send(", ".join(labels), body)
    day = time.strftime("%Y-%m-%d", time.gmtime(now + 5.5 * 3600))
    hour = time.gmtime(now + 5.5 * 3600).tm_hour
    if hour >= 8 and st.get("summary_day") != day:
        last = [ln for ln in journal(["--since", "-24 h"]).splitlines() if "[status" in ln][-1:]
        n = {lab: 0 for _, lab in PATTERNS}
        for ln in journal(["--since", "-24 h"]).splitlines():
            for rx, lab in PATTERNS:
                if rx.search(ln):
                    n[lab] += 1
                    break
        body = (f"Daily summary (last 24 h)\nBot: {active}\n" +
                "\n".join(f"  {k}: {v}" for k, v in n.items()) + "\n\nLatest status:\n" + "\n".join(last) +
                "\n\n" + missed())
        send(f"daily summary {day}", body)
        st["summary_day"] = day
    st["cursor"] = cursor
    STATE.write_text(json.dumps(st))


if __name__ == "__main__":
    main()
