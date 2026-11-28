#!/usr/bin/env python3
"""KL NUKED BOT — relevé quotidien des villages disparus de Travian."""
import os
import io
import csv
import json
import base64
import logging
import re
import hmac
from datetime import datetime, timezone
from pathlib import Path
from flask import Flask, jsonify, request

import requests
from flask import Flask, jsonify
from apscheduler.schedulers.background import BackgroundScheduler

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("kl-nuked-bot")

TRAVIAN_MAP_URL = os.getenv(
    "TRAVIAN_MAP_URL",
    "https://ts7.x1.international.travian.com/map.sql",
)
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
TEST_ENDPOINT_SECRET = os.getenv("TEST_ENDPOINT_SECRET", "")
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY", "")  # ex: Djlataupe1664/kl-nuked-bot
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main")
DATA_DIR = Path(os.getenv("TRAVIAN_DATA_DIR", "data"))
MAX_DISPLAY = int(os.getenv("TRAVIAN_MAX_DISPLAY", "25"))
RUN_HOUR_UTC = int(os.getenv("RUN_HOUR_UTC", "2"))
RUN_MINUTE_UTC = int(os.getenv("RUN_MINUTE_UTC", "15"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "90"))

app = Flask(__name__)
session = requests.Session()
session.headers.update({"User-Agent": "KL-Nuked-Bot/1.0"})


def split_sql_values(text):
    """Découpe les valeurs d'un tuple SQL sans casser les virgules dans les textes."""
    values, current = [], []
    in_string = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            if in_string and i + 1 < len(text) and text[i + 1] == "'":
                current.extend(["'", "'"])
                i += 2
                continue
            # Les apostrophes échappées par antislash ne ferment pas la chaîne.
            backslashes = 0
            j = i - 1
            while j >= 0 and text[j] == "\\":
                backslashes += 1
                j -= 1
            if backslashes % 2 == 0:
                in_string = not in_string
            current.append(ch)
        elif ch == "," and not in_string:
            values.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    if current:
        values.append("".join(current).strip())
    return values


def sql_value(raw):
    raw = raw.strip()
    if raw.upper() == "NULL":
        return ""
    if len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'":
        value = raw[1:-1]
        value = value.replace("\\'", "'").replace("\\\\", "\\").replace("''", "'")
        return value
    return raw


def extract_x_world(sql_text):
    """Lit les tuples x_world d'un dump map.sql Travian."""
    rows = []
    # Le dump peut contenir un ou plusieurs INSERT/REPLACE INTO x_world.
    pattern = re.compile(
        r"(?:INSERT|REPLACE)\s+INTO\s+`?x_world`?\s*(?:\([^)]*\))?\s*VALUES\s*",
        re.IGNORECASE,
    )
    for match in pattern.finditer(sql_text):
        i = match.end()
        while i < len(sql_text):
            while i < len(sql_text) and (sql_text[i].isspace() or sql_text[i] == ","):
                i += 1
            if i >= len(sql_text) or sql_text[i] == ";":
                break
            if sql_text[i] != "(":
                # Fin de l'instruction ou format non reconnu.
                break
            i += 1
            start = i
            in_string = False
            while i < len(sql_text):
                ch = sql_text[i]
                if ch == "'":
                    if in_string and i + 1 < len(sql_text) and sql_text[i + 1] == "'":
                        i += 2
                        continue
                    backslashes = 0
                    j = i - 1
                    while j >= start and sql_text[j] == "\\":
                        backslashes += 1
                        j -= 1
                    if backslashes % 2 == 0:
                        in_string = not in_string
                elif ch == ")" and not in_string:
                    tuple_text = sql_text[start:i]
                    fields = [sql_value(v) for v in split_sql_values(tuple_text)]
                    # Schéma standard map.sql : id,x,y,tribe,village,player,alliance,pop
                    if len(fields) >= 8:
                        try:
                            rows.append({
                                "id": str(fields[0]),
                                "x": int(float(fields[1])),
                                "y": int(float(fields[2])),
                                "village": str(fields[4]),
                                "player": str(fields[5]),
                                "alliance": str(fields[6]),
                                "pop": int(float(fields[7] or 0)),
                            })
                        except (ValueError, TypeError):
                            log.warning("Ligne x_world ignorée : %s", tuple_text[:160])
                    i += 1
                    break
                i += 1
            else:
                break
    if not rows:
        raise ValueError(
            "Aucune ligne x_world trouvée. Le format de map.sql a peut-être changé."
        )
    return rows


