#!/usr/bin/env python3
"""KL NUKED BOT — relevé quotidien des villages disparus de Travian TS7."""

import os
import io
import csv
import base64
import logging
import re
import hmac
from datetime import datetime, timezone
from pathlib import Path

import requests
from flask import Flask, jsonify, request
from apscheduler.schedulers.background import BackgroundScheduler


# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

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
RUN_ENDPOINT_SECRET = os.getenv("RUN_ENDPOINT_SECRET", "")

GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY", "")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main")

DATA_DIR = Path(os.getenv("TRAVIAN_DATA_DIR", "data"))
MAX_DISPLAY = max(1, int(os.getenv("TRAVIAN_MAX_DISPLAY", "25")))
RUN_HOUR_UTC = int(os.getenv("RUN_HOUR_UTC", "2"))
RUN_MINUTE_UTC = int(os.getenv("RUN_MINUTE_UTC", "15"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "90"))

if not 0 <= RUN_HOUR_UTC <= 23:
    raise ValueError("RUN_HOUR_UTC doit être compris entre 0 et 23.")
if not 0 <= RUN_MINUTE_UTC <= 59:
    raise ValueError("RUN_MINUTE_UTC doit être compris entre 0 et 59.")

app = Flask(__name__)

session = requests.Session()
session.headers.update({"User-Agent": "KL-Nuked-Bot/2.0"})

scheduler = BackgroundScheduler(timezone="UTC")


# ---------------------------------------------------------------------------
# LECTURE DU DUMP SQL TRAVIAN
# ---------------------------------------------------------------------------

def split_sql_values(text):
    """Sépare les champs d'un tuple SQL sans couper les virgules dans les textes."""
    values = []
    current = []
    in_string = False
    i = 0

    while i < len(text):
        ch = text[i]

        if ch == "'":
            if in_string and i + 1 < len(text) and text[i + 1] == "'":
                current.extend(["'", "'"])
                i += 2
                continue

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
        value = value.replace("\\'", "'").replace("\\\\", "\\")
        value = value.replace("''", "'")
        return value

    return raw



def extract_x_world(sql_text):
    """Extrait les villages de la table x_world de Travian TS7."""
    rows = []

    insert_pattern = re.compile(
        r"(?:INSERT|REPLACE)\s+INTO\s+`?x_world`?\s*"
        r"(?:\([^)]*\))?\s*VALUES\s*",
        re.IGNORECASE,
    )

    for match in insert_pattern.finditer(sql_text):
        i = match.end()

        while i < len(sql_text):
            while i < len(sql_text) and (
                sql_text[i].isspace() or sql_text[i] == ","
            ):
                i += 1

            if i >= len(sql_text) or sql_text[i] == ";":
                break

            if sql_text[i] != "(":
                break

            i += 1
            start = i
            in_string = False

            while i < len(sql_text):
                ch = sql_text[i]

                if ch == "'":
                    if (
                        in_string
                        and i + 1 < len(sql_text)
                        and sql_text[i + 1] == "'"
                    ):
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
                    fields = [
                        sql_value(value)
                        for value in split_sql_values(tuple_text)
                    ]

                    # Format TS7 : 16 champs
                    # 0=id, 1=x, 2=y, 3=tribe
                    # 4=village_id, 5=village
                    # 6=player_id, 7=player
                    # 8=alliance_id, 9=alliance
                    # 10=population

                    if len(fields) >= 11:
                        try:
                            rows.append({
    "id": str(fields[0]),
    "x": int(float(fields[1])),
    "y": int(float(fields[2])),
    "player_id": str(fields[6] or ""),
    "village": str(fields[5] or ""),
    "player": str(fields[7] or ""),
    "alliance": str(fields[9] or ""),
    "pop": int(float(fields[10] or 0)),
})

                        except (ValueError, TypeError):
                            log.warning(
                                "Tuple x_world invalide : %s",
                                tuple_text[:160],
                            )

                    else:
                        log.warning(
                            "Tuple x_world trop court : %s champs",
                            len(fields),
                        )

                    i += 1
                    break

                i += 1
            else:
                break

    if not rows:
        raise ValueError(
            "Aucun village x_world extrait. Vérifier le format de map.sql."
        )

    log.info(
        "Extraction TS7 terminée : %s villages récupérés.",
        len(rows),
    )

    return rows


