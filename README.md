# KL NUKED BOT — TS7

Bot de relevés quotidiens pour comparer les villages présents dans `map.sql`.

## Ce que fait le bot
- Télécharge `map.sql` du monde TS7.
- Extrait les villages et leurs coordonnées, propriétaires, alliances et populations.
- Compare le relevé courant au relevé précédent.
- Signale les villages disparus du relevé, les nouveaux villages et les changements de propriétaire.
- Publie un rapport quotidien sur Discord.
- Stocke les snapshots CSV dans le dépôt GitHub pour conserver l'historique malgré le système de fichiers éphémère de Render gratuit.

## Variables d'environnement à définir sur Render
- `DISCORD_WEBHOOK_URL` : URL du webhook Discord (secret).
- `GITHUB_REPOSITORY` : dépôt au format `UTILISATEUR/kl-nuked-bot`.
- `GITHUB_TOKEN` : token GitHub avec accès Contents en lecture/écriture au dépôt.
- `TRAVIAN_MAP_URL` : `https://ts7.x1.international.travian.com/map.sql`
- `GITHUB_BRANCH` : `main`
- `RUN_HOUR_UTC` : `2`
- `RUN_MINUTE_UTC` : `15`

## Déploiement
- Créer un Web Service Render depuis ce dépôt.
- Build command : `pip install -r requirements.txt`
- Start command : `gunicorn main:app --workers 1 --threads 4 --timeout 120`
- Health check path : `/health`

Le service gratuit Render se met en veille après une période sans trafic. Configurez un moniteur externe pour appeler `/health` régulièrement si vous souhaitez maintenir le processus actif. Le forfait gratuit peut avoir des limites et la disponibilité n'est pas garantie.

## Important : interprétation des événements
Une ligne qui disparaît de `map.sql` est rapportée comme « village disparu du relevé », pas comme preuve certaine d'un nukage. Vérifier en jeu : une disparition peut avoir plusieurs causes. Un changement de propriétaire sur le même ID est séparé et n'est pas compté comme village nuké.

Le premier lancement enregistre un snapshot de référence. Le rapport comparatif commence au relevé suivant.
