#!/bin/sh
# Chaque nuit : copie cohérente de l'état de mc-admin (/data), chiffrée avec la
# clé PUBLIQUE age (la clé privée ne vient jamais ici), envoyée vers Proton
# Drive, puis contrôlée là-bas par sa taille. Ce script n'efface rien, ni ici
# ni là-bas : ses fichiers de travail sont réécrits à chaque passage.
# Un échec lève une alerte Alertmanager jusqu'au prochain succès.
#
#   ONCE=1 /app/run.sh   une copie maintenant, puis fin
set -u
set -o pipefail
umask 077

SOURCE=${SOURCE:-/source}
REMOTE=${REMOTE:-proton:mc-admin-backups}
RECIPIENTS=${RECIPIENTS:-/age_recipient.txt}
STATE=${STATE:-/state}
DBS=/tmp/db
ARCHIVE=/tmp/archive.age
ERR=/tmp/err
# La session Proton est partagée avec deux autres sauvegardes (01:30 et 02:45,
# puis toutes les 3 h après un échec) : ce créneau les tient à l'écart.
RUN_AT=${RUN_AT:-0345}
RETRY_S=${RETRY_S:-10800}
REQUIRED=${REQUIRED:-"users.json passwords.json players.db"}
ALERTMANAGER_URL=${ALERTMANAGER_URL-http://host.docker.internal:9093/api/v2/alerts}

log() { echo "$(date '+%F %T') $*"; }
iso() { date -u -d "@$1" '+%Y-%m-%dT%H:%M:%SZ'; }

alert() { # alert firing|resolved "texte"
	[ -n "$ALERTMANAGER_URL" ] || return 0
	now=$(date +%s)
	if [ "$1" = firing ]; then ends=$(iso $((now + 90000))); else ends=$(iso "$now"); fi
	text=$(printf %s "$2" | tr -d '"\\' | tr '\n' ' ')
	json="[{\"labels\":{\"alertname\":\"SauvegardeMcAdminEchec\",\"severity\":\"warning\",\"service\":\"mc-admin\"},\"annotations\":{\"summary\":\"La copie hors du NAS de l'état de mc-admin a échoué\",\"description\":\"$text\"},\"endsAt\":\"$ends\"}]"
	curl -fsS --max-time 10 -X POST -H 'Content-Type: application/json' -d "$json" "$ALERTMANAGER_URL" >/dev/null ||
		log "Alertmanager injoignable : $ALERTMANAGER_URL"
}

fail() {
	log "ECHEC : $1"
	echo failed >"$STATE/status"
	alert firing "$1"
}

one_run() {
	[ -s "$RECIPIENTS" ] || { fail "clé publique age absente"; return 1; }
	for f in $REQUIRED; do
		[ -s "$SOURCE/$f" ] || { fail "$f manque dans /data : rien n'est envoyé"; return 1; }
	done

	# Une base SQLite se copie par .backup : une copie de fichier prise pendant
	# une écriture pourrait être inutilisable. Sous-dossiers compris : chaque
	# serveur supplémentaire a sa base dans servers/<id>/.
	set --
	for base in $(cd "$SOURCE" && find . -type f -name '*.db' | sort); do
		mkdir -p "$DBS/${base%/*}"
		sqlite3 -readonly -cmd '.timeout 10000' "$SOURCE/$base" ".backup '$DBS/$base'" 2>"$ERR" ||
			{ fail "copie de $base : $(head -c 200 "$ERR")"; return 1; }
		[ "$(sqlite3 "$DBS/$base" 'PRAGMA integrity_check' 2>/dev/null)" = ok ] ||
			{ fail "$base est abîmée"; return 1; }
		set -- "$@" "$base"
	done

	# sessions.json : restaurer d'anciennes sessions rouvrirait celles qui ont
	# été révoquées depuis.
	name="mc-admin-$(date +%Y%m%d-%H%M%S).tar.gz.age"
	tar czf - --transform='s,^\.,data,' \
		-C "$DBS" "$@" \
		-C "$SOURCE" --exclude='./sessions.json' --exclude='*.lock' \
		--exclude='*.db' --exclude='*.db-*' . 2>"$ERR" |
		age -R "$RECIPIENTS" >"$ARCHIVE" 2>>"$ERR" ||
		{ fail "archive : $(head -c 200 "$ERR")"; return 1; }
	size=$(stat -c %s "$ARCHIVE")
	rclone copyto "$ARCHIVE" "$REMOTE/$name" --retries 3 --low-level-retries 5 --timeout 120s 2>"$ERR" ||
		{ fail "envoi : $(tail -n 2 "$ERR" | tr '\n' ' ' | cut -c1-300)"; return 1; }
	there=$(rclone lsf --format s --files-only --include "$name" "$REMOTE" 2>/dev/null | head -1)
	[ "$there" = "$size" ] || { fail "copie incomplète : ${there:-0} octets là-bas, $size ici"; return 1; }

	log "envoyé : $name ($size octets)"
	date +%s >"$STATE/last_success"
	previous=$(cat "$STATE/status" 2>/dev/null || echo ok)
	echo ok >"$STATE/status"
	[ "$previous" != failed ] || alert resolved "La copie hors du NAS est de nouveau à jour."
}

if [ -n "${ONCE:-}" ]; then
	one_run
	exit $?
fi

log "copie vers $REMOTE, chaque jour après $RUN_AT"
while :; do
	now=$(date +%s)
	last_success=$(cat "$STATE/last_success" 2>/dev/null || echo 0)
	last_attempt=$(cat "$STATE/last_attempt" 2>/dev/null || echo 0)
	if [ "$(date -d "@$last_success" +%Y%m%d)" != "$(date +%Y%m%d)" ] &&
		[ $((now - last_attempt)) -ge "$RETRY_S" ] && [ "$(date +%H%M)" -ge "$RUN_AT" ]; then
		echo "$now" >"$STATE/last_attempt"
		one_run
	fi
	sleep 300
done