# ---------------------------------------------------------------------------
# CRÉATION DU CSV QUOTIDIEN
# ---------------------------------------------------------------------------

def fetch_snapshot():
    log.info("Téléchargement de %s", TRAVIAN_MAP_URL)

    response = session.get(
        TRAVIAN_MAP_URL,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    response.encoding = response.apparent_encoding or "utf-8"

    rows = extract_x_world(response.text)

    # Un ID de village ne doit apparaître qu'une seule fois.
    unique = {row["id"]: row for row in rows}

    if len(unique) < 100:
        raise ValueError(
            f"Seulement {len(unique)} villages lus : relevé refusé."
        )

    output = io.StringIO(newline="")
    writer = csv.DictWriter(
        output,
      fieldnames=[
    "id", "player_id", "x", "y",
    "village", "player", "alliance", "pop"
]
    )
    writer.writeheader()
    writer.writerows(unique.values())

    content = output.getvalue().encode("utf-8-sig")
    log.info("%d villages extraits.", len(unique))

    return content, len(unique)


# ---------------------------------------------------------------------------
# STOCKAGE GITHUB
# ---------------------------------------------------------------------------

def github_headers():
    if not GITHUB_TOKEN:
        raise RuntimeError("Variable GITHUB_TOKEN absente dans Render.")

    if not GITHUB_REPOSITORY or "/" not in GITHUB_REPOSITORY:
        raise RuntimeError(
            "GITHUB_REPOSITORY doit être au format propriétaire/depot."
        )

    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def github_api(path):
    return (
        f"https://api.github.com/repos/"
        f"{GITHUB_REPOSITORY}/contents/{path}"
    )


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

    if not isinstance(items, list):
        raise ValueError("Réponse GitHub inattendue pour le dossier data.")

    snapshots = [
        item for item in items
        if item.get("type") == "file"
        and re.fullmatch(
            r"map_\d{4}-\d{2}-\d{2}\.csv",
            item.get("name", ""),
        )
    ]

    return sorted(snapshots, key=lambda item: item["name"])


def github_download(item):
    # Lecture via l'API authentifiée : fonctionne aussi pour un dépôt privé.
    headers = github_headers()
    headers["Accept"] = "application/vnd.github.raw"

    response = session.get(
        item["url"],
        headers=headers,
        params={"ref": GITHUB_BRANCH},
        timeout=60,
    )
    response.raise_for_status()
    return response.content


def github_save_snapshot(filename, content):
    path = f"data/{filename}"
    url = github_api(path)
    headers = github_headers()

    check = session.get(
        url,
        headers=headers,
        params={"ref": GITHUB_BRANCH},
        timeout=30,
    )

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

    saved = session.put(
        url,
        headers=headers,
        json=body,
        timeout=60,
    )
    saved.raise_for_status()

    log.info("Snapshot sauvegardé sur GitHub : %s", filename)


# ---------------------------------------------------------------------------
# LECTURE ET COMPARAISON DES CSV
# ---------------------------------------------------------------------------

def read_csv_bytes(content):
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))

    required = {
        "id", "x", "y", "village", "player", "alliance", "pop"
    }

    if not required.issubset(set(reader.fieldnames or [])):
        raise ValueError(
            "Colonnes CSV incorrectes dans l'historique GitHub."
        )

    result = {}

    for row in reader:
        village_id = str(row["id"])
        
result[village_id] = {
    "id": village_id,
    "player_id": str(row.get("player_id", "") or ""),
    "x": int(float(row["x"] or 0)),
    "y": int(float(row["y"] or 0)),
    "village": row["village"] or "?",
    "player": row["player"] or "?",
    "alliance": row["alliance"] or "",
    "pop": int(float(row["pop"] or 0)),
}


    return result


def compare_snapshots(old_rows, new_rows):
    