def fetch_snapshot():
    log.info("Téléchargement de %s", TRAVIAN_MAP_URL)
    response = session.get(TRAVIAN_MAP_URL, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    response.encoding = response.apparent_encoding or "utf-8"
    rows = extract_x_world(response.text)
    # Déduplication prudente par ID de village.
    unique = {row["id"]: row for row in rows}
    if len(unique) < 100:
        raise ValueError(f"Seulement {len(unique)} villages lus : relevé refusé.")
    output = io.StringIO(newline="")
    writer = csv.DictWriter(
        output,
        fieldnames=["id", "x", "y", "village", "player", "alliance", "pop"],
    )
    writer.writeheader()
    writer.writerows(unique.values())
    return output.getvalue().encode("utf-8-sig"), len(unique)


def github_headers():
    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        raise RuntimeError(
            "Stockage persistant absent : configure GITHUB_TOKEN et GITHUB_REPOSITORY."
        )
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def github_api(path):
    return f"https://api.github.com/repos/{GITHUB_REPOSITORY}/contents/{path}"


def list_snapshots():
    response = session.get(
        github_api("data"),
        headers=github_headers(),
        params={"ref": GITHUB_BRANCH},
        timeout=30,
    )
    if response.status_code == 404:
        return []
    response.raise_for_status()
    items = response.json()
    return sorted(
        [item for item in items if item.get("type") == "file"
         and re.fullmatch(r"map_\d{4}-\d{2}-\d{2}\.csv", item.get("name", ""))],
        key=lambda item: item["name"],
    )


def github_download(item):
    response = session.get(item["download_url"], timeout=60)
    response.raise_for_status()
    return response.content


def github_save_snapshot(filename, content):
    path = f"data/{filename}"
    url = github_api(path)
    headers = github_headers()
    headers["Content-Type"] = "application/json"

    check = session.get(url, headers=headers, params={"ref": GITHUB_BRANCH}, timeout=30)
    sha = None
    if check.status_code == 200:
        sha = check.json().get("sha")
    elif check.status_code != 404:
        check.raise_for_status()

    body = {
        "message": f"Daily Travian map snapshot {filename}",
        "content": base64.b64encode(content).decode("ascii"),
        "branch": GITHUB_BRANCH,
    }
    if sha:
        body["sha"] = sha
    saved = session.put(url, headers=headers, json=body, timeout=60)
    saved.raise_for_status()
    log.info("Snapshot sauvegardé sur GitHub : %s", filename)


def read_csv_bytes(content):
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    required = {"id", "x", "y", "village", "player", "alliance", "pop"}
    if not required.issubset(set(reader.fieldnames or [])):
        raise ValueError("Colonnes CSV incorrectes dans l'historique GitHub.")
    result = {}
    for row in reader:
        result[str(row["id"])] = {
            "id": str(row["id"]),
            "x": int(float(row["x"] or 0)),
            "y": int(float(row["y"] or 0)),
            "village": row["village"] or "?",
            "player": row["player"] or "?",
            "alliance": row["alliance"] or "",
            "pop": int(float(row["pop"] or 0)),
        }
    return result


def compare_snapshots(old_rows, new_rows):
    disappeared = [old_rows[key] for key in old_rows.keys() - new_rows.keys()]
    appeared = [new_rows[key] for key in new_rows.keys() - old_rows.keys()]
    owner_changes = []
    for key in old_rows.keys() & new_rows.keys():
        old, new = old_rows[key], new_rows[key]
        if old["player"] != new["player"]:
            owner_changes.append((old, new))
    disappeared.sort(key=lambda r: (r["alliance"], r["player"], r["village"]))
    appeared.sort(key=lambda r: (r["alliance"], r["player"], r["village"]))
    return disappeared, appeared, owner_changes


def chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def send_discord_report(old_name, new_name, old_count, new_count,
                        disappeared, appeared, owner_changes):
    if not DISCORD_WEBHOOK_URL:
        raise RuntimeError("Variable DISCORD_WEBHOOK_URL absente dans Render.")

    lines = [
        f"**Période :** `{old_name}` → `{new_name}`",
        f"**Villages sur la carte :** {old_count:,} → {new_count:,}".replace(",", " "),
        "",
        f"💀 **Villages disparus du relevé : {len(disappeared)}**",
    ]
    if disappeared:
        for village in disappeared[:MAX_DISPLAY]:
            tag = f"[{village['alliance']}]" if village["alliance"] else "[—]"
            lines.append(
                f"{tag} **{village['player']}** — {village['village']} "
                f"({village['x']}|{village['y']}) — {village['pop']} pop"
            )
        if len(disappeared) > MAX_DISPLAY:
            lines.append(f"… et {len(disappeared) - MAX_DISPLAY} autres.")
    else:
        lines.append("Aucun village disparu.")

    lines += ["", f"🏗️ **Nouveaux villages : {len(appeared)}**"]
    if appeared:
        for village in appeared[:min(10, MAX_DISPLAY)]:
            tag = f"[{village['alliance']}]" if village["alliance"] else "[—]"
            lines.append(f"{tag} {village['player']} — {village['village']} ({village['x']}|{village['y']})")

    if owner_changes:
        lines += ["", f"🔄 **Changements de propriétaire détectés : {len(owner_changes)}**"]
        for old, new in owner_changes[:10]:
            lines.append(
                f"{old['village']} ({old['x']}|{old['y']}) : "
                f"{old['player']} → {new['player']}"
            )

    lines += [
        "",
        "ℹ️ Un village absent de `map.sql` est signalé comme **disparu du relevé**. "
        "Cela doit être vérifié en jeu avant de le qualifier de nuké : une disparition "
        "ne prouve pas à elle seule la cause.",
    ]

    # Discord limite la description d'un embed à 4096 caractères.
    description = "\n".join(lines)
    if len(description) > 3900:
        description = description[:3850] + "\n… rapport tronqué, consulte les CSV sur GitHub."
    payload = {
        "embeds": [{
            "title": "💀 KL NUKED BOT — Rapport quotidien TS7",
            "description": description,
            "color": 0xB22222,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "footer": {"text": "Détection automatique à partir de map.sql • TS7"},
        }]
    }
    response = session.post(DISCORD_WEBHOOK_URL, json=payload, timeout=20)
    if response.status_code >= 400:
        raise RuntimeError(f"Discord webhook erreur {response.status_code}: {response.text[:300]}")
    log.info("Rapport Discord envoyé (HTTP %s)", response.status_code)


def daily_job():
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        snapshot_bytes, new_count = fetch_snapshot()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        filename = f"map_{today}.csv"

        snapshots = list_snapshots()
        previous = [item for item in snapshots if item["name"] != filename]
        if not previous:
            github_save_snapshot(filename, snapshot_bytes)
            log.info("Premier relevé enregistré : il servira de référence. Aucun rapport comparatif.")
            if DISCORD_WEBHOOK_URL:
                session.post(
                    DISCORD_WEBHOOK_URL,
                    json={"content": "✅ **KL NUKED BOT TS7** : premier relevé enregistré. "
                                     "La comparaison quotidienne commencera au prochain relevé."},
                    timeout=20,
                ).raise_for_status()
            return

        previous_item = previous[-1]
        old_bytes = github_download(previous_item)
        old_rows = read_csv_bytes(old_bytes)
        # Lire le nouveau CSV depuis les octets générés.
        new_rows = read_csv_bytes(snapshot_bytes)
        disappeared, appeared, owner_changes = compare_snapshots(old_rows, new_rows)

        github_save_snapshot(filename, snapshot_bytes)
        send_discord_report(
            previous_item["name"], filename, len(old_rows), new_count,
            disappeared, appeared, owner_changes,
        )
        log.info(
            "Terminé : %d disparus, %d nouveaux, %d changements de propriétaire.",
            len(disappeared), len(appeared), len(owner_changes),
        )
    except Exception:
        log.exception("Échec du relevé quotidien")

@app.post("/test-discord")
def test_discord():
    supplied_secret = request.headers.get("X-Test-Secret", "")

    if not TEST_ENDPOINT_SECRET or not hmac.compare_digest(
        supplied_secret, TEST_ENDPOINT_SECRET
    ):
        return jsonify({"error": "Accès refusé"}), 403

    if not DISCORD_WEBHOOK_URL:
        return jsonify({"error": "Webhook Discord absent"}), 500

    try:
        response = session.post(
            DISCORD_WEBHOOK_URL,
            json={"content": "✅ **KL NUKED BOT TS7** : test Discord réussi !"},
            timeout=20,
        )
        response.raise_for_status()
        return jsonify({"status": "ok", "message": "Test Discord envoyé"}), 200
    except Exception:
        log.exception("Échec du test Discord")
        return jsonify({"error": "Échec de l'envoi Discord"}), 500
@app.get("/")
def home():
    return "KL NUKED BOT TS7 is running", 200


@app.get("/health")
def health():
    return jsonify({"status": "ok", "bot": "KL NUKED BOT", "world": "TS7"}), 200


def start_scheduler():
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        daily_job,
        trigger="cron",
        hour=RUN_HOUR_UTC,
        minute=RUN_MINUTE_UTC,
        id="daily_travian_report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    log.info("Planification quotidienne : %02d:%02d UTC", RUN_HOUR_UTC, RUN_MINUTE_UTC)
    return scheduler


if __name__ == "__main__":
    start_scheduler()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
else:
    # Render/Gunicorn : un seul worker doit être utilisé pour éviter plusieurs schedulers.
    start_scheduler()