def compare_snapshots(old_rows, new_rows):
    disappeared = [
        old_rows[key]
        for key in old_rows.keys() - new_rows.keys()
    ]

    appeared = [
        new_rows[key]
        for key in new_rows.keys() - old_rows.keys()
    ]

    owner_changes = []

    for key in old_rows.keys() & new_rows.keys():
        old = old_rows[key]
        new = new_rows[key]

        old_player_id = old.get("player_id", "")
        new_player_id = new.get("player_id", "")

        if old_player_id and new_player_id:
            changed = old_player_id != new_player_id
        else:
            changed = old["player"] != new["player"]

        if changed:
            owner_changes.append((old, new))

    # Comptes présents dans l'ancien relevé
    old_accounts = {}

    for village in old_rows.values():
        player_id = village.get("player_id", "")
        player_name = village["player"]

        account_key = (
            ("id", player_id)
            if player_id
            else ("name", player_name.casefold())
        )

        if account_key not in old_accounts:
            old_accounts[account_key] = {
                "player": player_name,
                "alliances": set(),
            }

        if village["alliance"]:
            old_accounts[account_key]["alliances"].add(
                village["alliance"]
            )

    # Identifiants et noms présents dans le nouveau relevé
    new_account_keys = set()

    for village in new_rows.values():
        player_id = village.get("player_id", "")

        if player_id:
            new_account_keys.add(("id", player_id))

        new_account_keys.add(
            ("name", village["player"].casefold())
        )

    deleted_accounts = []

    for account_key, account in old_accounts.items():
        if account_key not in new_account_keys:
            deleted_accounts.append({
                "player": account["player"],
                "alliances": sorted(account["alliances"]),
            })

    disappeared.sort(
        key=lambda row: (
            row["alliance"], row["player"], row["village"]
        )
    )

    appeared.sort(
        key=lambda row: (
            row["alliance"], row["player"], row["village"]
        )
    )

    owner_changes.sort(
        key=lambda pair: (
            pair[0]["alliance"],
            pair[0]["player"],
            pair[0]["village"],
        )
    )

    deleted_accounts.sort(
        key=lambda account: account["player"].casefold()
    )

    return disappeared, appeared, owner_changes, deleted_accounts = compare_snapshots(old_rows, new_rows)


# ---------------------------------------------------------------------------
# RAPPORT DISCORD
# ---------------------------------------------------------------------------

def send_discord_report(old_name, new_name, old_count, new_count, disappeared, appeared, owner_changes, deleted_accounts):
    if not DISCORD_WEBHOOK_URL:
        raise RuntimeError(
            "Variable DISCORD_WEBHOOK_URL absente dans Render."
        )

    lines = [
        f"**Période :** `{old_name}` → `{new_name}`",
        (
            f"**Villages sur la carte :** "
            f"{old_count:,} → {new_count:,}"
        ).replace(",", " "),
        "",
        f"💀 **Villages disparus du relevé : {len(disappeared)}**",
    ]

    if disappeared:
        for village in disappeared[:MAX_DISPLAY]:
            tag = (
                f"[{village['alliance']}]"
                if village["alliance"] else "[—]"
            )
            lines.append(
                f"{tag} **{village['player']}** — "
                f"{village['village']} "
                f"({village['x']}|{village['y']}) — "
                f"{village['pop']} pop"
            )

        if len(disappeared) > MAX_DISPLAY:
            lines.append(
                f"… et {len(disappeared) - MAX_DISPLAY} autres."
            )
    else:
        lines.append("Aucun village disparu.")

    lines.extend([
        "",
        f"🏗️ **Nouveaux villages : {len(appeared)}**",
    ])

    for village in appeared[:min(10, MAX_DISPLAY)]:
        tag = (
            f"[{village['alliance']}]"
            if village["alliance"] else "[—]"
        )
        lines.append(
            f"{tag} {village['player']} — {village['village']} "
            f"({village['x']}|{village['y']})"
        )

    if owner_changes:
        lines.extend([
            "",
            f"🔄 **Changements de propriétaire : {len(owner_changes)}**",
        ])

        for old, new in owner_changes[:10]:
            lines.append(
                f"{old['village']} ({old['x']}|{old['y']}) : "
                f"{old['player']} → {new['player']}"
            )

    lines.extend([
        "",
        "ℹ️ Un village absent de `map.sql` est signalé comme "
        "**disparu du relevé**. Cela ne prouve pas à lui seul "
        "qu'il a été nuké : vérification en jeu nécessaire.",
    ])
    lines.extend([
        "",
        f"👤 **Deleted Accounts : {len(deleted_accounts)}**",
    ])

    if deleted_accounts:
        for account in deleted_accounts[:MAX_DISPLAY]:
            alliances = ", ".join(account["alliances"]) or "Sans alliance"
            lines.append(
                f"**{account['player']}** — Ancienne alliance : [{alliances}]"
            )

        if len(deleted_accounts) > MAX_DISPLAY:
            lines.append(
                f"… et {len(deleted_accounts) - MAX_DISPLAY} autres comptes."
            )
    else:
        lines.append("Aucun compte supprimé.")
    description = "\n".join(lines)

    if len(description) > 3900:
        description = (
            description[:3850]
            + "\n… rapport tronqué, consulte les CSV sur GitHub."
        )

    payload = {
        "embeds": [{
            "title": "💀 KL NUKED BOT — Rapport quotidien TS7",
            "description": description,
            "color": 0xB22222,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "footer": {
                "text": "Détection automatique à partir de map.sql • TS7"
            },
        }]
    }

    response = session.post(
        DISCORD_WEBHOOK_URL,
        json=payload,
        timeout=20,
    )

    if response.status_code >= 400:
        raise RuntimeError(
            f"Erreur Discord HTTP {response.status_code}: "
            f"{response.text[:300]}"
        )

    log.info(
        "Rapport Discord envoyé (HTTP %s).",
        response.status_code,
    )


# ---------------------------------------------------------------------------
# TRAITEMENT QUOTIDIEN
# ---------------------------------------------------------------------------

def daily_job():
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)

        snapshot_bytes, new_count = fetch_snapshot()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        filename = f"map_{today}.csv"

        snapshots = list_snapshots()
        previous = [
            item for item in snapshots
            if item["name"] != filename
        ]

        # Premier relevé : on crée la référence, sans comparaison.
        if not previous:
            github_save_snapshot(filename, snapshot_bytes)

            log.info(
                "Premier relevé enregistré. "
                "La comparaison commencera au prochain relevé."
            )

            if DISCORD_WEBHOOK_URL:
                response = session.post(
                    DISCORD_WEBHOOK_URL,
                    json={
                        "content": (
                            "✅ **KL NUKED BOT TS7** : premier relevé "
                            "enregistré. La comparaison quotidienne "
                            "commencera au prochain relevé."
                        )
                    },
                    timeout=20,
                )
                response.raise_for_status()

            return True

        # Le dernier relevé antérieur à aujourd'hui sert de référence.
        previous_item = previous[-1]
        old_bytes = github_download(previous_item)

        old_rows = read_csv_bytes(old_bytes)
        new_rows = read_csv_bytes(snapshot_bytes)

        disappeared, appeared, owner_changes = compare_snapshots(
            old_rows,
            new_rows,
        )

        # Sauvegarde du nouveau relevé avant l'envoi du rapport.
        github_save_snapshot(filename, snapshot_bytes)
send_discord_report(
    old_name,
    filename,
    len(old_rows),
    len(new_rows),
    disappeared,
    appeared,
    owner_changes,
    deleted_accounts,
)

        log.info(
            "Terminé : %d disparus, %d nouveaux, "
            "%d changements de propriétaire.",
            len(disappeared),
            len(appeared),
            len(owner_changes),
        )

        return True

    except Exception:
        log.exception("Échec du relevé quotidien.")
        return False


# ---------------------------------------------------------------------------
# PLANIFICATION AUTOMATIQUE
# ---------------------------------------------------------------------------

def start_scheduler():
    """Lance un seul déclenchement quotidien en UTC dans le processus web."""
    if scheduler.running:
        log.info("Scheduler déjà actif.")
        return

    scheduler.add_job(
        daily_job,
        trigger="cron",
        hour=RUN_HOUR_UTC,
        minute=RUN_MINUTE_UTC,
        id="travian_daily_snapshot",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=6 * 60 * 60,
    )

    scheduler.start()

    log.info(
        "Scheduler actif : tous les jours à %02d:%02d UTC.",
        RUN_HOUR_UTC,
        RUN_MINUTE_UTC,
    )


# ---------------------------------------------------------------------------
# ROUTES HTTP
# ---------------------------------------------------------------------------

@app.get("/")
def home():
    return "KL NUKED BOT TS7 is running", 200


@app.get("/health")
def health():
    return jsonify({
        "status": "ok",
        "bot": "KL NUKED BOT",
        "world": "TS7",
        "scheduler": scheduler.running,
    }), 200


@app.post("/run-daily")
def run_daily():
    supplied_secret = request.headers.get("X-Run-Secret", "")

    if (
        not RUN_ENDPOINT_SECRET
        or not hmac.compare_digest(
            supplied_secret,
            RUN_ENDPOINT_SECRET,
        )
    ):
        return jsonify({"error": "Accès refusé"}), 403

    log.info("Déclenchement manuel sécurisé du relevé quotidien.")
    success = daily_job()

    if not success:
        return jsonify({
            "status": "error",
            "message": "Le relevé a échoué. Consulter les logs Render.",
        }), 500

    return jsonify({
        "status": "ok",
        "message": "Relevé quotidien terminé.",
    }), 200


@app.post("/test-discord")
def test_discord():
    supplied_secret = request.headers.get("X-Test-Secret", "")

    if (
        not TEST_ENDPOINT_SECRET
        or not hmac.compare_digest(
            supplied_secret,
            TEST_ENDPOINT_SECRET,
        )
    ):
        return jsonify({"error": "Accès refusé"}), 403

    if not DISCORD_WEBHOOK_URL:
        return jsonify({
            "error": "Webhook Discord absent dans Render."
        }), 500

    try:
        response = session.post(
            DISCORD_WEBHOOK_URL,
            json={
                "content": (
                    "✅ **KL NUKED BOT TS7** : "
                    "test Discord réussi !"
                )
            },
            timeout=20,
        )
        response.raise_for_status()

        return jsonify({
            "status": "ok",
            "message": "Test Discord envoyé.",
        }), 200

    except Exception:
        log.exception("Échec du test Discord.")
        return jsonify({
            "error": "Échec de l'envoi Discord."
        }), 500


@app.post("/test-report")
def test_report():
    supplied_secret = request.headers.get("X-Run-Secret", "")

    if (
        not RUN_ENDPOINT_SECRET
        or not hmac.compare_digest(
            supplied_secret,
            RUN_ENDPOINT_SECRET,
        )
    ):
        return jsonify({"error": "Accès refusé"}), 403

    if not DISCORD_WEBHOOK_URL:
        return jsonify({"error": "Webhook Discord absent"}), 500

    description = (
        "**SIMULATION — DONNÉES FICTIVES**\n\n"
        "**Période :** TEST IMMEDIAT\n"
        "**Villages sur la carte :** 1000 → 998\n\n"
        "💀 **Villages disparus : 2**\n"
        "[KL] **JoueurTest1** — VillageTest1 (10|20) — 500 pop\n"
        "[ABC] **JoueurTest2** — VillageTest2 (-15|30) — 350 pop\n\n"
        "🏗️ **Nouveaux villages : 0**\n"
        "👤 **Comptes supprimés : 1 (simulation)**\n"
        "[XYZ] **JoueurTest3** — compte supprimé\n\n"
        "⚠️ Ceci est un test avec des données fictives."
    )

    try:
        response = session.post(
            DISCORD_WEBHOOK_URL,
            json={
                "embeds": [{
                    "title": "💀 KL NUKED BOT — Rapport de test TS7",
                    "description": description,
                    "color": 0xB22222,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }]
            },
            timeout=20,
        )
        response.raise_for_status()

        return jsonify({
            "status": "ok",
            "message": "Rapport de test envoyé sur Discord."
        }), 200

    except Exception:
        log.exception("Échec du rapport de test.")
        return jsonify({"error": "Échec de l'envoi Discord."}), 500


# Démarrage du scheduler au chargement du module par Gunicorn.
start_scheduler()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
    )
